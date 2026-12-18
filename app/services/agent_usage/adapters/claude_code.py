"""Claude Code / Claude Desktop Code JSONL adapter."""

from __future__ import annotations

import os
import logging
import sys
import threading
from collections import OrderedDict
from dataclasses import dataclass, replace
from pathlib import Path

from ..common import (
    batch,
    config_value,
    configured_extra_roots,
    estimated_latency_ms,
    iter_jsonl,
    make_event,
    project_name,
    safe_int,
    source,
    timestamp,
    timestamp_ms,
    walk_files,
)
from ..ir import ParseBatch, UsageSource

KIND = "claude-code"
LABEL = "Claude Code"
DEFAULT_PATH = Path.home() / ".claude"
log = logging.getLogger(__name__)

# 沿父链往上最多走这么多跳(与 ref/cc-switch 一致)。
MAX_CHAIN_HOPS = 32

# 跨文件副本的最佳记录在整轮 discover 内共享;跨轮导入(低副本稍后出现)
# 也要避免收据更新把已导入的高副本 token 降级,因此按数据根范围记住排名。
# 容量有上限,淘汰最旧条目;进程重启后由整轮共享表重新建立。
_CROSS_PASS_BEST: OrderedDict[tuple[str, str], tuple] = OrderedDict()
_MAX_CROSS_PASS_ENTRIES = 100_000
_CROSS_PASS_LOCK = threading.Lock()


def _cross_pass_rank(scope: str | None, call_id: str) -> tuple | None:
    if scope is None:
        return None
    key = (scope, call_id)
    with _CROSS_PASS_LOCK:
        rank = _CROSS_PASS_BEST.get(key)
        if rank is not None:
            _CROSS_PASS_BEST.move_to_end(key)
        return rank


def _cross_pass_record(scope: str | None, call_id: str, rank: tuple) -> None:
    if scope is None:
        return
    key = (scope, call_id)
    with _CROSS_PASS_LOCK:
        current = _CROSS_PASS_BEST.get(key)
        if current is not None:
            if rank > current:
                _CROSS_PASS_BEST[key] = rank
            _CROSS_PASS_BEST.move_to_end(key)
            return
        while len(_CROSS_PASS_BEST) >= _MAX_CROSS_PASS_ENTRIES:
            _CROSS_PASS_BEST.popitem(last=False)
        _CROSS_PASS_BEST[key] = rank


def _roots(software: dict) -> list[Path]:
    configured = config_value(software, "data_root", "path")
    if configured:
        roots = [Path(configured).expanduser()]
    else:
        override = os.environ.get("VIBE_USAGE_CLAUDE_DIRS", "").strip()
        if override:
            roots = [Path(value).expanduser()
                     for value in override.split(os.pathsep) if value]
        else:
            roots = [Path.home() / ".claude"]
            explicit = os.environ.get("CLAUDE_CONFIG_DIR")
            if explicit:
                roots.append(Path(explicit).expanduser())
            try:
                roots.extend(path for path in Path.home().glob(".claude-*")
                             if path.is_dir())
            except OSError:
                log.debug("Claude Code profile roots are unavailable", exc_info=True)
            desktop_override = os.environ.get("VIBE_USAGE_CLAUDE_DESKTOP_DIRS", "").strip()
            if desktop_override:
                desktop_dirs = [Path(value).expanduser()
                                for value in desktop_override.split(os.pathsep) if value]
            elif sys.platform == "darwin":
                desktop_dirs = [Path.home() / "Library" / "Application Support" / "Claude"]
            elif sys.platform == "win32":
                desktop_dirs = [Path(os.environ.get("APPDATA", Path.home() / "AppData" / "Roaming")) / "Claude"]
            else:
                desktop_dirs = [Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "Claude"]
            for desktop_dir in desktop_dirs:
                roots.extend(_desktop_session_roots(
                    desktop_dir / "local-agent-mode-sessions"))

    # Match the reference parser's additive extra-root behavior.  A configured
    # data_root remains the primary root; explicit extra roots are useful for
    # another Claude profile or a relocated/foreign OS store.
    roots.extend(configured_extra_roots(software, KIND))
    return list(dict.fromkeys(roots))


def _desktop_session_roots(directory: Path, depth: int = 0) -> list[Path]:
    if depth > 8:
        return []
    try:
        children = list(directory.iterdir())
    except OSError:
        return []
    result = []
    for child in children:
        if not child.is_dir():
            continue
        if child.name == ".claude":
            result.append(child)
            continue
        if child.name in {"rpm", "skills"}:
            continue
        result.extend(_desktop_session_roots(child, depth + 1))
    return result


def _relative_project(path: Path, directory: Path) -> str:
    try:
        relative = path.relative_to(directory)
        first = relative.parts[0] if relative.parts else ""
    except ValueError:
        first = ""
    parts = [part for part in first.split("-") if part]
    return parts[-1] if parts else "unknown"


def _cache_creation_tokens(usage: dict) -> int:
    """Return cache-write tokens for the legacy request-log projection.

    The reference parser now keeps the 5-minute and 1-hour TTL buckets
    separately.  Token-Board's request_log has no cache-creation column (the
    proxy's UsageAccounting compatibility rule deliberately folds writes into
    prompt tokens), so preserve the exact old total here while keeping the
    cache-read bucket independent for hit/miss reporting.
    """
    breakdown = usage.get("cache_creation")
    if not isinstance(breakdown, dict):
        breakdown = {}
    return max(
        safe_int(usage.get("cache_creation_input_tokens")),
        safe_int(breakdown.get("ephemeral_5m_input_tokens"))
        + safe_int(breakdown.get("ephemeral_1h_input_tokens")),
    )


def _is_fast_mode(usage: dict, message: dict) -> bool:
    speed = usage.get("speed")
    if speed is None:
        speed = message.get("speed")
    return isinstance(speed, str) and speed.strip().lower() == "fast"


def _apply_speed_marker(model: str, fast: bool) -> str:
    if not fast or not model:
        return model
    return model if model.endswith("-fast") else f"{model}-fast"


@dataclass
class _MessageTiming:
    """一条回复(同一 message.id 的全部内容块)的计时线索。"""

    # 文件里最先出现的那一块的父行,请求起点沿它往上找。
    first_parent: str | None
    # 文件里最先出现的那一块的 requestRef:产出这条回复的那次 API 请求。
    request_ref: str | None
    # 最先出现的那一块是不是这条回复的第一块。不是的话起点会取晚,宁可不估。
    starts_at_first_block: bool
    # 回复开始输出的时刻(首字):第一块是思考块时用它写完的时刻减去
    # thinkingDurationMs;别的块推不出来。
    first_output_ms: int | None = None
    # 各块时间戳(块写完的时刻)里最晚的一个,即回复结束。
    end_ms: int | None = None
    # 这个 message.id 的行里是否出现过非空 stop_reason(回复写完整了)。
    has_stop_reason: bool = False


def _record_api_request(api_requests: dict, obj: dict) -> None:
    """记录新版 Claude Code 每发一次 API 请求写的 api-request 行。"""
    if obj.get("type") != "api-request":
        return
    request_id = obj.get("id")
    if not isinstance(request_id, str):
        return
    sent_ms = timestamp_ms(obj.get("timestamp"))
    if sent_ms is not None:
        api_requests[request_id] = sent_ms


def _thinking_block_start_ms(obj: dict, block_end_ms: int | None) -> int | None:
    """思考块开始输出的时刻:块写完的时刻减去 thinkingDurationMs。"""
    if block_end_ms is None:
        return None
    duration_ms = obj.get("thinkingDurationMs")
    if (not isinstance(duration_ms, int) or isinstance(duration_ms, bool)
            or duration_ms <= 0):
        return None
    message = obj.get("message")
    if not isinstance(message, dict):
        return None
    content = message.get("content")
    if not isinstance(content, (list, tuple)) or not content:
        return None
    first = content[0]
    if not isinstance(first, dict) or first.get("type") != "thinking":
        return None
    return block_end_ms - duration_ms


def _line_uuid(obj: dict) -> str | None:
    value = obj.get("uuid")
    return value if isinstance(value, str) and value else None


def _parent_uuid(obj: dict) -> str | None:
    value = obj.get("parentUuid")
    return value if isinstance(value, str) and value else None


def _record_chain_node(chain: dict, obj: dict) -> None:
    """把一行日志记入对话链:uuid → (parentUuid, timestamp_ms, is_attachment)。

    attachment 行的时间戳不可靠(有的是回复开始后才补记的),找请求起点时
    要跳过,所以单独标记。
    """
    uuid = _line_uuid(obj)
    if uuid is None:
        return
    chain[uuid] = (_parent_uuid(obj), timestamp_ms(obj.get("timestamp")),
                   obj.get("type") == "attachment")


def _assistant_message_id(obj: dict) -> str | None:
    """assistant 行的 message.id;别的行返回 None。"""
    if obj.get("type") != "assistant":
        return None
    message = obj.get("message")
    if not isinstance(message, dict):
        return None
    value = message.get("id")
    return value if isinstance(value, str) else None


def _record_block_timing(timings: dict, obj: dict, msg_id: str) -> None:
    """把一个内容块记入它所属回复的计时:最先出现的块定起点,最晚的块定结束。"""
    end_ms = timestamp_ms(obj.get("timestamp"))
    timing = timings.get(msg_id)
    if timing is None:
        has_index = "apiBlockIndex" in obj
        index = obj.get("apiBlockIndex")
        # apiBlockIndex 缺省(旧版日志)按第一块处理。
        starts_at_first_block = not has_index or (
            isinstance(index, int) and not isinstance(index, bool)
            and index == 0)
        request_ref = obj.get("requestRef")
        timing = _MessageTiming(
            first_parent=_parent_uuid(obj),
            request_ref=(
                request_ref if isinstance(request_ref, str) else None),
            starts_at_first_block=starts_at_first_block,
            first_output_ms=(
                _thinking_block_start_ms(obj, end_ms)
                if starts_at_first_block else None),
        )
        timings[msg_id] = timing
    if end_ms is not None and (timing.end_ms is None or end_ms > timing.end_ms):
        timing.end_ms = end_ms
    message = obj.get("message")
    stop_reason = message.get("stop_reason") if isinstance(message, dict) else None
    if isinstance(stop_reason, str) and stop_reason:
        timing.has_stop_reason = True


def _resolve_chain_start_ms(chain: dict, first_parent: str | None) -> int | None:
    """对话链上的起点:从回复第一块的父行沿链上溯,跳过 attachment。"""
    cursor = first_parent
    if cursor is None:
        return None
    for _ in range(MAX_CHAIN_HOPS):
        node = chain.get(cursor)
        if node is None:
            return None
        parent, node_ms, is_attachment = node
        if not is_attachment:
            return node_ms
        cursor = parent
        if cursor is None:
            return None
    return None


def _resolve_request_start_ms(
    chain: dict, api_requests: dict, timing: _MessageTiming,
) -> int | None:
    """请求起点:对话链起点与该回复 requestRef 对应 API 请求发出时刻的较晚者。

    第一次请求挂起后原样重发时,链上起点仍停在第一次之前;改从真正
    产出这条回复的 api-request 时刻算,避免挂起时间把耗时拉爆。
    """
    chain_start = _resolve_chain_start_ms(chain, timing.first_parent)
    sent_ms = (
        api_requests.get(timing.request_ref)
        if timing.request_ref is not None else None)
    if chain_start is not None and sent_ms is not None:
        return max(chain_start, sent_ms)
    return chain_start if chain_start is not None else sent_ms


def _estimated_first_token_ms(
    start_ms: int, first_output_ms: int, latency_ms: int,
) -> int | None:
    """首字时间必须落在 (0, 耗时] 之间,否则说明起点或首字取错了。"""
    first_token = first_output_ms - start_ms
    return first_token if 0 < first_token <= latency_ms else None


def _message_estimates(chain: dict, timings: dict, api_requests: dict) -> dict:
    """按 message.id 给出 (估算耗时, 首字时间);估不出的不出现。

    只给写完整了的回复算(出现过 stop_reason),而且要看得到它的第一块,
    否则起点会对不上(与 ref/cc-switch 同口径)。
    """
    estimates = {}
    for msg_id, timing in timings.items():
        if not timing.has_stop_reason or not timing.starts_at_first_block:
            continue
        if timing.end_ms is None:
            continue
        start_ms = _resolve_request_start_ms(chain, api_requests, timing)
        if start_ms is None:
            continue
        latency = estimated_latency_ms(start_ms, timing.end_ms)
        if latency is None:
            continue
        first_token_ms = None
        if timing.first_output_ms is not None:
            first_token_ms = _estimated_first_token_ms(
                start_ms, timing.first_output_ms, latency)
        estimates[msg_id] = (latency, first_token_ms)
    return estimates


def _call_identity(obj: dict, line_no: int, path: Path) -> tuple[str, bool]:
    """一次 API 调用的稳定身份;没有 id 的记录用文件/会话身份加行号兜底。"""
    message = obj.get("message")
    message_id = message.get("id") if isinstance(message, dict) else None
    if not isinstance(message_id, str):
        message_id = ""
    request_id = obj.get("requestId")
    if not isinstance(request_id, str):
        request_id = ""
    message_id = message_id.strip()
    request_id = request_id.strip()
    if message_id or request_id:
        return f"{message_id}\0{request_id}".strip("\0"), False
    raw_uuid = obj.get("uuid")
    if isinstance(raw_uuid, str) and raw_uuid:
        return raw_uuid, False
    if raw_uuid and not isinstance(raw_uuid, str):
        return str(raw_uuid), False
    return f"{path.stem}:{line_no}", True


def _event_rank(event) -> tuple:
    """副本比较:最高 usage score 优先;同分优先确定模型、可取到耗时,
    再取较小耗时(避免挂起/重试拉长的估时压过准确副本),其余字段定序。"""
    return (
        event.prompt_tokens + event.completion_tokens,
        1 if event.model != "claude-unknown" else 0,
        1 if event.duration_ms > 0 else 0,
        -event.duration_ms,
        event.prompt_tokens,
        event.completion_tokens,
        event.cache_read_tokens,
        event.requested_at,
        event.model or "",
    )


def discover(software: dict, stop_event=None) -> list[UsageSource]:
    candidates = {}
    roots = _roots(software)
    extra_roots = configured_extra_roots(software, KIND)
    discovery_warnings = []
    for extra in extra_roots:
        if not extra.is_dir() or not any(
                (extra / directory).is_dir()
                for directory in ("projects", "transcripts")):
            discovery_warnings.append(
                f"claude-code: 额外数据根目录不可用，已保留上次同步状态: {extra}"
            )
    for root in roots:
        for directory in ("projects", "transcripts"):
            base = root / directory
            for path in walk_files(base, (".jsonl",)):
                key = (path.stem, directory == "projects")
                try:
                    stat = path.stat()
                except OSError:
                    continue
                current = candidates.get(key)
                if current is None or (stat.st_size, stat.st_mtime_ns) > current[0]:
                    candidates[key] = ((stat.st_size, stat.st_mtime_ns), path, directory, _relative_project(path, base))
    # A project copy is authoritative when both project and transcript copies
    # exist for the same session id.
    selected = {}
    for (_, is_project), (_, path, directory, fallback_project) in candidates.items():
        session = path.stem
        if session not in selected or is_project:
            selected[session] = (path, directory, fallback_project)
    if discovery_warnings:
        warning_path = extra_roots[0] if extra_roots else DEFAULT_PATH
        return [source(
            warning_path,
            key="claude-code-discovery",
            discovery_warnings=tuple(dict.fromkeys(discovery_warnings)),
        )]
    shared_best = {}
    scope = "\0".join(sorted(str(path) for path in roots))
    return [source(path, project_file=directory == "projects",
                   fallback_project=fallback_project,
                   cross_file_best=shared_best, cross_file_scope=scope)
            for path, directory, fallback_project in selected.values()]


def parse(item: UsageSource, stop_event=None, **_) -> ParseBatch:
    discovery_warnings = tuple(item.context.get("discovery_warnings") or ())
    if discovery_warnings:
        return batch([], 0, skipped=True, warnings=discovery_warnings)
    # 估算耗时用的对话链与回复计时:整个文件先扫一遍(含没有 usage 的行)。
    # 同一遍也解析 api-request、首个 cwd(最终 session project)等跨行状态。
    chain = {}
    api_requests = {}
    timings = {}
    session_project = item.context.get("fallback_project") or "unknown"
    found_cwd = False
    for _line_no, obj in iter_jsonl(item.path):
        if not found_cwd:
            cwd = obj.get("cwd")
            if isinstance(cwd, str) and cwd.strip():
                session_project = project_name(cwd, session_project)
                found_cwd = True
        _record_chain_node(chain, obj)
        _record_api_request(api_requests, obj)
        msg_id = _assistant_message_id(obj)
        if msg_id is not None:
            _record_block_timing(timings, obj, msg_id)
    estimates = _message_estimates(chain, timings, api_requests)

    events = []
    count = 0
    last_model = None
    seen = {}
    for line_no, obj in iter_jsonl(item.path):
        count = line_no
        if obj.get("type") != "assistant" or not isinstance(obj.get("message"), dict):
            continue
        usage = obj["message"].get("usage")
        if not isinstance(usage, dict):
            continue
        ts = timestamp(obj.get("timestamp"))
        msg_id = _assistant_message_id(obj)
        call_id, anonymous = _call_identity(obj, line_no, item.path)
        raw_model = obj["message"].get("model")
        if isinstance(raw_model, str):
            raw_model = raw_model.strip()
        if isinstance(raw_model, str) and raw_model and raw_model != "<synthetic>":
            last_model = raw_model
        base_model = last_model or "claude-unknown"
        model = _apply_speed_marker(base_model, _is_fast_mode(usage, obj["message"]))
        cache_creation = _cache_creation_tokens(usage)
        duration_ms, first_token_ms = estimates.get(msg_id, (0, None))
        event = make_event(
            kind=KIND, source_key="call", ordinal=call_id,
            model=model,
            requested_at=ts,
            input_tokens=safe_int(usage.get("input_tokens")) + cache_creation,
            output_tokens=usage.get("output_tokens", 0), cached_input_tokens=usage.get("cache_read_input_tokens", 0),
            project=session_project or "unknown", session_id=item.path.stem,
            # 同一 message.id 的各块共用一份估算耗时,去重后落在保留的那一条上。
            duration_ms=duration_ms,
        )
        if event and first_token_ms is not None:
            event = replace(event, metadata={"first_token_ms": first_token_ms})
        if event:
            rank = _event_rank(event)
            current = seen.get(call_id)
            if current is None or rank > current[0]:
                seen[call_id] = (rank, event, anonymous)

    # 跨文件副本(同一 call 身份出现在拷贝的会话文件里)在整轮发现内统一取舍:
    # 后解析的低/零副本不能盖掉已选出的最高 usage score 记录(收据存在时
    # 导入器会更新 token 列),而高副本晚解析时允许覆盖先前的低副本。
    shared_best = item.context.get("cross_file_best")
    if not isinstance(shared_best, dict):
        shared_best = None
    scope = item.context.get("cross_file_scope")
    source_identity = str(item.path)
    for call_id, (rank, event, anonymous) in seen.items():
        if shared_best is not None:
            current = shared_best.get(call_id)
            if current is not None:
                current_rank, current_source = current
                if rank < current_rank:
                    continue
                if rank == current_rank and current_source != source_identity:
                    continue
        if not anonymous:
            persistent_rank = _cross_pass_rank(scope, call_id)
            if persistent_rank is not None and rank < persistent_rank:
                continue
            _cross_pass_record(scope, call_id, rank)
        if shared_best is not None:
            shared_best[call_id] = (rank, source_identity)
        events.append(event)
    return batch(events, count)
