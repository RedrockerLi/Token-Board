"""Cline legacy task history and current SDK session adapter."""

from __future__ import annotations

import hashlib
import json
import os
import sys
from pathlib import Path
from stat import S_ISDIR, S_ISREG

from ..common import (
    batch,
    config_value,
    make_event,
    project_name,
    read_json,
    safe_int,
    source,
    timestamp,
)
from ..ir import ParseBatch, UsageSource
from .record_identity import assign_ordinals

KIND = "cline"
LABEL = "Cline"
DEFAULT_PATH = Path.home() / ".cline"
HOSTS = ("Code", "Cursor", "Windsurf", "VSCodium", "Code - Insiders", "Trae", "Trae CN")
# SDK session artifacts are rewritten by the desktop app independently of the
# legacy task-history state file.
ALWAYS_SCAN = True


class _ClineUnsupported(ValueError):
    """The SDK artifact shape is known but no longer supported."""


def _read_sdk_json(path: Path):
    """Read one SDK artifact while preserving format-vs-I/O failure classes."""
    text = path.read_text(encoding="utf-8")
    return json.loads(text)


def _digest(parts: tuple) -> str:
    payload = repr(parts).encode("utf-8", "surrogatepass")
    return hashlib.sha256(payload).hexdigest()[:16]


def _unique(paths: list[Path]) -> list[Path]:
    result = []
    seen = set()
    for path in paths:
        try:
            key = path.resolve()
        except OSError:
            key = path
        if key not in seen:
            seen.add(key)
            result.append(path)
    return result


def _expand_roots(roots: list[Path]) -> list[Path]:
    """Expand every store root with its ``data`` sibling, then deduplicate."""
    return _unique([candidate for root in roots
                    for candidate in (root, root / "data")])


def _roots(software: dict) -> list[Path]:
    configured = config_value(software, "data_root", "path")
    if configured:
        return _expand_roots([Path(configured).expanduser()])
    override = os.environ.get("VIBE_USAGE_CLINE_DIRS", "").strip()
    if override:
        return _expand_roots([Path(value.strip()).expanduser()
                              for value in override.split(os.pathsep)
                              if value.strip()])
    home = Path.home()
    if sys.platform == "darwin":
        base = home / "Library" / "Application Support"
    elif sys.platform == "win32":
        appdata = os.environ.get("APPDATA", "").strip()
        base = Path(appdata) if appdata else home / "AppData" / "Roaming"
    else:
        xdg = os.environ.get("XDG_CONFIG_HOME", "").strip()
        base = Path(xdg) if xdg else home / ".config"
    cline_dir = os.environ.get("CLINE_DIR", "").strip()
    configured_home = (Path(cline_dir).expanduser()
                       if cline_dir else home / ".cline")
    data_dir = os.environ.get("CLINE_DATA_DIR", "").strip()
    data_root = (Path(data_dir).expanduser()
                 if data_dir else configured_home / "data")
    roots = _unique([
        home / ".cline",
        configured_home,
        data_root,
        *[base / host / "User" / "globalStorage" / "saoudrizwan.claude-dev"
          for host in HOSTS],
    ])
    # Both a Cline home and its ``data`` directory are stores: the reference
    # resolver expands every root with its ``data`` sibling, so a relocated
    # ``CLINE_DIR`` that keeps the tasks under ``<dir>/data`` is found too.
    return _expand_roots(roots)


def _is_dir(path: Path, warnings: list[str] | None = None,
            failure_paths: list[Path] | None = None) -> bool:
    """Probe a directory while separating a missing path from an I/O failure.

    ``Path.is_dir`` swallows permission errors and reports ``False``; the
    reference resolver treats any error other than ENOENT/ENOTDIR as a fatal
    store error because sessions could not have been enumerated.
    """
    try:
        info = path.stat()
    except (FileNotFoundError, NotADirectoryError):
        return False
    except OSError as exc:
        if warnings is not None:
            warnings.append(f"cline: 无法读取数据目录 {path}: {exc}")
        if failure_paths is not None:
            failure_paths.append(path)
        return False
    return S_ISDIR(info.st_mode)


def _is_file(path: Path, warnings: list[str] | None = None,
             failure_paths: list[Path] | None = None) -> bool:
    try:
        info = path.stat()
    except (FileNotFoundError, NotADirectoryError):
        return False
    except OSError as exc:
        if warnings is not None:
            warnings.append(f"cline: 无法读取文件 {path}: {exc}")
        if failure_paths is not None:
            failure_paths.append(path)
        return False
    return S_ISREG(info.st_mode)


def _sdk_session_dirs(software: dict | None = None, *,
                      warnings: list[str] | None = None,
                      failure_paths: list[Path] | None = None) -> list[Path]:
    override = os.environ.get("VIBE_USAGE_CLINE_DIRS", "").strip()
    # ``_roots`` already expands every configured/override/default root with
    # its ``data`` sibling.
    candidates = [root / "sessions" for root in _roots(software or {})]
    if not override:
        explicit = os.environ.get("CLINE_SESSION_DATA_DIR", "").strip()
        if explicit:
            candidates.append(Path(explicit).expanduser())
    return [path for path in _unique(candidates)
            if _is_dir(path, warnings, failure_paths)]


def _sdk_artifacts(software: dict | None = None, *,
                   fatal_warnings: list[str] | None = None,
                   failure_paths: list[Path] | None = None) -> list[Path]:
    warnings = [] if fatal_warnings is None else fatal_warnings
    failed = [] if failure_paths is None else failure_paths
    artifacts = []
    for sessions_dir in _sdk_session_dirs(
            software, warnings=warnings, failure_paths=failed):
        try:
            children = list(sessions_dir.iterdir())
        except OSError as exc:
            failed.append(sessions_dir)
            warnings.append(f"cline: 无法读取会话目录 {sessions_dir}: {exc}")
            continue
        for child in children:
            if not _is_dir(child, warnings, failed):
                continue
            try:
                files = [path for path in child.iterdir()
                         if path.name.endswith(".messages.json")
                         and _is_file(path, warnings, failed)]
            except OSError as exc:
                failed.append(child)
                warnings.append(f"cline: 无法读取会话目录 {child}: {exc}")
                continue
            if files and _is_file(child / f"{child.name}.json",
                                  warnings, failed):
                artifacts.extend(files)
    return _unique(artifacts)


def discover(software: dict, stop_event=None) -> list[UsageSource]:
    candidates = {}
    for root in _roots(software):
        history = read_json(root / "state" / "taskHistory.json")
        if not isinstance(history, list):
            continue
        for item in history:
            if not isinstance(item, dict) or not item.get("id"):
                continue
            path = root / "tasks" / str(item["id"]) / "ui_messages.json"
            if path.is_file():
                identity = str(item.get("ulid") or item["id"])
                try:
                    stat = path.stat()
                    score = (stat.st_size, stat.st_mtime_ns)
                except OSError:
                    continue
                current = candidates.get(identity)
                if current is None or score > current[0]:
                    candidates[identity] = (score, path, item)
    out = [source(
        path,
        key=f"task:{identity}",
        task_id=str(item["id"]),
        task_identity=identity,
        task=item,
    ) for identity, (_, path, item) in candidates.items()]
    fatal_warnings: list[str] = []
    failure_paths: list[Path] = []
    artifacts = _sdk_artifacts(
        software, fatal_warnings=fatal_warnings, failure_paths=failure_paths)
    if fatal_warnings:
        warning_path = failure_paths[0] if failure_paths else (
            artifacts[0] if artifacts else DEFAULT_PATH)
        out.append(source(
            warning_path,
            key="cline-sdk",
            sdk=True,
            sdk_paths=artifacts,
            discovery_warnings=tuple(dict.fromkeys(fatal_warnings)),
        ))
    elif artifacts:
        out.append(source(artifacts[0], key="cline-sdk", sdk_paths=artifacts,
                          sdk=True))
    return out


def _parse_legacy(item: UsageSource) -> ParseBatch:
    messages = read_json(item.path)
    if not isinstance(messages, list):
        return batch([], 0)
    task = item.context.get("task") or {}
    project = project_name(task.get("cwdOnTaskInitialization")
                           or task.get("shadowGitConfigWorkTree")
                           or task.get("cwd"))
    fallback_model = str(task.get("modelId") or "cline-unknown")
    # A task's ui_messages array can be rewritten (resume, truncate), so the
    # array index is not the record's identity; its own fields are.
    payloads = []
    for message in messages:
        if not isinstance(message, dict):
            continue
        ts = timestamp(message.get("ts"))
        if message.get("type") != "say" or message.get("say") != "api_req_started":
            continue
        try:
            info = json.loads(message.get("text") or "{}")
        except (ValueError, TypeError):
            continue
        if not isinstance(info, dict):
            continue
        payloads.append(dict(
            kind=KIND,
            source_key=f"task:{item.context.get('task_identity') or item.context.get('task_id')}",
            model=info.get("model") or fallback_model,
            requested_at=ts,
            input_tokens=info.get("tokensIn", 0) + info.get("cacheWrites", 0),
            output_tokens=info.get("tokensOut", 0),
            cached_input_tokens=info.get("cacheReads", 0),
            project=project,
            session_id=item.context.get("task_id"),
        ))
    events = []
    for payload, ordinal in zip(payloads, assign_ordinals(payloads)):
        if ordinal is None:
            continue
        event = make_event(**payload, ordinal=ordinal)
        if event:
            events.append(event)
    return batch(events, len(messages))


def _sdk_parse(item: UsageSource, stop_event=None) -> ParseBatch:
    discovery_warnings = tuple(item.context.get("discovery_warnings") or ())
    if discovery_warnings:
        return batch([], 0, skipped=True, warnings=discovery_warnings)
    records = {}
    warnings = []
    fatal_warnings = []
    record_count = 0
    paths = item.context.get("sdk_paths") or [item.path]
    paths = sorted((Path(path) for path in paths), key=str)

    # Restored/forked SDK artifacts retain message ids and timestamps.  Process
    # the earliest manifest first so a copied record keeps the same logical
    # session attribution as the reference parser, independent of directory
    # name or filesystem traversal order. The main loop still validates and
    # reports every manifest, so this ordering probe is best-effort only.
    def _started_sort_key(messages_path: Path) -> tuple[str, str, str]:
        session_id = messages_path.parent.name
        try:
            manifest = _read_sdk_json(
                messages_path.parent / f"{session_id}.json")
        except (OSError, UnicodeDecodeError, ValueError, TypeError):
            return ("", session_id, str(messages_path))
        started = timestamp(manifest.get("started_at")) \
            if isinstance(manifest, dict) else None
        return (started or "", session_id, str(messages_path))

    paths.sort(key=_started_sort_key)
    for messages_path in paths:
        session_dir = messages_path.parent
        session_id = session_dir.name
        try:
            manifest = _read_sdk_json(session_dir / f"{session_id}.json")
            if not isinstance(manifest, dict) or type(manifest.get("version")) is not int \
                    or manifest.get("version") != 1 \
                    or manifest.get("session_id") != session_id:
                raise _ClineUnsupported(
                    f"不支持或不一致的会话清单 {session_dir}")
        except _ClineUnsupported as exc:
            fatal_warnings.append(f"cline: {exc}")
            continue
        except (OSError, UnicodeDecodeError, ValueError, TypeError) as exc:
            warnings.append(f"cline: 无法读取会话清单 {session_dir}: {exc}")
            continue
        try:
            payload = _read_sdk_json(messages_path)
            origin = payload.get("origin") if isinstance(payload, dict) \
                and isinstance(payload.get("origin"), dict) else {}
            if not isinstance(payload, dict) or type(payload.get("version")) is not int \
                    or payload.get("version") != 1 \
                    or not isinstance(payload.get("messages"), list) \
                    or not isinstance(payload.get("sessionId"), str) \
                    or (payload.get("sessionId") != session_id
                        and origin.get("parentThreadId") != session_id):
                raise _ClineUnsupported(
                    f"不支持或不一致的会话文件 {messages_path}")
        except _ClineUnsupported as exc:
            fatal_warnings.append(f"cline: {exc}")
            continue
        except (OSError, UnicodeDecodeError, ValueError, TypeError) as exc:
            warnings.append(f"cline: 无法读取会话 {messages_path}: {exc}")
            continue
        project = project_name(manifest.get("workspace_root") or manifest.get("cwd"))
        started = timestamp(manifest.get("started_at")) or ""
        record_count += len(payload["messages"])
        # Anonymous messages are identified by artifact/role/timestamp instead
        # of array index; inserting a user message shifts every later index and
        # would otherwise hand imported records new ids.
        anonymous: dict[tuple, int] = {}
        for message in payload["messages"]:
            if stop_event is not None and stop_event.is_set():
                return batch([], record_count, skipped=True, warnings=warnings)
            if not isinstance(message, dict):
                continue
            role = message.get("role")
            if not isinstance(role, str) or role not in {"user", "assistant"}:
                continue
            metadata = message.get("metadata") if isinstance(message.get("metadata"), dict) else {}
            content = message.get("content") if isinstance(message.get("content"), list) else []
            display_role = metadata.get("displayRole")
            if role == "user" and (
                    payload.get("agent") != "lead" or metadata.get("kind")
                    or metadata.get("userRunSpan") == 0
                    or (isinstance(display_role, str)
                        and display_role in {"system", "status", "error", "tool"})
                    or any(isinstance(block, dict)
                           and isinstance(block.get("type"), str)
                           and block.get("type") in {"tool_result", "tool-result"}
                           for block in content)):
                continue
            raw_ts = message.get("ts")
            if isinstance(raw_ts, bool) or not isinstance(raw_ts, (int, float)):
                continue
            try:
                ts = timestamp(raw_ts)
            except (ValueError, OverflowError):
                continue
            if ts is None:
                continue
            metric = message.get("metrics") if role == "assistant" \
                and isinstance(message.get("metrics"), dict) else {}
            input_total = safe_int(metric.get("inputTokens"))
            cache = min(input_total, safe_int(metric.get("cacheReadTokens")))
            output = safe_int(metric.get("outputTokens"))
            model_info = message.get("modelInfo") if isinstance(message.get("modelInfo"), dict) else {}
            model = model_info.get("id") or manifest.get("model") or "cline-unknown"
            record = {
                "model": model,
                "input": input_total - cache,
                "output": output,
                "cache": cache,
                "project": project,
                "session_id": session_id,
                "started": started,
                "requested_at": ts,
            }
            raw_id = message.get("id")
            if raw_id:
                identity = str(raw_id)
            else:
                # Tokens and model are mutable while a reply streams; only
                # the artifact, role and timestamp identify an id-less record
                # across rewrites.  The occurrence counter keeps repeated
                # anonymous records distinct.
                signature = (payload["sessionId"], role, ts)
                occurrence = anonymous.get(signature, 0)
                anonymous[signature] = occurrence + 1
                identity = f"anonymous:{_digest(signature)}:{occurrence}"
            key = (identity, role, ts)
            old = records.get(key)
            score = record["input"] + record["output"] + record["cache"]
            old_score = (old["input"] + old["output"] + old["cache"]
                         if old else -1)
            if old is None or score > old_score:
                if old is not None:
                    record["session_id"] = old["session_id"]
                    record["project"] = old["project"]
                records[key] = record

    if fatal_warnings:
        return batch([], record_count, skipped=True,
                     warnings=warnings + fatal_warnings)
    events = []
    for key, record in records.items():
        # The ordinal is the record's stable identity (message id, or content
        # fallback, plus role and timestamp), never its position in the merged
        # record set: adding a user message or an earlier session must not
        # re-key records that were already imported.
        event = make_event(
            kind=KIND, source_key="sdk", ordinal=_digest(key),
            model=record["model"], requested_at=record["requested_at"],
            input_tokens=record["input"], output_tokens=record["output"],
            cached_input_tokens=record["cache"], project=record["project"],
            session_id=record["session_id"],
        )
        if event:
            events.append(event)
    return batch(events, record_count, warnings=warnings)


def parse(item: UsageSource, stop_event=None, **_) -> ParseBatch:
    if item.context.get("sdk"):
        return _sdk_parse(item, stop_event)
    return _parse_legacy(item)
