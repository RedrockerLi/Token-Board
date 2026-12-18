"""Trae CLI rollout and legacy trace adapter.

Trae CLI 2.x writes Codex-shaped rollouts under ``YYYY/MM/DD`` directories
(``sessions/`` and ``archived_sessions/``) and keeps the 1.x per-session
``traces.jsonl`` layout in the legacy cache directory.  A rollout call is
written twice - durable ``token_usage_record`` and UI ``event_msg`` /
``token_count`` - and forks replay copied history with fresh outer timestamps.
The parser mirrors the reference ``trae-cli`` implementation: it merges every
resolved cache directory into one scan, suppresses display mirrors of native
records, counts copied fork history once, and only places a copied record in
its original time bucket when the log itself proves that bucket (pre-fork
timestamp, preserved ``sampledAt``, or a single-bucket task).  Otherwise the
copy is withheld with a warning instead of inflating the fork's timestamp.
"""

from __future__ import annotations

import calendar
import hashlib
import json
import logging
import math
import os
import re
import sys
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import Any, Iterator

from app.core.time import UTC, format_utc, parse_external_timestamp
from ..common import (
    batch,
    config_value,
    make_event,
    project_name,
    read_json,
    source,
    timestamp,
)
from ..ir import ParseBatch, UsageEvent, UsageSource

KIND = "trae-cli"
LABEL = "Trae CLI"
if sys.platform == "darwin":
    DEFAULT_PATH = Path.home() / "Library" / "Caches" / "trae-cli" / "sessions"
elif sys.platform == "win32":
    DEFAULT_PATH = Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local")) / "trae-cli" / "cache" / "sessions"
else:
    DEFAULT_PATH = Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache")) / "trae-cli" / "sessions"
PRIMARY = "model.stream.eino"
FAILOVER = "model.generate"
FALLBACK = ("model.real_call", "model.call")
ALWAYS_SCAN = True
log = logging.getLogger(__name__)

# Keep an unreadable snapshot from masquerading as "no usage": the importer
# preserves the previous cursor (and does not overwrite buckets) on a skip.
READ_FAILED_WARNING = "trae-cli: could not read local session logs; skipped this scan"
WITHHELD_WARNING = "trae-cli: original time bucket unavailable for {count} copied usage records"
_DATE_DIRECTORY = (re.compile(r"^\d{4}$"), re.compile(r"^\d{2}$"), re.compile(r"^\d{2}$"))
_UNSET = object()


# ---------------------------------------------------------------------------
# Small JavaScript-compatible value helpers
# ---------------------------------------------------------------------------


def _js_truthy(value: Any) -> bool:
    if value is None or value is False:
        return False
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value == value and value != 0
    if isinstance(value, str):
        return value != ""
    return True


def _js_or(*values: Any) -> Any:
    for value in values:
        if _js_truthy(value):
            return value
    return values[-1] if values else None


def _normalize_number(value: int | float) -> int | float:
    if isinstance(value, float) and value.is_integer():
        return int(value)
    return value


def _to_count(value: Any) -> int | float:
    """Coerce a token count the way the reference ``toCount`` does."""
    if value is None:
        return 0
    if isinstance(value, bool):
        number = 1.0 if value else 0.0
    else:
        try:
            number = float(value)
        except (TypeError, ValueError, OverflowError):
            return 0
    if not math.isfinite(number) or number <= 0:
        return 0
    return _normalize_number(number)


def _js_number(value: Any) -> int | float | None:
    if value is None:
        return 0
    if isinstance(value, bool):
        return 1 if value else 0
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(number):
        return None
    return _normalize_number(number)


def _read_total(usage: Any) -> int | float | None:
    if not isinstance(usage, dict):
        return None
    total = usage.get("total_tokens")
    if isinstance(total, bool) or not isinstance(total, (int, float)):
        return None
    if not math.isfinite(total) or total < 0:
        return None
    return _normalize_number(total)


def _parse_date_ms(value: Any) -> int | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    try:
        parsed = parse_external_timestamp(text)
    except (ValueError, OverflowError):
        return None
    if parsed is None:
        return None
    utc = parsed.astimezone(UTC) if parsed.tzinfo else parsed.replace(tzinfo=UTC)
    return calendar.timegm(utc.utctimetuple()) * 1000 + utc.microsecond // 1000


def _format_ms(ms: int) -> str:
    return format_utc(datetime.fromtimestamp(ms // 1000, UTC))


def _round_half_hour_ms(ms: int) -> int:
    moment = datetime.fromtimestamp(ms // 1000, UTC)
    minute = 0 if moment.minute < 30 else 30
    rounded = moment.replace(minute=minute, second=0, microsecond=0)
    return calendar.timegm(rounded.utctimetuple()) * 1000


def _epoch_seconds_ms(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if not math.isfinite(value) or value <= 0 or value > 9_007_199_254_740_991:
        return None
    if float(value) != int(value):
        return None
    return int(value) * 1000


def _dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _project_from_cwd(value: Any, fallback: str = "unknown") -> str:
    if not isinstance(value, str):
        return fallback
    return project_name(value, fallback)


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8", "surrogatepass")).hexdigest()[:32]


# ---------------------------------------------------------------------------
# Root resolution and discovery
# ---------------------------------------------------------------------------


def _legacy_cache_dir() -> Path:
    home = Path.home()
    if sys.platform == "darwin":
        return home / "Library" / "Caches" / "trae-cli" / "sessions"
    if sys.platform == "win32":
        local = os.environ.get("LOCALAPPDATA", "").strip()
        base = Path(local).expanduser() if local else home / "AppData" / "Local"
        return base / "trae-cli" / "cache" / "sessions"
    xdg = os.environ.get("XDG_CACHE_HOME", "").strip()
    base = Path(xdg).expanduser() if xdg else home / ".cache"
    return base / "trae-cli" / "sessions"


def _resolve_cache_dirs(software: dict) -> list[Path]:
    configured = config_value(software, "data_root", "path")
    override = configured or os.environ.get("VIBE_USAGE_TRAE_CLI_SESSIONS", "").strip()
    if override:
        return [Path(override).expanduser()]
    home = Path.home()
    shared = os.environ.get("TRAE_HOME", "").strip()
    shared_home = Path(shared).expanduser() if shared else home / ".trae"
    cli_env = os.environ.get("TRAECLI_HOME", "").strip()
    cli_home = Path(cli_env).expanduser() if cli_env else shared_home / "cli"
    candidates = [
        _legacy_cache_dir(),
        cli_home / "sessions",
        cli_home / "archived_sessions",
    ]
    dirs: list[Path] = []
    seen: set[str] = set()
    for path in candidates:
        key = str(path)
        if key not in seen:
            seen.add(key)
            dirs.append(path)
    return dirs


def discover(software: dict, stop_event=None) -> list[UsageSource]:
    candidates = _resolve_cache_dirs(software)
    existing: list[Path] = []
    for path in candidates:
        if stop_event is not None and stop_event.is_set():
            break
        try:
            path.stat()
        except OSError:
            log.debug("Trae CLI session root is unavailable: %s", path, exc_info=True)
            continue
        existing.append(path)
    if not existing:
        return []
    # Every rollout file participates in the same replay/mirror reconciliation
    # (live vs archived copies, parent vs fork), so they are one parse scope.
    return [source(existing[0], key="trae-cli", cache_dirs=tuple(existing))]


# ---------------------------------------------------------------------------
# Rollout JSONL parsing
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class _Entry:
    timestamp_ms: int
    model: str
    project: str
    input_tokens: int | float
    output_tokens: int | float
    cached_input_tokens: int | float
    reasoning_output_tokens: int | float


@dataclass(slots=True)
class _Record:
    entry: _Entry
    ordinal: str
    session_id: str | None


def _token_counts(entry: _Entry) -> list[int | float]:
    return [
        entry.input_tokens,
        entry.output_tokens,
        entry.cached_input_tokens,
        entry.reasoning_output_tokens,
    ]


def _rollout_entry(timestamp_value: Any, model: Any, project: str, usage: Any) -> _Entry | None:
    if not isinstance(timestamp_value, str) or not isinstance(usage, dict):
        return None
    timestamp_ms = _parse_date_ms(timestamp_value)
    if timestamp_ms is None:
        return None
    input_tokens = _to_count(usage.get("input_tokens"))
    output_tokens = _to_count(usage.get("output_tokens"))
    cached_input = min(input_tokens, _to_count(usage.get("cached_input_tokens")))
    reasoning = min(output_tokens, _to_count(usage.get("reasoning_output_tokens")))
    if input_tokens + output_tokens == 0:
        return None
    model_value = model if isinstance(model, str) and model.strip() else "trae-unknown"
    return _Entry(
        timestamp_ms=timestamp_ms,
        model=model_value,
        project=project,
        # The rollout counts cache reads inside input and reasoning inside output.
        input_tokens=_normalize_number(input_tokens - cached_input),
        output_tokens=_normalize_number(output_tokens - reasoning),
        cached_input_tokens=_normalize_number(cached_input),
        reasoning_output_tokens=_normalize_number(reasoning),
    )


def _iter_jsonl(path: Path, *, optional: bool) -> Iterator[tuple[int, dict]]:
    """Yield valid JSON objects with physical line numbers, ignoring malformed lines.

    Unlike ``common.iter_jsonl`` a real I/O error is not swallowed: the caller
    must distinguish an absent optional log (ENOENT) from a log that could not
    be read, which must skip the scan instead of reporting empty usage.
    """
    try:
        stream = path.open("r", encoding="utf-8", errors="replace")
    except FileNotFoundError:
        if optional:
            return
        raise
    with stream:
        for line_no, raw in enumerate(stream, 1):
            trimmed = raw.strip()
            if not trimmed:
                continue
            try:
                value = json.loads(trimmed)
            except (ValueError, TypeError):
                continue
            if isinstance(value, dict):
                yield line_no, value


def _mirrors_native(previous_native: dict | None, total: Any, entry: _Entry | None) -> bool:
    if not previous_native or entry is None or total == 0:
        return False
    if total is not None and total > 0 and total == previous_native["total"]:
        return True
    return _token_counts(entry) == previous_native["counts"]


def _original_replay_time(row: dict) -> int | None:
    recorded_at = row["entry"].timestamp_ms
    fork_time = row["fork_time"]
    if fork_time is not None and recorded_at < fork_time:
        return recorded_at
    sampled_at = row.get("sampled_at")
    if fork_time is not None and sampled_at is not None and sampled_at < fork_time:
        return sampled_at
    turn = row["origin_turn"]
    if turn is not None:
        start = turn.get("start")
        end = turn.get("end")
        if (start is not None and end is not None and end >= start
                and end <= recorded_at
                and _round_half_hour_ms(start) == _round_half_hour_ms(end + 999)):
            return start
    return None


def _read_rollout(path: Path, native_rows: dict, display_rows: dict) -> int:
    file_id = path.name
    line_count = 0
    session_id = None
    forked_from_id = None
    has_session_meta = False
    project = "unknown"
    model = None
    previous_native = None
    fork_time = None
    current_turn = None
    replay_projects: dict[str, str] = {}
    replay_thread_id = None

    for line_no, obj in _iter_jsonl(path, optional=False):
        line_count = line_no
        record_type = obj.get("type")
        timestamp_value = obj.get("timestamp")
        payload = obj.get("payload")
        if not isinstance(payload, dict):
            continue

        if record_type == "session_meta":
            if has_session_meta:
                # Forks replay the source header and usage with fresh
                # timestamps.  The source's thread is active until a thread's
                # settings take over.
                replay_id = _js_or(payload.get("id"), payload.get("session_id"))
                if _js_truthy(replay_id) and (
                        replay_id == forked_from_id or _js_truthy(replay_thread_id)):
                    replay_projects[replay_id] = _project_from_cwd(payload.get("cwd"))
                    replay_thread_id = replay_id
                    current_turn = None
                continue
            has_session_meta = True
            session_id = _js_or(payload.get("id"), payload.get("session_id"))
            forked_from_id = payload.get("forked_from_id")
            fork_time = _parse_date_ms(
                _js_or(payload.get("timestamp"), timestamp_value))
            project = _project_from_cwd(payload.get("cwd"))
        elif record_type == "turn_context":
            model = payload.get("model")
        elif (_js_truthy(replay_thread_id) and record_type == "event_msg"
              and payload.get("type") == "thread_settings_applied"):
            if payload.get("thread_id") == session_id:
                replay_thread_id = None
                previous_native = None
                current_turn = None
            elif (replay_thread_id != payload.get("thread_id")
                  and payload.get("thread_id") in replay_projects):
                replay_thread_id = payload.get("thread_id")
                current_turn = None
        elif record_type == "event_msg" and payload.get("type") == "task_started":
            current_turn = {
                "id": payload.get("turn_id", _UNSET),
                "start": _epoch_seconds_ms(payload.get("started_at")),
            }
        elif record_type == "event_msg" and payload.get("type") in (
                "task_complete", "turn_aborted"):
            turn_id = payload.get("turn_id", _UNSET)
            if (current_turn is not None and _js_truthy(current_turn.get("id"))
                    and current_turn.get("id") == turn_id):
                current_turn["end"] = _epoch_seconds_ms(payload.get("completed_at"))
                current_turn = None
        elif record_type == "token_usage_record":
            thread_id = _js_or(payload.get("thread_id"), replay_thread_id,
                               session_id, file_id)
            origin_project = _js_or(replay_projects.get(thread_id), project)
            model_identity = payload.get("model_identity")
            identity_model = (model_identity.get("model")
                              if isinstance(model_identity, dict) else None)
            entry = _rollout_entry(
                timestamp_value, _js_or(identity_model, model),
                origin_project, payload.get("usage"))
            if entry is None:
                continue
            total = _read_total(payload.get("thread_token_usage"))
            counts = _token_counts(entry)
            previous_native = {"total": total, "counts": counts}
            replayed = bool(_js_truthy(session_id) and thread_id != session_id)
            identity = [
                thread_id, payload.get("turn_id"), payload.get("response_id"),
                total, entry.model, *counts,
            ]
            key = _dumps([timestamp_value, *identity])
            # The cumulative count separates distinct calls that reuse a
            # response id, and lets a replay match its original even when it
            # was re-stamped with a fresh timestamp.
            replay_key = (
                _dumps(identity)
                if (total is not None and total > 0
                    and _js_truthy(payload.get("turn_id"))
                    and _js_truthy(payload.get("response_id")))
                else key
            )
            existing = native_rows.get(key)
            if existing is None or (existing["replayed"] and not replayed):
                turn_id = payload.get("turn_id", _UNSET)
                origin_turn = (
                    current_turn
                    if (current_turn is not None
                        and turn_id == current_turn.get("id"))
                    else None
                )
                native_rows[key] = {
                    "entry": entry,
                    "replayed": replayed,
                    "replay_key": replay_key,
                    "fork_time": fork_time,
                    "origin_turn": origin_turn,
                    "thread_id": thread_id,
                }
        elif record_type == "event_msg" and payload.get("type") == "token_count":
            if not isinstance(timestamp_value, str):
                continue
            time_ms = _parse_date_ms(timestamp_value)
            if time_ms is None:
                continue
            info = payload.get("info")
            if isinstance(info, dict):
                total = _read_total(info.get("total_token_usage"))
                last_usage = info.get("last_token_usage")
            else:
                total = None
                last_usage = None
            thread_id = _js_or(session_id, payload.get("thread_id"), file_id)
            origin_thread_id = _js_or(payload.get("thread_id"),
                                      replay_thread_id, thread_id)
            origin_project = _js_or(replay_projects.get(origin_thread_id), project)
            context = payload.get("context")
            context_model = context.get("model") if isinstance(context, dict) else None
            entry = _rollout_entry(
                timestamp_value, _js_or(context_model, model),
                origin_project, last_usage)
            if entry is None and total is None:
                continue
            mirrored = _mirrors_native(previous_native, total, entry)
            # Consume the match on the next display observation, including a reset.
            previous_native = None
            counts = _token_counts(entry) if entry is not None else []
            usage_fingerprint = _dumps(
                [total, entry.model if entry is not None else None, *counts])
            # Fork replay stamps multiple records within the same millisecond.
            # Keep the raw timestamp for identity and use milliseconds for order.
            fingerprint = _dumps([timestamp_value, usage_fingerprint])
            key = _dumps([thread_id, fingerprint])
            existing = display_rows.get(key)
            if existing is not None:
                existing["mirrored"] = existing["mirrored"] or mirrored
            else:
                context_usage = (context.get("contextUsage")
                                 if isinstance(context, dict) else None)
                sampled_at = None
                if (isinstance(context_usage, dict)
                        and context_usage.get("threadId") == origin_thread_id):
                    sampled_at = _epoch_seconds_ms(context_usage.get("sampledAt"))
                display_rows[key] = {
                    "thread_id": thread_id,
                    "origin_thread_id": origin_thread_id,
                    "forked_from_id": forked_from_id,
                    "fingerprint": fingerprint,
                    "usage_fingerprint": usage_fingerprint,
                    "time_ms": time_ms,
                    "total": total,
                    "entry": entry,
                    "mirrored": mirrored,
                    "fork_time": fork_time,
                    "origin_turn": current_turn,
                    "sampled_at": sampled_at,
                }
    return line_count


def _add_native_usage(records: list[_Record], native_rows: dict) -> int:
    retained: set[str] = set()
    withheld: set[str] = set()
    occurrences: dict[str, int] = {}
    for row in native_rows.values():
        if row["replayed"]:
            continue
        replay_key = row["replay_key"]
        occurrence = occurrences.get(replay_key, 0) + 1
        occurrences[replay_key] = occurrence
        records.append(_Record(
            entry=row["entry"],
            ordinal=f"native:{_digest(replay_key)}:{occurrence}",
            session_id=row.get("thread_id"),
        ))
        retained.add(replay_key)
    # Originals provide the real timestamp/project.  A surviving copy needs
    # evidence of its original bucket before it can replace a missing original.
    replays = [row for row in native_rows.values() if row["replayed"]]
    replays.sort(key=lambda row: row["entry"].timestamp_ms)
    for row in replays:
        replay_key = row["replay_key"]
        if replay_key in retained:
            continue
        original_time = _original_replay_time(row)
        if original_time is None:
            withheld.add(replay_key)
            continue
        records.append(_Record(
            entry=replace(row["entry"], timestamp_ms=original_time),
            ordinal=f"native:{_digest(replay_key)}:1",
            session_id=row.get("thread_id"),
        ))
        withheld.discard(replay_key)
        retained.add(replay_key)
    return len(withheld)


def _add_display_usage(records: list[_Record], display_rows: dict) -> int:
    last_total_by_thread: dict[str, Any] = {}
    originals: dict[str, int] = {}
    replays: list[dict] = []
    for row in sorted(display_rows.values(), key=lambda value: value["time_ms"]):
        thread_id = row["thread_id"]
        origin_thread_id = row["origin_thread_id"]
        forked_from_id = row["forked_from_id"]
        fingerprint = row["fingerprint"]
        usage_fingerprint = row["usage_fingerprint"]
        total = row["total"]
        entry = row["entry"]
        mirrored = row["mirrored"]
        previous = last_total_by_thread.get(thread_id)
        if total is not None:
            last_total_by_thread[thread_id] = total
        # Copied history sets the fork's baseline without contributing usage.
        if (forked_from_id
                and forked_from_id != thread_id
                and _dumps([forked_from_id, fingerprint]) in display_rows):
            continue
        # UI bookkeeping can re-emit the last call at the same cumulative total.
        # An explicit zero resets the comparison, even without a usage delta.
        if entry is None or total == 0 or (
                total is not None and total == previous):
            continue
        origin_key = _dumps([origin_thread_id, usage_fingerprint])
        if origin_thread_id == thread_id:
            originals[origin_key] = originals.get(origin_key, 0) + 1
            occurrence = originals[origin_key]
            if not mirrored:
                records.append(_Record(
                    entry=entry,
                    ordinal=f"display:{_digest(origin_key)}:{occurrence}",
                    session_id=origin_thread_id,
                ))
        else:
            replays.append({
                "origin_key": origin_key,
                "origin_thread_id": origin_thread_id,
                "thread_id": thread_id,
                "entry": entry,
                "mirrored": mirrored,
                "timestamp": _original_replay_time(row),
                "occurrence": 0,
            })
    # Pair occurrences per fork so a new call with the same usage after a
    # counter reset remains distinct, and several retained forks count once.
    copies: dict[str, int] = {}
    retained: dict[str, dict] = {}
    for replay in replays:
        origin_key = replay["origin_key"]
        thread_id = replay["thread_id"]
        key = _dumps([thread_id, origin_key])
        occurrence = copies.get(key, 0) + 1
        copies[key] = occurrence
        replay["occurrence"] = occurrence
        if occurrence <= originals.get(origin_key, 0):
            continue
        occurrence_key = _dumps([origin_key, occurrence])
        first_copy = retained.get(occurrence_key)
        # A mirror in any fork proves the native replay supplies this occurrence.
        if (first_copy is None or replay["mirrored"]
                or ((not first_copy["mirrored"])
                    and first_copy["timestamp"] is None
                    and replay["timestamp"] is not None)):
            retained[occurrence_key] = replay
    withheld = 0
    for replay in retained.values():
        if replay["mirrored"]:
            continue
        if replay["timestamp"] is not None:
            records.append(_Record(
                entry=replace(replay["entry"], timestamp_ms=replay["timestamp"]),
                ordinal=(f"display:{_digest(replay['origin_key'])}:"
                         f"{replay['occurrence']}"),
                session_id=replay["origin_thread_id"],
            ))
        else:
            withheld += 1
    return withheld


def _records_to_events(records: list[_Record]) -> list[UsageEvent]:
    events: list[UsageEvent] = []
    for record in records:
        entry = record.entry
        event = make_event(
            kind=KIND,
            source_key="rollout",
            ordinal=record.ordinal,
            model=entry.model,
            requested_at=_format_ms(entry.timestamp_ms),
            input_tokens=entry.input_tokens,
            output_tokens=entry.output_tokens,
            cached_input_tokens=entry.cached_input_tokens,
            reasoning_output_tokens=entry.reasoning_output_tokens,
            project=entry.project,
            session_id=record.session_id,
        )
        if event is not None:
            events.append(event)
    return events


# ---------------------------------------------------------------------------
# Legacy traces.jsonl parsing
# ---------------------------------------------------------------------------


def _tag_map(tags: Any) -> dict[str, Any]:
    result: dict[str, Any] = {}
    if isinstance(tags, list):
        for item in tags:
            if isinstance(item, dict) and _js_truthy(item.get("key")):
                result[str(item.get("key"))] = item.get("value")
    return result


def _span_usage(tags: dict[str, Any]) -> dict[str, int | float]:
    return {
        "input": _to_count(tags.get("usage.input_tokens")),
        "output": _to_count(tags.get("usage.output_tokens")),
        "cache": _to_count(tags.get("usage.cache_read_tokens")),
        "reasoning": _to_count(tags.get("usage.reasoning_tokens")),
    }


def _select_usage_spans(spans: list[dict]) -> list[dict]:
    primary = [span for span in spans if span["category"] == PRIMARY]
    failover = [span for span in spans if span["category"] == FAILOVER]
    if primary or failover:
        return primary + failover
    for category in FALLBACK:
        subset = [span for span in spans if span["category"] == category]
        if subset:
            return subset
    return spans


def _parse_legacy_traces(
    traces_path: Path,
    session_path: Path,
    session_id: str | None,
    source_key: str,
    *,
    optional: bool,
) -> tuple[list[UsageEvent], int]:
    spans: list[dict] = []
    line_count = 0
    for line_no, obj in _iter_jsonl(traces_path, optional=optional):
        line_count = line_no
        tags = _tag_map(obj.get("tags"))
        usage = _span_usage(tags)
        if sum(usage.values()) <= 0:
            continue
        start = _js_number(obj.get("startTime"))
        if start is None or start <= 0:
            continue
        category = tags.get("span.category")
        if not isinstance(category, str):
            category = ""
        spans.append({
            "line": line_no,
            "category": category,
            "model": _js_or(tags.get("model.name"), tags.get("semantic.name")),
            "start": start,
            "usage": usage,
        })
    if not spans:
        return [], line_count
    session = read_json(session_path / "session.json", {})
    if not isinstance(session, dict):
        session = {}
    metadata = session.get("metadata")
    if not isinstance(metadata, dict):
        metadata = {}
    project = _project_from_cwd(metadata.get("cwd"))
    fallback_model = metadata.get("model_name") or "trae-unknown"
    events: list[UsageEvent] = []
    for span in _select_usage_spans(spans):
        event = make_event(
            kind=KIND,
            source_key=source_key,
            ordinal=span["line"],
            model=span["model"] or fallback_model,
            requested_at=timestamp(span["start"] / 1000),
            input_tokens=span["usage"]["input"],
            output_tokens=span["usage"]["output"],
            cached_input_tokens=span["usage"]["cache"],
            reasoning_output_tokens=span["usage"]["reasoning"],
            project=project,
            session_id=session_id,
        )
        if event is not None:
            events.append(event)
    return events, line_count


# ---------------------------------------------------------------------------
# Discovery scanning and parse entry point
# ---------------------------------------------------------------------------


def _list_cache_children(path: Path) -> list[Path]:
    try:
        return sorted(path.iterdir(), key=lambda item: item.name)
    except FileNotFoundError:
        return []


def _rollout_files(directory: Path, children: list[Path], depth: int = 0) -> Iterator[Path]:
    for child in children:
        if child.is_file() and child.name.startswith("rollout-") and child.name.endswith(".jsonl"):
            yield child
        elif (child.is_dir() and depth < len(_DATE_DIRECTORY)
              and _DATE_DIRECTORY[depth].match(child.name)):
            # A missing/inaccessible day directory is a read error, not "no usage".
            nested = sorted(child.iterdir(), key=lambda item: item.name)
            yield from _rollout_files(child, nested, depth + 1)


def _scan_cache_root(
    root: Path,
    legacy_events: list[UsageEvent],
    native_rows: dict,
    display_rows: dict,
    *,
    include_root_traces: bool,
) -> int:
    record_count = 0
    children = _list_cache_children(root)
    for path in _rollout_files(root, children):
        record_count += _read_rollout(path, native_rows, display_rows)
    if include_root_traces:
        events, count = _parse_legacy_traces(
            root / "traces.jsonl", root, root.name,
            str(root / "traces.jsonl"), optional=True)
        legacy_events.extend(events)
        record_count += count
    for child in children:
        if not child.is_dir():
            continue
        events, count = _parse_legacy_traces(
            child / "traces.jsonl", child, child.name,
            str(child / "traces.jsonl"), optional=True)
        legacy_events.extend(events)
        record_count += count
    return record_count


def parse(item: UsageSource, stop_event=None, **_) -> ParseBatch:
    try:
        return _parse_scope(item)
    except OSError:
        log.warning("Trae CLI session logs could not be read; skipping scan",
                    exc_info=True)
        return batch([], 0, skipped=True, warnings=(READ_FAILED_WARNING,))


def _parse_scope(item: UsageSource) -> ParseBatch:
    context = item.context or {}
    legacy_events: list[UsageEvent] = []
    records: list[_Record] = []
    native_rows: dict = {}
    display_rows: dict = {}
    record_count = 0

    # Back-compatible direct legacy source produced by the previous discovery
    # shape.  A read failure here must be observable.
    if context.get("session_path") is not None:
        session_path = Path(context["session_path"])
        session_id = context.get("session_id") or session_path.name
        events, count = _parse_legacy_traces(
            item.path, session_path, session_id, item.state_key, optional=False)
        return batch(events, count)

    name = item.path.name
    if name == "traces.jsonl":
        events, count = _parse_legacy_traces(
            item.path, item.path.parent,
            context.get("session_id") or item.path.parent.name,
            item.state_key, optional=False)
        return batch(events, count)
    if name.startswith("rollout-") and name.endswith(".jsonl"):
        record_count = _read_rollout(item.path, native_rows, display_rows)
        withheld = _add_native_usage(records, native_rows) + _add_display_usage(
            records, display_rows)
        warnings = (WITHHELD_WARNING.format(count=withheld),) if withheld else ()
        return batch(_records_to_events(records), record_count, warnings=warnings)

    cache_dirs = context.get("cache_dirs")
    if cache_dirs:
        roots = [Path(value) for value in cache_dirs]
        for root in roots:
            try:
                stat = root.stat()
            except FileNotFoundError:
                continue
            if root.is_file():
                if root.name == "traces.jsonl":
                    events, count = _parse_legacy_traces(
                        root, root.parent, root.parent.name, str(root),
                        optional=False)
                    legacy_events.extend(events)
                    record_count += count
                elif (root.name.startswith("rollout-")
                      and root.name.endswith(".jsonl")):
                    record_count += _read_rollout(root, native_rows, display_rows)
                continue
            if not root.is_dir():
                continue
            record_count += _scan_cache_root(
                root, legacy_events, native_rows, display_rows,
                include_root_traces=True)
    elif item.path.is_dir():
        record_count += _scan_cache_root(
            item.path, legacy_events, native_rows, display_rows,
            include_root_traces=True)
    else:
        return batch([], 0, skipped=True, warnings=(READ_FAILED_WARNING,))

    withheld = _add_native_usage(records, native_rows) + _add_display_usage(
        records, display_rows)
    events = legacy_events + _records_to_events(records)
    warnings = (WITHHELD_WARNING.format(count=withheld),) if withheld else ()
    return batch(events, record_count, warnings=warnings)
