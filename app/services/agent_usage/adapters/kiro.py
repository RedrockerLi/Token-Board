"""Kiro native sessions, estimates, and server-side credit snapshots."""

from __future__ import annotations

import base64
import binascii
import json
import math
import os
import re
import sys
from pathlib import Path

from ..common import (
    batch,
    config_value,
    iter_jsonl,
    make_event,
    project_name,
    read_json,
    safe_float,
    source,
    sqlite_rows_snapshot,
    timestamp,
    walk_files,
)
from ..ir import ParseBatch, UsageSource

KIND = "kiro"
LABEL = "Kiro"
DESCRIPTION = "Kiro CLI 会话与 credits 用量"
DEFAULT_PATH = Path.home() / ".kiro"
CHARS_PER_TOKEN = 4
IMAGE_TOKENS = 1600
ESTIMATE_MODEL = "kiro-token-estimate"
CREDIT_MODEL = "kiro-credits"
DEFAULT_CLI_SYSTEM_OVERHEAD_TOKENS = 0
NON_TEXT_KEYS = {
    "signature", "redactedContent", "toolUseId", "modelId", "message_id",
    "format", "id", "images",
}
# Kiro has multiple live stores (native streams, SQLite WAL, rotated logs).
# Parsing a source again is cheap compared with silently missing a new live
# record, and request_log.event_id keeps the pass idempotent.
ALWAYS_SCAN = True


def _env_path(name: str) -> Path | None:
    raw = os.environ.get(name, "").strip()
    return Path(raw).expanduser() if raw else None


def _unique_paths(paths) -> list[Path]:
    out = []
    seen = set()
    for path in paths:
        if path is None:
            continue
        try:
            key = path.resolve()
        except (OSError, RuntimeError):
            key = path
        if key in seen:
            continue
        seen.add(key)
        out.append(path)
    return out


def _default_app_path() -> Path:
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "Kiro"
    if sys.platform == "win32":
        appdata = os.environ.get("APPDATA", "").strip()
        base = (Path(appdata).expanduser() if appdata
                else Path.home() / "AppData" / "Roaming")
        return base / "Kiro"
    xdg = os.environ.get("XDG_CONFIG_HOME", "").strip()
    base = Path(xdg).expanduser() if xdg else Path.home() / ".config"
    return base / "Kiro"


def _configured_root(software: dict) -> Path | None:
    configured = config_value(software, "data_root", "path")
    return Path(configured).expanduser() if configured else None


def _root(software: dict) -> Path:
    configured = _configured_root(software)
    return configured if configured is not None else _default_app_path()


def _native_dir(root: Path | None = None) -> Path:
    override = _env_path("KIRO_CLI_SESSIONS_DIR")
    if override is not None:
        return override
    if root is not None:
        return root if root.name == "cli" else root / "sessions" / "cli"
    return Path.home() / ".kiro" / "sessions" / "cli"


def _archive_dir(root: Path | None = None) -> Path:
    override = _env_path("KIRO_SESSIONS_DIR")
    if override is not None:
        return override
    if root is not None:
        if root.name in {"sessions", ".kiro_sessions"}:
            return root
        legacy = root / "sessions"
        if legacy.is_dir():
            return legacy
    return Path.home() / ".kiro_sessions"


def _archive_dirs(root: Path | None = None) -> list[Path]:
    override = _env_path("KIRO_SESSIONS_DIR")
    if override is not None:
        return [override]
    candidates = []
    if root is not None:
        if root.name in {"sessions", ".kiro_sessions"}:
            candidates.append(root)
        else:
            candidates.append(root / "sessions")
    candidates.append(Path.home() / ".kiro_sessions")
    return _unique_paths(candidates)


def _platform_cli_db_path() -> Path:
    if sys.platform == "darwin":
        return (Path.home() / "Library" / "Application Support" / "kiro-cli"
                / "data.sqlite3")
    if sys.platform == "win32":
        appdata = os.environ.get("APPDATA", "").strip()
        base = (Path(appdata).expanduser() if appdata
                else Path.home() / "AppData" / "Roaming")
        return base / "kiro-cli" / "data.sqlite3"
    return Path.home() / ".local" / "share" / "kiro-cli" / "data.sqlite3"


def _cli_db_candidates(root: Path | None = None) -> list[Path]:
    override = _env_path("KIRO_CLI_DB_PATH")
    if override is not None:
        return [override]
    candidates = []
    if root is not None:
        if (root.suffix.lower() in {".db", ".sqlite", ".sqlite3"}
                or root.is_file()):
            candidates.append(root)
        candidates.extend([root / "data.sqlite3", root / "cli" / "data.sqlite3"])
    candidates.append(_platform_cli_db_path())
    return _unique_paths(candidates)


def _cli_db(root: Path | None = None) -> Path | None:
    return next((path for path in _cli_db_candidates(root) if path.is_file()),
                None)


def _user_candidates(root: Path | None = None) -> list[Path]:
    override = _env_path("KIRO_USER_PATH")
    if override is not None:
        return [override]
    base_override = _env_path("KIRO_BASE_PATH")
    if base_override is not None:
        try:
            resolved = base_override.resolve()
        except (OSError, RuntimeError):
            resolved = base_override
        return [resolved.parent.parent]
    candidates = []
    if root is not None:
        candidates.append(root if root.name == "User" else root / "User")
    candidates.append(_default_app_path() / "User")
    candidates.append(Path.home() / ".kiro" / "User")
    return _unique_paths(candidates)


def _user_path(root: Path | None = None) -> Path | None:
    return next((path for path in _user_candidates(root) if path.is_dir()),
                None)


def _base_candidates(root: Path | None = None) -> list[Path]:
    override = _env_path("KIRO_BASE_PATH")
    if override is not None:
        return [override]
    candidates = []
    if root is not None:
        candidates.append(root / "User" / "globalStorage" / "kiro.kiroagent")
        candidates.append(root / "globalStorage" / "kiro.kiroagent")
        candidates.append(root)
    candidates.append(_default_app_path() / "User" / "globalStorage"
                      / "kiro.kiroagent")
    # Older Kiro builds put the legacy telemetry under ~/.kiro itself.
    candidates.append(Path.home() / ".kiro")
    return _unique_paths(candidates)


def _base_path(root: Path | None = None) -> Path | None:
    return next((path for path in _base_candidates(root) if path.exists()), None)


def _q_client_logs(root: Path | None = None) -> list[Path]:
    user_path = _user_path(root)
    log_roots = []
    if user_path is not None:
        log_roots.append(user_path.parent / "logs")
    if root is not None:
        log_roots.append(root / "logs")
    else:
        log_roots.append(_default_app_path() / "logs")
        log_roots.append(Path.home() / ".kiro" / "logs")
    out = []
    seen = set()
    for log_root in _unique_paths(log_roots):
        for path in walk_files(log_root, ("q-client.log",)):
            try:
                key = path.resolve()
            except (OSError, RuntimeError):
                key = path
            if key in seen:
                continue
            seen.add(key)
            out.append(path)
        for path in walk_files(log_root, (".log",)):
            if not re.match(r"^q-client\.log\.\d+$", path.name):
                continue
            try:
                key = path.resolve()
            except (OSError, RuntimeError):
                key = path
            if key in seen:
                continue
            seen.add(key)
            out.append(path)
    return sorted(out, key=lambda path: str(path))


def _logs_root(path: Path) -> Path:
    for candidate in (path, *path.parents):
        if candidate.name == "logs":
            return candidate
    return path.parent


def _conversation_source(archives: list[Path], db: Path | None) -> UsageSource:
    anchor = db if db is not None else archives[0]
    return source(
        anchor,
        kind="conversation",
        archives=[str(path) for path in archives],
        db=str(db) if db is not None else None,
    )


def discover(software: dict, stop_event=None) -> list[UsageSource]:
    root = _configured_root(software)
    if root is not None and root.is_file():
        if root.suffix == ".jsonl":
            return [source(root, kind="native", session_dir=root.parent)]
        if root.suffix == ".json":
            return [_conversation_source([root], None)]
        return [_conversation_source([], root)]

    native_dir = _native_dir(root)
    native_files = sorted(walk_files(native_dir, (".jsonl",)),
                          key=lambda path: str(path))
    if native_files:
        out = []
        for path in native_files:
            meta = read_json(native_dir / f"{path.stem}.json", {})
            state = meta.get("session_state") if isinstance(meta, dict) else {}
            model_state = state.get("rts_model_state") if isinstance(state, dict) else {}
            model_info = model_state.get("model_info") if isinstance(model_state, dict) else {}
            out.append(source(
                path,
                kind="native",
                session_dir=native_dir,
                cwd=meta.get("cwd") if isinstance(meta, dict) else None,
                model=model_info.get("model_id") if isinstance(model_info, dict) else None,
            ))
        return out

    archives = []
    seen_archive = set()
    for archive_dir in _archive_dirs(root):
        for path in walk_files(archive_dir, (".json",)):
            try:
                key = path.resolve()
            except (OSError, RuntimeError):
                key = path
            if key in seen_archive:
                continue
            seen_archive.add(key)
            archives.append(path)
    archives.sort(key=lambda path: str(path))
    db = _cli_db(root)
    if archives or db:
        return [_conversation_source(archives, db)]

    if os.environ.get("VIBE_USAGE_KIRO_LEGACY_TOKENS") == "1":
        for base in _base_candidates(root):
            legacy_db = base / "dev_data" / "devdata.sqlite"
            legacy_jsonl = base / "dev_data" / "tokens_generated.jsonl"
            if legacy_db.is_file():
                return [source(legacy_db, kind="legacy-tokens")]
            if legacy_jsonl.is_file():
                return [source(legacy_jsonl, kind="legacy-tokens")]

    logs = _q_client_logs(root)
    if logs:
        # Parse the complete rotated-log set once. A fixed state key gives
        # snapshots stable event ids across rotations.
        return [source(logs[-1], key="credits", kind="credits", logs_root=str(_logs_root(logs[-1])))]
    return []


def _leaf_chars(value) -> int:
    if isinstance(value, str):
        return len(value)
    if isinstance(value, list):
        return sum(_leaf_chars(item) for item in value)
    if isinstance(value, dict):
        return sum(_leaf_chars(item) for key, item in value.items()
                   if key not in NON_TEXT_KEYS)
    return 0


def _estimate(value) -> int:
    return _leaf_chars(value) // CHARS_PER_TOKEN


def _image_tokens(value) -> int:
    """Estimate image tokens from PNG dimensions, falling back to 1600 each."""
    if not isinstance(value, dict):
        return 0
    images = value.get("images")
    if not isinstance(images, list):
        return 0
    total = 0
    for image in images:
        source = image.get("source") if isinstance(image, dict) else None
        raw_data = source.get("Bytes") if isinstance(source, dict) else None
        data = None
        if isinstance(raw_data, list):
            try:
                data = bytes(raw_data)
            except (TypeError, ValueError):
                data = None
        elif isinstance(raw_data, str):
            try:
                data = base64.b64decode(raw_data)
            except (ValueError, TypeError, binascii.Error):
                data = None
        if (data is not None and len(data) >= 24
                and data[:4] == b"\x89PNG"):
            width = int.from_bytes(data[16:20], "big")
            height = int.from_bytes(data[20:24], "big")
            total += width * height // 750
        else:
            total += IMAGE_TOKENS
    return total


def _js_len(value) -> int:
    if value is None:
        return 0
    if isinstance(value, str):
        return len(value)
    return len(str(value))


def _cli_model(raw) -> str:
    model = raw.strip() if isinstance(raw, str) else ""
    return model or ESTIMATE_MODEL


def _cli_system_overhead_tokens() -> int:
    raw = os.environ.get("KIRO_CLI_SYSTEM_OVERHEAD_TOKENS")
    if raw is None or not raw.strip():
        return DEFAULT_CLI_SYSTEM_OVERHEAD_TOKENS
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return 0
    if not math.isfinite(value) or value <= 0:
        return 0
    return int(value)


def _native(item: UsageSource) -> ParseBatch:
    events = []
    pending = 0
    cumulative = 0
    current_ts = None
    model = item.context.get("model")
    count = 0
    overhead = _cli_system_overhead_tokens()
    for line_no, obj in iter_jsonl(item.path):
        count = line_no
        data = obj.get("data") if isinstance(obj.get("data"), dict) else {}
        content = data.get("content") if isinstance(data.get("content"), list) else []
        if obj.get("kind") == "Prompt":
            meta = data.get("meta") if isinstance(data.get("meta"), dict) else {}
            stamp = meta.get("timestamp")
            if (isinstance(stamp, (int, float)) and not isinstance(stamp, bool)
                    and math.isfinite(stamp) and stamp > 0):
                parsed = timestamp(stamp)
                if parsed:
                    current_ts = parsed
            for part in content:
                if not isinstance(part, dict):
                    continue
                if part.get("kind") == "image":
                    pending += IMAGE_TOKENS
                else:
                    pending += _estimate(part.get("data"))
        elif obj.get("kind") == "ToolResults":
            for part in content:
                if isinstance(part, dict):
                    pending += _estimate(part.get("data"))
        elif obj.get("kind") == "AssistantMessage":
            output = reasoning = signature = 0
            for part in content:
                value = part.get("data") if isinstance(part, dict) else None
                if isinstance(value, dict):
                    candidate = value.get("modelId")
                    if isinstance(candidate, str) and candidate:
                        model = candidate
                if (isinstance(part, dict) and part.get("kind") == "thinking"
                        and isinstance(value, dict)):
                    reasoning += _js_len(value.get("text")) // CHARS_PER_TOKEN
                    # Signatures are not output, but are re-sent as context.
                    signature += _js_len(value.get("signature")) // CHARS_PER_TOKEN
                else:
                    output += _estimate(value)
            try:
                fallback_ts = timestamp(item.path.stat().st_mtime)
            except OSError:
                fallback_ts = None
            if pending > 0 or output > 0 or reasoning > 0:
                event = make_event(
                    kind=KIND, source_key=item.state_key, ordinal=line_no,
                    model=model or ESTIMATE_MODEL,
                    requested_at=current_ts or fallback_ts,
                    input_tokens=pending, output_tokens=output,
                    cached_input_tokens=cumulative + overhead,
                    reasoning_output_tokens=reasoning,
                    project=project_name(item.context.get("cwd") or "unknown"),
                    session_id=item.path.stem,
                )
                if event:
                    events.append(event)
            cumulative += pending + output + reasoning + signature
            pending = 0
        elif obj.get("kind") == "Compaction":
            cumulative = _estimate(data.get("summary"))
            pending = 0
    return batch(events, count)


def _number(value) -> float:
    """JavaScript ``Number(value) || 0`` semantics for timestamp fields."""
    if value is None:
        return 0.0
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return 0.0
    return number if math.isfinite(number) else 0.0


def _conversation_times(data) -> tuple[float, float]:
    """First and last turn request times, matching upstream extractConversationTimes."""
    turns = data.get("history") if isinstance(data, dict) else None
    if not isinstance(turns, list) or not turns:
        return 0.0, 0.0

    def turn_time(turn) -> float:
        if not isinstance(turn, dict):
            return 0.0
        meta = turn.get("request_metadata")
        if not isinstance(meta, dict):
            return 0.0
        return _number(meta.get("request_start_timestamp_ms"))

    first = turn_time(turns[0])
    last = turn_time(turns[-1])
    return first, (last or first)


def _archive_records(path: Path) -> list[dict]:
    value = read_json(path, {})
    if not isinstance(value, dict):
        return []
    conversation_id = value.get("conversation_id")
    data = value.get("value")
    if not conversation_id or not isinstance(data, dict):
        return []
    created_at = value.get("created_at")
    updated_at = value.get("updated_at")
    if created_at is None or updated_at is None:
        first, last = _conversation_times(data)
        if created_at is None:
            created_at = first
        if updated_at is None:
            updated_at = last
    cwd = value.get("cwd")
    if not isinstance(cwd, str) or not cwd:
        cwd = data.get("cwd")
    return [{
        "conversation_id": conversation_id,
        "cwd": cwd,
        "created_at": created_at or 0,
        "updated_at": updated_at or 0,
        "value": data,
    }]


def _db_tables(path: Path) -> set[str]:
    rows = sqlite_rows_snapshot(
        path, "SELECT name FROM sqlite_master WHERE type='table'")
    return {str(row[0]) for row in rows}


def _db_records(path: Path) -> list[dict]:
    records = []
    tables = _db_tables(path)
    if "conversations_v2" in tables:
        for row in sqlite_rows_snapshot(
            path,
            "SELECT conversation_id,key AS cwd,created_at,updated_at,value FROM conversations_v2",
        ):
            try:
                raw = row["value"]
                value = json.loads(raw) if isinstance(raw, str) else raw
            except (TypeError, ValueError, KeyError):
                continue
            conversation_id = row["conversation_id"]
            if not conversation_id or not isinstance(value, dict):
                continue
            records.append({
                "conversation_id": conversation_id,
                "cwd": row["cwd"],
                "created_at": row["created_at"],
                "updated_at": row["updated_at"],
                "value": value,
            })
    # Older Kiro CLI builds use `conversations` rather than `conversations_v2`.
    if "conversations" in tables:
        for row in sqlite_rows_snapshot(
            path, "SELECT key AS cwd,value FROM conversations"):
            try:
                raw = row["value"]
                value = json.loads(raw) if isinstance(raw, str) else raw
            except (TypeError, ValueError, KeyError):
                continue
            if not isinstance(value, dict) or not value.get("conversation_id"):
                continue
            created_at, updated_at = _conversation_times(value)
            records.append({
                "conversation_id": value.get("conversation_id"),
                "cwd": row["cwd"],
                "created_at": created_at,
                "updated_at": updated_at,
                "value": value,
            })
    return records


def _conversation_records(item: UsageSource) -> list[dict]:
    context = item.context or {}
    kind = context.get("kind")
    if kind == "conversation":
        records = []
        for raw in context.get("archives") or ():
            records.extend(_archive_records(Path(raw)))
        db = context.get("db")
        if db:
            records.extend(_db_records(Path(db)))
        return records
    if kind == "archive":
        return _archive_records(item.path)
    if kind == "conversation-db":
        return _db_records(item.path)
    if item.path.suffix == ".json":
        return _archive_records(item.path)
    return _db_records(item.path)


def _conversation_entries(item: UsageSource) -> ParseBatch:
    # Archive snapshots and the SQLite stores are one logical source. Keep the
    # newest copy per conversation_id before estimating; otherwise an old
    # archive copy would either duplicate or shadow the live database row.
    by_id = {}
    for record in _conversation_records(item):
        raw_id = record.get("conversation_id")
        if not raw_id:
            continue
        conversation_id = str(raw_id)
        updated = safe_float(record.get("updated_at"))
        current = by_id.get(conversation_id)
        if current is None or updated >= current[0]:
            by_id[conversation_id] = (updated, record)

    events = []
    for conversation_id, (_, record) in by_id.items():
        data = record.get("value")
        if not isinstance(data, dict):
            continue
        turns = data.get("history") if isinstance(data.get("history"), list) else []
        summary = data.get("latest_summary") or []
        cumulative = _estimate(summary)
        previous_assistant = 0
        for index, turn in enumerate(turns):
            if not isinstance(turn, dict):
                continue
            meta = turn.get("request_metadata") if isinstance(turn.get("request_metadata"), dict) else {}
            raw_ts = _number(meta.get("request_start_timestamp_ms"))
            requested_at = timestamp(raw_ts) if raw_ts > 0 else None
            if not requested_at:
                continue
            user_tokens = _estimate(turn.get("user")) + _image_tokens(turn.get("user"))
            assistant_tokens = _estimate(turn.get("assistant"))
            chunks = meta.get("time_between_chunks")
            output_tokens = len(chunks) if isinstance(chunks, list) else 0
            cache = cumulative if index > 0 else 0
            event = make_event(
                kind=KIND, source_key="conversation", ordinal=f"{conversation_id}:{index}",
                model=_cli_model(meta.get("model_id")),
                requested_at=requested_at,
                input_tokens=user_tokens + (previous_assistant if index > 0 else 0),
                output_tokens=output_tokens, cached_input_tokens=cache,
                project=project_name(record.get("cwd") or data.get("cwd")),
                session_id=conversation_id,
            )
            if event:
                events.append(event)
            cumulative += user_tokens + assistant_tokens
            previous_assistant = assistant_tokens
    return batch(events, len(by_id))


_LOG_RE = re.compile(r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d\.\d{3}) \[[^\]]+\] (\{.*\})$")


def _text_lines(path: Path):
    try:
        with path.open("r", encoding="utf-8", errors="replace") as handle:
            for line_no, line in enumerate(handle, 1):
                yield line_no, line
    except OSError:
        return


def _credit_snapshots(item: UsageSource) -> list[dict]:
    logs_root = Path(str(item.context.get("logs_root") or item.path.parent))
    files = sorted(walk_files(logs_root, ("q-client.log",)))
    for path in walk_files(logs_root, (".log",)):
        if re.match(r"^q-client\.log\.\d+$", path.name) and path not in files:
            files.append(path)
    snapshots = []
    for path in files:
        for _, raw in _text_lines(path):
            match = _LOG_RE.match(raw.strip())
            if not match:
                continue
            try:
                obj = json.loads(match.group(2))
            except (ValueError, TypeError):
                continue
            if obj.get("commandName") != "GetUsageLimitsCommand":
                continue
            output = obj.get("output") if isinstance(obj.get("output"), dict) else {}
            breakdowns = output.get("usageBreakdownList") or output.get("usageBreakdowns")
            if not isinstance(breakdowns, list):
                continue
            for breakdown in breakdowns:
                if not isinstance(breakdown, dict):
                    continue
                if str(breakdown.get("resourceType") or breakdown.get("type") or "").upper() != "CREDIT":
                    continue
                if str(breakdown.get("unit") or "").upper() != "INVOCATIONS":
                    continue
                free_trial = breakdown.get("freeTrialInfo") if isinstance(breakdown.get("freeTrialInfo"), dict) else {}
                values = [
                    breakdown.get("currentUsageWithPrecision"),
                    breakdown.get("currentUsage"),
                    free_trial.get("currentUsageWithPrecision"),
                    free_trial.get("currentUsage"),
                ]
                current = max((safe_float(value) for value in values), default=0.0)
                reset = str(breakdown.get("nextDateReset") or breakdown.get("resetDate") or "")
                requested_at = timestamp(match.group(1))
                if requested_at is not None:
                    snapshots.append({"timestamp": requested_at, "current": current, "reset": reset})
    return snapshots


def _credits(item: UsageSource) -> ParseBatch:
    unique = {}
    for snapshot in _credit_snapshots(item):
        key = (snapshot["timestamp"], snapshot["reset"], snapshot["current"])
        unique[key] = snapshot
    ordered = sorted(unique.values(), key=lambda value: value["timestamp"])
    events = []
    previous = None
    for snapshot in ordered:
        if previous is None or snapshot["reset"] != previous["reset"] or snapshot["current"] < previous["current"]:
            previous = snapshot
            continue
        delta = math.floor(snapshot["current"]) - math.floor(previous["current"])
        if delta > 0:
            event = make_event(
                kind=KIND, source_key="credits",
                ordinal=f"{snapshot['timestamp']}:{snapshot['reset']}:{snapshot['current']}",
                model=CREDIT_MODEL, requested_at=snapshot["timestamp"],
                output_tokens=delta, project="unknown",
            )
            if event:
                events.append(event)
        previous = snapshot
    return batch(events, len(ordered))


def _normalize_legacy_model(raw) -> str:
    model = raw.strip() if isinstance(raw, str) else ""
    if not model or model.lower() == "agent":
        return ESTIMATE_MODEL
    if model == model.lower() and "-" in model:
        return model
    model = re.sub(r"_\d{8}_v\d+_\d+$", "", model, flags=re.IGNORECASE)
    model = re.sub(r"_v\d+$", "", model, flags=re.IGNORECASE)
    return model.lower().replace("_", "-") or ESTIMATE_MODEL


def _legacy_tokens(item: UsageSource) -> ParseBatch:
    if item.path.suffix == ".jsonl":
        rows = []
        for _, obj in iter_jsonl(item.path):
            rows.append({
                "model": obj.get("model"),
                "prompt": obj.get("promptTokens"),
                "output": obj.get("generatedTokens"),
            })
    else:
        tables = _db_tables(item.path)
        if "tokens_generated" in tables:
            rows = sqlite_rows_snapshot(
                item.path,
                "SELECT id,model,tokens_prompt,tokens_generated,timestamp "
                "FROM tokens_generated "
                "WHERE tokens_prompt > 0 OR tokens_generated > 0 ORDER BY id",
            )
        else:
            rows = []
    events = []
    for index, row in enumerate(rows):
        if isinstance(row, dict):
            model = _normalize_legacy_model(row.get("model"))
            requested_at = timestamp(item.path.stat().st_mtime)
            prompt = row.get("prompt")
            output = row.get("output")
            ordinal = row.get("id", index)
        else:
            model = _normalize_legacy_model(row["model"])
            requested_at = timestamp(row["timestamp"])
            prompt = row["tokens_prompt"]
            output = row["tokens_generated"]
            ordinal = row["id"]
        event = make_event(
            kind=KIND, source_key="legacy", ordinal=ordinal, model=model,
            requested_at=requested_at, input_tokens=prompt, output_tokens=output,
            project="unknown", session_id=item.path.stem,
        )
        if event:
            events.append(event)
    return batch(events, len(rows))


def parse(item: UsageSource, stop_event=None, **_) -> ParseBatch:
    kind = item.context.get("kind")
    if kind == "native":
        return _native(item)
    if kind == "credits":
        return _credits(item)
    if kind == "legacy-tokens":
        return _legacy_tokens(item)
    return _conversation_entries(item)
