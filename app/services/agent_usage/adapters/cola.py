"""Cola 1.4.4 Pi-compatible session adapter."""

from __future__ import annotations

import json
import os
from pathlib import Path

from ..common import (
    batch,
    config_value,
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

KIND = "cola"
LABEL = "Cola"
DESCRIPTION = "Cola 本地用量"
DEFAULT_PATH = Path.home() / ".cola" / "sessions"
# 一份拷贝可能新增在非代表文件里,代表文件的 stat 看不到它。
ALWAYS_SCAN = True


def get_sessions_dir(software: dict | None = None) -> Path:
    if software:
        override = config_value(software, "data_root", "path")
        if override:
            root = Path(override).expanduser()
            return root if root.name == "sessions" or not (root / "sessions").is_dir() else root / "sessions"
    env_dir = os.environ.get("VIBE_USAGE_COLA_SESSIONS", "").strip()
    if env_dir:
        return Path(env_dir).expanduser()
    data_dir = os.environ.get("COLA_DATA_DIR", "").strip()
    if data_dir:
        return Path(data_dir).expanduser() / "sessions"
    return DEFAULT_PATH


def discover(software: dict, stop_event=None) -> list[UsageSource]:
    sessions_dir = get_sessions_dir(software)
    if not sessions_dir.is_dir():
        return []
    paths = []
    try:
        for path in walk_files(sessions_dir, (".jsonl",)):
            if stop_event is not None and stop_event.is_set():
                break
            paths.append(path)
    except OSError as err:
        return [source(
            sessions_dir,
            key=f"{KIND}-discovery",
            discovery_warnings=(f"cola: 无法读取会话目录 {sessions_dir}: {err}",),
        )]
    if not paths:
        return []
    paths.sort(key=str)
    # A copied transcript lives in another file with its own session header.
    # The copy decision needs every file at once, so the whole session store
    # is one source (like Hermes' multiple databases).
    return [source(
        paths[0],
        sessions_root=sessions_dir,
        session_files=tuple(paths),
    )]


def _canonical_path(path: Path) -> str:
    try:
        return str(path.resolve())
    except (OSError, RuntimeError):
        return str(path)


def _record_key(record_id, timestamp_value: int | None, parent_id,
                role, model) -> str:
    """Composite identity for Cola transcripts copied into new sessions.

    Cola copies a transcript under a new session header but keeps each
    message's short id, which is only unique inside one session.  Matching on
    id alone would merge unrelated short ids; id + time + parent + role + model
    identifies the same copied record across sessions.
    """
    return json.dumps(
        [record_id, timestamp_value, parent_id, role, model],
        ensure_ascii=False,
        separators=(",", ":"),
        default=str,
    )


def _safe_timestamp_ms(value) -> int | None:
    try:
        return timestamp_ms(value)
    except (TypeError, ValueError, OverflowError):
        return None


def _owner_is_earlier(candidate: tuple, owner: dict) -> bool:
    started_ms, session_id, path = candidate
    owner_started = owner["started_ms"]
    if started_ms != owner_started:
        if owner_started is None:
            return True
        if started_ms is None:
            return False
        return started_ms < owner_started
    if session_id != owner["session_id"]:
        return session_id < owner["session_id"]
    return path < owner["path"]


def _event_model(message: dict, obj: dict) -> str:
    value = (
        message.get("model")
        or message.get("modelId")
        or obj.get("model")
        or obj.get("modelId")
        or "unknown"
    )
    return str(value).strip() or "unknown"


def parse(item: UsageSource, stop_event=None, **_) -> ParseBatch:
    discovery_warnings = tuple(item.context.get("discovery_warnings") or ())
    if discovery_warnings:
        return batch([], 0, skipped=True, warnings=discovery_warnings)
    raw_files = item.context.get("session_files")
    if isinstance(raw_files, (list, tuple)) and raw_files:
        paths = [Path(path) for path in raw_files]
    else:
        paths = [item.path]
    if not any(path.is_file() for path in paths):
        return batch([], 0)

    entries_by_key: dict[str, dict] = {}
    record_owners: dict[str, dict] = {}
    ordered_entries: list[dict] = []
    seen_files: set[str] = set()
    count = 0

    try:
        for path in paths:
            if stop_event is not None and stop_event.is_set():
                break
            canonical = _canonical_path(path)
            if canonical in seen_files:
                continue
            seen_files.add(canonical)

            session_id = path.stem
            project = "unknown"
            started_ms: int | None = None
            seen_header = False

            for line_no, obj in iter_jsonl(path):
                count = max(count, line_no)
                if stop_event is not None and stop_event.is_set():
                    break
                if not isinstance(obj, dict):
                    continue
                record_type = obj.get("type")
                if record_type == "session":
                    # A copied file appends its own header before the copied
                    # messages; only the first header names this session.
                    if seen_header:
                        continue
                    seen_header = True
                    if obj.get("id"):
                        session_id = str(obj.get("id"))
                    # Scope slugs may identify channels or people, not projects.
                    # Only the session header's cwd supplies a project.
                    cwd = obj.get("cwd")
                    if cwd:
                        project = project_name(cwd, "unknown")
                    header_ts = obj.get("timestamp")
                    started_ms = (
                        _safe_timestamp_ms(header_ts) if header_ts else None)
                    continue
                if record_type != "message":
                    continue
                message = obj.get("message")
                if not isinstance(message, dict):
                    continue
                role = message.get("role")
                if role != "assistant":
                    continue

                raw_ts = obj.get("timestamp") or message.get("timestamp")
                try:
                    ts = timestamp(raw_ts)
                    ts_ms = _safe_timestamp_ms(raw_ts) if raw_ts else None
                except (TypeError, ValueError, OverflowError):
                    ts, ts_ms = None, None
                if ts is None:
                    continue
                model = _event_model(message, obj)
                record_id = obj.get("id")

                record_key = None
                if record_id:
                    if raw_ts and ts_ms is not None:
                        record_key = _record_key(
                            record_id, ts_ms, obj.get("parentId"), role, model)
                    else:
                        record_key = json.dumps(
                            ["session", session_id, record_id],
                            ensure_ascii=False,
                            separators=(",", ":"),
                            default=str,
                        )
                    candidate = (started_ms, session_id, canonical)
                    owner = record_owners.get(record_key)
                    if owner is None or _owner_is_earlier(candidate, owner):
                        record_owners[record_key] = {
                            "started_ms": started_ms,
                            "session_id": session_id,
                            "project": project,
                            "path": canonical,
                        }

                usage = message.get("usage")
                if not isinstance(usage, dict):
                    continue

                cache_read = safe_int(usage.get("cacheRead", usage.get("cacheReadInputTokens", 0)))
                cache_write = safe_int(usage.get("cacheWrite", usage.get("cacheCreationInputTokens", 0)))
                reasoning = safe_int(usage.get("reasoning", usage.get("reasoningTokens", 0)))
                raw_input = safe_int(usage.get("input", usage.get("inputTokens", 0)))
                raw_output = safe_int(usage.get("output", usage.get("outputTokens", 0)))

                input_tokens = raw_input + cache_write
                output_tokens = max(0, raw_output - reasoning)
                score = input_tokens + output_tokens + cache_read + reasoning
                if score <= 0:
                    continue

                entry_data = {
                    "score": score,
                    "model": model,
                    "requested_at": ts,
                    "input_tokens": input_tokens,
                    "output_tokens": output_tokens,
                    "cached_input_tokens": cache_read,
                    "reasoning_output_tokens": reasoning,
                    "project": project,
                    "session_id": session_id,
                    "record_id": record_id,
                    "record_key": record_key,
                    "path": path,
                    "line_no": line_no,
                }
                if record_key is None:
                    ordered_entries.append(entry_data)
                    continue
                current = entries_by_key.get(record_key)
                if current is None:
                    entries_by_key[record_key] = entry_data
                    ordered_entries.append(entry_data)
                elif score > current["score"]:
                    # Keep the richer copy's usage; ownership stays with the
                    # earliest session (resolved below).
                    current.update(entry_data)
    except OSError as err:
        return batch([], 0, skipped=True, warnings=(f"cola: cannot read {item.path}: {err}",))

    events = []
    for entry in ordered_entries:
        record_key = entry["record_key"]
        if record_key is not None:
            owner = record_owners.get(record_key)
            event_session_id = owner["session_id"] if owner else entry["session_id"]
            event_project = owner["project"] if owner else entry["project"]
            # The record key is the same for every copied file and does not
            # depend on which session currently owns the record.
            source_key = "record"
            ordinal = record_key
        else:
            event_session_id = entry["session_id"]
            event_project = entry["project"]
            source_key = (
                item.state_key if entry["path"] == item.path
                else str(entry["path"])
            )
            ordinal = entry["line_no"]
        event = make_event(
            kind=KIND,
            source_key=source_key,
            ordinal=ordinal,
            model=entry["model"],
            requested_at=entry["requested_at"],
            input_tokens=entry["input_tokens"],
            output_tokens=entry["output_tokens"],
            cached_input_tokens=entry["cached_input_tokens"],
            reasoning_output_tokens=entry["reasoning_output_tokens"],
            project=event_project,
            session_id=event_session_id,
        )
        if event:
            events.append(event)

    return batch(events, count)
