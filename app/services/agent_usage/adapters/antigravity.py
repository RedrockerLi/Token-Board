"""Offline Antigravity conversation SQLite/protobuf adapter."""

import json
import os
import re
import sqlite3
import subprocess
import sys
from pathlib import Path
from urllib.request import Request, urlopen

from ..common import (
    batch,
    config_value,
    configured_extra_roots,
    make_event,
    project_name,
    safe_float,
    source,
    timestamp,
    walk_files,
)
from ..ir import ParseBatch, UsageSource
from .antigravity_support import (
    STEP_SOURCE_MODEL,
    STEP_SOURCE_USER,
    _MODEL_ID_NAMES,
    _MODEL_NORMALIZE_MAP,
    _PLACEHOLDER_MODEL_MAP,
    _available_tables,
    _db_has_usage,
    _decode_step_usage,
    _fields,
    _first,
    _has_token_usage,
    _legacy_model,
    _merge_cascade_usage,
    _message,
    _model_from_record,
    _normalize_model,
    _parse_gen_metadata_blob,
    _parse_retry_usages,
    _parse_usage_message,
    _read_step_rows,
    _read_usage_records,
    _resolve_usage_timestamp,
    _richer_usage_record,
    _row_index,
    _stable_identity,
    _step_timestamp,
    _string,
    _usage_identity_keys,
    _usage_score,
    _varint,
    _workspace,
)
from .record_identity import assign_ordinals

KIND = "antigravity"
LABEL = "Antigravity"
DEFAULT_PATH = Path.home() / ".gemini" / "antigravity"
_DEFAULT_PATH_AT_IMPORT = DEFAULT_PATH
ALWAYS_SCAN = True


def _default_antigravity_root() -> Path:
    """官方默认根:重定向 HOME 时跟随当前 home,显式补丁 DEFAULT_PATH 时尊重补丁。"""
    if DEFAULT_PATH != _DEFAULT_PATH_AT_IMPORT:
        return DEFAULT_PATH
    return Path.home() / ".gemini" / "antigravity"


def _env_text(env, name: str) -> str:
    value = env.get(name) if env is not None else None
    return str(value).strip() if value is not None else ""


def _absolute_path(value: str, home: Path) -> Path:
    text = value.strip()
    if text == "~":
        path = home
    elif text.startswith("~/") or text.startswith("~\\"):
        path = home / text[2:]
    else:
        path = Path(text)
    if not path.is_absolute():
        return Path(os.path.abspath(str(path)))
    return Path(os.path.normpath(str(path)))


def _orca_config_dir(home=None, env=None, platform=None) -> Path:
    home = Path.home() if home is None else Path(home)
    env = os.environ if env is None else env
    platform = sys.platform if platform is None else platform
    override = _env_text(env, "ORCA_CONFIG_DIR")
    if override:
        return _absolute_path(override, home)
    if platform == "darwin":
        return home / "Library" / "Application Support" / "orca"
    if platform == "win32":
        appdata = _env_text(env, "APPDATA")
        base = Path(appdata) if appdata else home / "AppData" / "Roaming"
        return base / "orca"
    xdg = _env_text(env, "XDG_CONFIG_HOME")
    base = Path(xdg) if xdg else home / ".config"
    return base / "orca"


def _directory_entries(directory: Path, warnings: list[str] | None = None):
    """对齐 vibe-usage 的 antigravityEntries:ENOENT 返回 None;自动发现模式把读取错误记入 warnings。"""
    try:
        with os.scandir(directory) as iterator:
            return list(iterator)
    except FileNotFoundError:
        return None
    except OSError as exc:
        if warnings is None:
            raise
        warnings.append(f"antigravity: cannot read directory {directory}: {exc}")
        return None


def _entry_is_dir(entry) -> bool:
    try:
        return entry.is_dir(follow_symlinks=False)
    except OSError:
        return False


def _entry_is_db_file(entry) -> bool:
    if not entry.name.endswith(".db"):
        return False
    try:
        return entry.is_file(follow_symlinks=False) or entry.is_symlink()
    except OSError:
        return False


def _has_cascade_db(directory: Path, warnings: list[str] | None = None) -> bool:
    entries = _directory_entries(directory, warnings)
    return bool(entries) and any(_entry_is_db_file(entry) for entry in entries)


def _acp_conversation_dirs(gemini_dir: Path, warnings: list[str] | None = None) -> list[Path]:
    entries = _directory_entries(gemini_dir, warnings) or []
    out = []
    for entry in entries:
        if not _entry_is_dir(entry):
            continue
        candidate = gemini_dir / entry.name / "conversations"
        if _has_cascade_db(candidate, warnings):
            out.append(candidate)
    return out


def _configured_antigravity_dirs(root: Path) -> list[Path]:
    """解析配置的额外根:legacy .gemini 路径、conversations、root/conversations、ACP。"""
    legacy = [
        directory for directory in (
            root / ".gemini" / "antigravity" / "conversations",
            root / ".gemini" / "antigravity-cli" / "conversations",
            root / ".gemini" / "antigravity-ide" / "conversations",
        )
        if _directory_entries(directory) is not None
    ]
    if legacy:
        return legacy
    if root.name == "conversations":
        return [root] if _has_cascade_db(root) else []
    direct = root / "conversations"
    if _has_cascade_db(direct):
        return [direct]
    return _acp_conversation_dirs(root)


def _t3_antigravity_db_dirs(home: Path | None = None, env=None):
    env = os.environ if env is None else env
    if _env_text(env, "VIBE_USAGE_ANTIGRAVITY_DIRS"):
        return [], []
    home = Path.home() if home is None else Path(home)
    provider = home / ".t3" / "userdata" / "providers" / "antigravity"
    warnings: list[str] = []
    profiles = _directory_entries(provider, warnings) or []
    out: list[Path] = []
    for profile in profiles:
        if not _entry_is_dir(profile):
            continue
        out.extend(_acp_conversation_dirs(provider / profile.name, warnings))
    return out, warnings


def _orca_has_conversation_db(directory: Path) -> bool:
    try:
        with os.scandir(directory) as iterator:
            for entry in iterator:
                if entry.name == "db.sqlite" or not entry.name.endswith(".db"):
                    continue
                try:
                    if entry.is_file(follow_symlinks=True):
                        return True
                except OSError:
                    continue
    except OSError:
        return False
    return False


def _orca_child_dirs(directory: Path) -> list[Path]:
    try:
        entries = list(os.scandir(directory))
    except OSError:
        return []
    out = []
    for entry in entries:
        try:
            is_link_or_dir = entry.is_dir(follow_symlinks=False) or entry.is_symlink()
        except OSError:
            is_link_or_dir = False
        if not is_link_or_dir:
            continue
        path = directory / entry.name
        try:
            if path.is_dir():
                out.append(path)
        except OSError:
            continue
    return out


def _orca_antigravity_conversation_dirs(home: Path | None = None, env=None,
                                        platform=None) -> list[Path]:
    env = os.environ if env is None else env
    if _env_text(env, "VIBE_USAGE_ANTIGRAVITY_DIRS"):
        return []
    sessions = _orca_config_dir(home, env, platform) / "agy-sessions"
    out = []
    for session in _orca_child_dirs(sessions):
        conversations = session / "conversations"
        if _orca_has_conversation_db(conversations):
            out.append(conversations)
    return sorted(out, key=str)

def _conversation_dirs(root: Path) -> list[Path]:
    if root.name == "conversations":
        return [root]
    if root.name in {"antigravity", "antigravity-cli", "antigravity-ide"}:
        return [
            root / "conversations",
            root.parent / "antigravity" / "conversations",
            root.parent / "antigravity-cli" / "conversations",
            root.parent / "antigravity-ide" / "conversations",
        ]
    if root.name == ".gemini":
        return [root / name / "conversations"
                for name in ("antigravity", "antigravity-cli", "antigravity-ide")]
    return [
        root / "conversations",
        root / "antigravity-cli" / "conversations",
        root / ".gemini" / "antigravity" / "conversations",
        root / ".gemini" / "antigravity-cli" / "conversations",
        root / ".gemini" / "antigravity-ide" / "conversations",
    ]


def _file_key(path: Path) -> Path:
    try:
        return path.resolve()
    except OSError:
        return path


def discover(software: dict, stop_event=None) -> list[UsageSource]:
    configured = config_value(software, "data_root", "path")
    fixture_dirs = os.environ.get("VIBE_USAGE_ANTIGRAVITY_DIRS", "").strip()
    raw_dirs: list[tuple[Path, bool, bool]] = []
    if configured:
        root = Path(configured).expanduser()
        if root.is_file():
            raw_dirs = [(root.parent, True, True)]
        else:
            raw_dirs = [(directory, True, True)
                        for directory in _conversation_dirs(root)]
    elif fixture_dirs:
        # This hook names conversation directories themselves and is useful
        # for relocated stores and test fixtures.
        raw_dirs = [
            (Path(value).expanduser(), False, False)
            for value in fixture_dirs.split(os.pathsep)
            if value.strip()
        ]
    else:
        raw_dirs = [(directory, False, False)
                    for directory in _conversation_dirs(_default_antigravity_root())]

    extra_roots = configured_extra_roots(software, KIND)
    discovery_warnings: list[str] = []
    for root in extra_roots:
        try:
            extra_dirs = _configured_antigravity_dirs(root)
        except OSError:
            discovery_warnings.append(
                f"antigravity: 额外根目录读取失败，已保留上次同步状态: {root}"
            )
            continue
        if not extra_dirs:
            discovery_warnings.append(
                f"antigravity: 额外根目录不可用，已保留上次同步状态: {root}"
            )
        raw_dirs.extend((directory, True, True) for directory in extra_dirs)
    if discovery_warnings:
        warning_path = extra_roots[0] if extra_roots else _default_antigravity_root()
        return [source(
            warning_path,
            key="antigravity-discovery",
            discovery_warnings=tuple(dict.fromkeys(discovery_warnings)),
        )]

    auto_warnings: list[str] = []
    if not fixture_dirs:
        home = Path.home()
        t3_dirs, t3_warnings = _t3_antigravity_db_dirs(home)
        auto_warnings.extend(t3_warnings)
        raw_dirs.extend((directory, False, True) for directory in t3_dirs)
        raw_dirs.extend(
            (directory, False, True)
            for directory in _orca_antigravity_conversation_dirs(home)
        )

    # The same directory can be reached through overlapping roots. Preserve a
    # strict flag when any route is explicitly configured so a broken DB cannot
    # be mistaken for an empty default store.
    directory_flags = {}
    for directory, strict, dedup in raw_dirs:
        try:
            key = directory.resolve()
        except OSError:
            key = directory
        previous = directory_flags.get(key)
        if previous is None:
            directory_flags[key] = [directory, strict, dedup]
        else:
            previous[1] = previous[1] or strict
            previous[2] = previous[2] or dedup

    candidates = []
    for key, (directory, strict, dedup) in directory_flags.items():
        for path in sorted(walk_files(directory, (".db", ".pb")), key=str):
            if path.name in {"db.sqlite", "db.pb"}:
                continue
            candidates.append({
                "path": path,
                "directory_key": key,
                "strict": strict,
                "dedup": dedup,
                "legacy": path.suffix == ".pb",
            })

    # Cascade id dedup: extra roots (strict) and auto-discovered T3/Orca
    # stores participate; the largest copy wins and a size tie keeps the
    # first discovered route (official/fixture stores first).
    dedup_ids = {
        candidate["path"].stem
        for candidate in candidates
        if candidate["dedup"] and not candidate["legacy"]
    }
    selected_copies = {}
    for candidate in candidates:
        if candidate["legacy"]:
            continue
        cascade_id = candidate["path"].stem
        if cascade_id not in dedup_ids:
            continue
        try:
            size = candidate["path"].stat().st_size
        except OSError:
            size = 0
        previous = selected_copies.get(cascade_id)
        if previous is None or size > previous[0]:
            selected_copies[cascade_id] = (size, _file_key(candidate["path"]))

    filtered = []
    for candidate in candidates:
        if candidate["legacy"]:
            filtered.append(candidate)
            continue
        cascade_id = candidate["path"].stem
        if cascade_id in dedup_ids:
            selected = selected_copies.get(cascade_id)
            if selected is not None and selected[1] != _file_key(candidate["path"]):
                continue
        filtered.append(candidate)

    db_paths_by_stem: dict[str, list[Path]] = {}
    for candidate in filtered:
        if candidate["legacy"]:
            continue
        db_paths_by_stem.setdefault(candidate["path"].stem, []).append(
            candidate["path"])

    usage_probe_cache: dict[Path, bool] = {}

    def has_usage(path: Path) -> bool:
        key = _file_key(path)
        if key not in usage_probe_cache:
            usage_probe_cache[key] = _db_has_usage(path)
        return usage_probe_cache[key]

    selected_candidates = []
    seen_legacy_ids: set[str] = set()
    for candidate in filtered:
        if candidate["legacy"]:
            # A legacy .pb is suppressed only when the corresponding cascade's
            # .db actually produced usage; an empty .db must not hide it.
            cascade_id = candidate["path"].stem
            if any(has_usage(path)
                   for path in db_paths_by_stem.get(cascade_id, ())):
                continue
            if cascade_id in seen_legacy_ids:
                continue
            seen_legacy_ids.add(cascade_id)
        selected_candidates.append(candidate)

    sources = {}
    auto_context = ({"auto_warnings": tuple(dict.fromkeys(auto_warnings))}
                    if auto_warnings else {})
    for candidate in selected_candidates:
        path = candidate["path"]
        key = _file_key(path)
        directory = directory_flags[candidate["directory_key"]][0]
        context = {
            "conversations_dir": directory,
            "strict": candidate["strict"],
            "legacy": candidate["legacy"],
            **auto_context,
        }
        if candidate["legacy"]:
            context["db_candidates"] = tuple(
                db_paths_by_stem.get(path.stem, ()))
        item = source(path, **context)
        previous = sources.get(key)
        if previous is None or (
                candidate["strict"] and not previous.context.get("strict")):
            sources[key] = item
    return list(sources.values())


def _parse_windows_process_list(text: str) -> list[dict[str, str]]:
    servers = []
    pid = ""
    command_line = ""

    def finish() -> None:
        if not pid or not command_line:
            return
        if re.search(r"(?:WMIC|powershell|pwsh)\.exe", command_line, re.I):
            return
        match = re.search(r"--csrf_token\s+([0-9a-f-]+)", command_line, re.I)
        if match:
            servers.append({"pid": pid, "csrf_token": match.group(1)})

    for raw in text.splitlines():
        line = raw.strip()
        is_pid = line.startswith("ProcessId=")
        is_command = line.startswith("CommandLine=")
        if line == "---" or (is_pid and pid) or (is_command and command_line):
            finish()
            pid = ""
            command_line = ""
        if is_pid:
            pid = line.split("=", 1)[1].strip()
        elif is_command:
            command_line = line.split("=", 1)[1].strip()
    finish()
    return servers


def _language_servers() -> list[dict[str, str]]:
    """Find running Antigravity language servers that expose legacy history."""
    if sys.platform == "win32":
        powershell_script = (
            'Get-CimInstance Win32_Process -Filter '
            '"CommandLine LIKE \'%antigravity%language_server%\'" | '
            'ForEach-Object { "---"; "ProcessId=" + $_.ProcessId; '
            '"CommandLine=" + $_.CommandLine }'
        )
        commands = [
            [executable, "-NoProfile", "-NonInteractive", "-Command", powershell_script]
            for executable in ("powershell.exe", "pwsh.exe")
        ]
        commands.append([
            "wmic", "process", "where", "CommandLine like '%antigravity%language_server%'",
            "get", "ProcessId,CommandLine", "/format:list",
        ])
        for command in commands:
            try:
                output = subprocess.check_output(
                    command, text=True, stderr=subprocess.DEVNULL, timeout=4,
                )
            except (OSError, subprocess.SubprocessError):
                continue
            if not output.strip():
                continue
            return _parse_windows_process_list(output)
        return []
    try:
        output = subprocess.check_output(
            ["ps", "aux"], text=True, stderr=subprocess.DEVNULL, timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    servers = []
    for line in output.splitlines():
        if "language_server" not in line.lower() or "antigravity" not in line.lower():
            continue
        if "grep" in line.lower():
            continue
        parts = line.split()
        if len(parts) < 2:
            continue
        match = re.search(r"--csrf_token\s+([0-9a-f-]+)", line, re.I)
        if match:
            servers.append({"pid": parts[1], "csrf_token": match.group(1)})
    return servers


def _listening_ports(pid: str) -> list[int]:
    try:
        if sys.platform == "win32":
            output = subprocess.check_output(
                ["netstat", "-ano"], text=True, stderr=subprocess.DEVNULL, timeout=5,
            )
            ports = []
            for line in output.splitlines():
                parts = line.split()
                if len(parts) < 5 or parts[-1] != str(pid) or "LISTENING" not in parts:
                    continue
                match = re.search(r":(\d+)$", parts[1])
                if match:
                    ports.append(int(match.group(1)))
            return ports
        output = subprocess.check_output(
            ["lsof", "-iTCP", "-sTCP:LISTEN", "-nP", "-a", "-p", str(pid)],
            text=True, stderr=subprocess.DEVNULL, timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    return [int(match.group(1)) for match in re.finditer(
        r":(\d+)\s+\(LISTEN\)", output,
    )]


def _rpc_post(port: int, method: str, body: dict, csrf_token: str,
              timeout: float = 10.0) -> dict:
    request = Request(
        f"http://127.0.0.1:{port}/exa.language_server_pb.LanguageServerService/{method}",
        data=json.dumps(body).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Connect-Protocol-Version": "1",
            "X-Codeium-Csrf-Token": csrf_token,
        },
        method="POST",
    )
    with urlopen(request, timeout=timeout) as response:
        status = getattr(response, "status", 200)
        if status >= 400:
            raise RuntimeError(f"Antigravity RPC returned HTTP {status}")
        payload = response.read()
    value = json.loads(payload.decode("utf-8"))
    return value if isinstance(value, dict) else {}


def _legacy_trajectory(cascade_id: str) -> dict | None:
    """Ask each running language server for a legacy `.pb` cascade."""
    for server in _language_servers():
        ports = _listening_ports(server.get("pid", ""))
        for port in ports:
            token = str(server.get("csrf_token") or "")
            try:
                _rpc_post(port, "GetWorkspaceInfos", {}, token, timeout=3.0)
                response = _rpc_post(
                    port, "GetCascadeTrajectory", {"cascadeId": cascade_id},
                    token,
                )
            except Exception:
                continue
            trajectory = response.get("trajectory") if isinstance(response, dict) else None
            if isinstance(trajectory, dict):
                return trajectory
    return None


def _parse_legacy(item: UsageSource, stop_event=None) -> ParseBatch:
    trajectory = _legacy_trajectory(item.path.stem)
    if trajectory is None:
        return batch(
            [], 0, skipped=True,
            warnings=(
                "antigravity: 旧格式会话暂时无法读取，请打开对应的 Antigravity IDE/App 后重试。",
            ),
        )
    metadata_root = trajectory.get("metadata")
    workspaces = metadata_root.get("workspaces", []) if isinstance(metadata_root, dict) else []
    project = "unknown"
    if isinstance(workspaces, list) and workspaces:
        workspace = workspaces[0] if isinstance(workspaces[0], dict) else {}
        repository = workspace.get("repository")
        if isinstance(repository, dict) and repository.get("computedName"):
            project = str(repository["computedName"])
        else:
            project = project_name(workspace.get("workspaceFolderAbsoluteUri"))

    entries = []
    metadata = trajectory.get("generatorMetadata")
    if not isinstance(metadata, list):
        metadata = []
    stopped = False
    for entry in metadata:
        if stop_event is not None and stop_event.is_set():
            stopped = True
            break
        chat_model = entry.get("chatModel") if isinstance(entry, dict) else None
        if not isinstance(chat_model, dict):
            continue
        started = chat_model.get("chatStartMetadata")
        started = started.get("createdAt") if isinstance(started, dict) else None
        requested_at = timestamp(started)
        if requested_at is None:
            continue
        retries = chat_model.get("retryInfos")
        if not isinstance(retries, list):
            retries = []
        for retry in retries:
            if not isinstance(retry, dict) or not isinstance(retry.get("usage"), dict):
                continue
            usage = retry["usage"]
            response_id = str(usage.get("responseId") or "").strip()
            # language server 序列化的是与 .db 行相同的 GeneratorMetadata
            # protobuf:outputTokens(字段 3)是总量,thinking 是其中一部分,
            # 按输出价计一次,不能计两次。
            total_output = safe_float(usage.get("outputTokens"))
            thinking = safe_float(usage.get("thinkingOutputTokens"))
            output_tokens = max(0, total_output - thinking)
            entries.append((response_id, dict(
                kind=KIND,
                source_key="response" if response_id else item.state_key,
                model=_legacy_model(chat_model),
                requested_at=requested_at,
                # request_log 没有 cache-creation 列,按本仓库惯例折入 input,
                # 与 .db 路径同一口径。
                input_tokens=(safe_float(usage.get("inputTokens"))
                              + safe_float(usage.get("cacheCreationTokens"))),
                output_tokens=output_tokens,
                cached_input_tokens=safe_float(usage.get("cacheReadTokens")),
                reasoning_output_tokens=max(thinking, total_output - output_tokens),
                project=project,
                session_id=item.path.stem,
            )))
    # 响应 id 是上游给的稳定身份;没有响应 id 的条目以前用"已产出事件数"当
    # 序号,前面任意一条变化就会整体移位。改用内容身份。
    fallback_ordinals = iter(assign_ordinals(
        [payload for response_id, payload in entries if not response_id]))
    events = []
    for response_id, payload in entries:
        ordinal = response_id or next(fallback_ordinals, None)
        if ordinal is None:
            continue
        event = make_event(**payload, ordinal=ordinal)
        if event:
            events.append(event)
    return batch(events, len(metadata), skipped=stopped)


def _parse_item(item: UsageSource, stop_event=None) -> ParseBatch:
    discovery_warnings = tuple(item.context.get("discovery_warnings") or ())
    if discovery_warnings:
        return batch([], 0, skipped=True, warnings=discovery_warnings)
    if item.context.get("legacy"):
        candidates = item.context.get("db_candidates")
        if candidates is None:
            sibling = item.path.with_suffix(".db")
            candidates = (sibling,) if sibling.is_file() else ()
        if any(_db_has_usage(Path(candidate)) for candidate in candidates):
            return batch([], 0)
        return _parse_legacy(item, stop_event)
    db = item.path
    if not db.is_file():
        return batch([], 0)
    strict = bool(item.context.get("strict"))
    try:
        tables = _available_tables(db)
        # steps 扫描同时拿到:只落在 step 上的用量、
        # gen_metadata 行缺失自带时间戳时的 idx → 时钟回退、会话事件。
        step_rows = _read_step_rows(db, strict=strict, tables=tables)
        records = _read_usage_records(db, strict=strict, tables=tables)
        workspace = _workspace(db, tables=tables)
    except (OSError, sqlite3.Error):
        if strict:
            directory = item.context.get("conversations_dir") or db.parent
            warning = (
                f"antigravity: 额外根目录读取失败，已保留上次同步数据: {directory}"
            )
        else:
            warning = (
                f"antigravity: 会话数据库读取失败，已保留上次同步状态: {db}"
            )
        return batch([], 0, skipped=True, warnings=(warning,))
    merged = _merge_cascade_usage(records, step_rows["usages"])
    record_count = len(records) + len(step_rows["usages"])
    events = []
    for index, record in enumerate(merged):
        if stop_event is not None and stop_event.is_set():
            return batch(events, record_count, skipped=True)
        # 时钟要么来自记录自身,要么来自同一 idx 的 steps.metadata
        # (generator 行可以没有 chatStartMetadata,时间戳此时按 idx 回退)。
        requested_at = _resolve_usage_timestamp(record, step_rows["timestamps"])
        if requested_at is None:
            continue
        # event_id 用组级身份而不是胜出副本的字段:同一调用换一份更丰富的
        # 副本时,增量导入的去重凭据保持不变。
        identity = record.get("identity")
        if identity:
            source_key, _, ordinal = identity.partition(":")
        else:
            source_key = item.state_key
            ordinal = record.get("source_idx")
            if ordinal is None:
                ordinal = index
        event = make_event(
            kind=KIND,
            source_key=source_key,
            ordinal=ordinal,
            model=record.get("model"),
            requested_at=requested_at,
            # request_log 没有 cache-creation 列,按本仓库惯例折入 input。
            input_tokens=record["input"] + record["cache_creation"],
            output_tokens=record["output"],
            cached_input_tokens=record["cache_read"],
            reasoning_output_tokens=record["thinking"],
            project=project_name(workspace),
            session_id=db.stem,
        )
        if event:
            events.append(event)
    return batch(events, record_count)


def parse(item: UsageSource, stop_event=None, **_) -> ParseBatch:
    result = _parse_item(item, stop_event)
    auto_warnings = tuple(item.context.get("auto_warnings") or ())
    if auto_warnings:
        result = batch(
            list(result.events),
            result.record_count,
            skipped=result.skipped,
            warnings=tuple(result.warnings) + auto_warnings,
        )
    return result
