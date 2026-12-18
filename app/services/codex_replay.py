"""Replay detection for Codex forked and sub-agent rollouts.

Codex may serialize part of a parent transcript into a new rollout.  The
normal usage parser should still count the child, but inherited token_count
records must not be counted a second time.  This module keeps that concern
out of the usage-event adapter and stores only compact fingerprints in memory.
"""

from __future__ import annotations

import gzip
import hashlib
import json
import math
import re
import threading
from datetime import datetime
from pathlib import Path

from app.services.codex_segments import (
    CodexMergeCancelled,
    merge_codex_records,
    normalize_usage_record,
)


def _timestamp_ms(value) -> float | None:
    """Return an ISO or epoch timestamp as milliseconds."""
    if value is None or value == "":
        return None
    if isinstance(value, (int, float)):
        return float(value * 1000 if value < 1_000_000_000_000 else value)
    if isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            return None
        try:
            numeric = float(stripped)
        except ValueError:
            numeric = None
        if numeric is not None:
            return float(numeric * 1000 if numeric < 1_000_000_000_000 else numeric)
        try:
            return datetime.fromisoformat(
                stripped.replace("Z", "+00:00")).timestamp() * 1000
        except ValueError:
            return None
    return None


def _epoch_ms(value) -> float | None:
    """Return an epoch-seconds or epoch-milliseconds value as milliseconds."""
    if isinstance(value, str) and value.strip() != "":
        try:
            value = float(value.strip())
        except ValueError:
            return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if not math.isfinite(value):
        return None
    return float(value * 1000 if value < 1_000_000_000_000 else value)


def _first_timestamp_ms(*values) -> float | None:
    for value in values:
        parsed = _timestamp_ms(value)
        if parsed is not None:
            return parsed
    return None


def _extract_parent_thread_id(meta: dict):
    value = meta.get("parent_thread_id")
    if value:
        return value
    source = meta.get("source")
    if isinstance(source, dict):
        subagent = source.get("subagent")
        if isinstance(subagent, dict):
            thread_spawn = subagent.get("thread_spawn")
            if isinstance(thread_spawn, dict):
                value = thread_spawn.get("parent_thread_id")
                if value:
                    return value
    return None


def _is_subagent_meta(meta: dict) -> bool:
    if meta.get("thread_source") == "subagent":
        return True
    source = meta.get("source")
    if source == "subagent":
        return True
    if isinstance(source, dict) and "subagent" in source:
        return True
    return meta.get("parent_thread_id") is not None


def _session_id_from_path(path: Path) -> str:
    name = path.name
    for suffix in (".jsonl.gz", ".jsonl.zst", ".jsonl"):
        if name.endswith(suffix):
            name = name[:-len(suffix)]
            break
    match = re.search(
        r"([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
        r"[0-9a-fA-F]{4}-[0-9a-fA-F]{12})$", name)
    return match.group(1) if match else (name or path.stem)


def _open_maybe_gz(path: Path):
    return (gzip.open(path, "rt", encoding="utf-8")
            if path.name.endswith(".gz") else
            open(path, "r", encoding="utf-8"))


def _json_fingerprint(value: object) -> str:
    encoded = json.dumps(value, ensure_ascii=False, sort_keys=True,
                         separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _session_index(path: Path | tuple[Path, ...],
                   stop_event: threading.Event | None = None) -> dict:
    paths = tuple(path) if isinstance(path, (tuple, list)) else (path,)
    source_path = Path(paths[0])
    session_id = None
    forked_from_id = None
    parent_thread_id = None
    session_started_at = None
    is_subagent = False
    session_meta_count = 0
    token_fingerprints = []
    token_times = []
    task_boundaries = []
    first_task_boundary = None
    own_task_boundary = None
    raw_token_count = 0
    parsed_record_count = 0
    line_no = 0
    logical_timestamp = None
    pending_token_times = []
    try:
        if len(paths) > 1:
            records = ((record, context) for record, context in
                       merge_codex_records(tuple(paths), stop_event))
        else:
            records = None
        if records is None:
            with _open_maybe_gz(source_path) as source:
                records = []
                for raw in source:
                    line_no += 1
                    try:
                        obj = json.loads(raw)
                    except (ValueError, UnicodeDecodeError):
                        continue
                    records.append((obj, {}))
        for obj, _context in records:
            if stop_event is not None and stop_event.is_set():
                return {"cancelled": True}
            line_no += 1 if len(paths) > 1 else 0
            if not isinstance(obj, dict):
                continue
            # durable `token_usage_record` 与 UI `token_count` 是同一形状的两次
            # 写入:计数与指纹都要先归一,才能与用量解析那一趟(parse)对齐,
            # 重放跳过数才不会错位。
            obj = normalize_usage_record(obj)
            parsed_record_count += 1
            record_timestamp = _timestamp_ms(obj.get("timestamp"))
            if record_timestamp is not None:
                logical_timestamp = max(
                    logical_timestamp if logical_timestamp is not None else record_timestamp,
                    record_timestamp,
                )
                for index in pending_token_times:
                    token_times[index] = logical_timestamp
                pending_token_times = []
            if obj.get("type") == "session_meta" and isinstance(obj.get("payload"), dict):
                session_meta_count += 1
                if session_meta_count == 1:
                    meta = obj["payload"]
                    session_id = meta.get("id") or meta.get("session_id")
                    forked_from_id = meta.get("forked_from_id") or None
                    parent_thread_id = _extract_parent_thread_id(meta)
                    is_subagent = _is_subagent_meta(meta)
                    session_started_at = _first_timestamp_ms(
                        meta.get("timestamp"), obj.get("timestamp"))
            payload = obj.get("payload")
            if not isinstance(payload, dict):
                continue
            if obj.get("type") == "event_msg" and payload.get("type") == "token_count":
                raw_token_count += 1
                token_fingerprints.append(_json_fingerprint(payload))
                if record_timestamp is None:
                    token_times.append(float("inf"))
                    pending_token_times.append(len(token_times) - 1)
                else:
                    token_times.append(logical_timestamp)
            elif obj.get("type") == "event_msg" and payload.get("type") in {
                    "task_started", "turn_started"}:
                started_at = _epoch_ms(payload.get("started_at"))
                boundary = {
                    "raw_token_count": raw_token_count,
                    "started_at": started_at,
                    "line_no": line_no,
                }
                task_boundaries.append(boundary)
                if first_task_boundary is None:
                    first_task_boundary = boundary
                if (session_started_at is not None
                        and started_at is not None
                        and abs(started_at - session_started_at) <= 5_000):
                    # Keep the last match so a copied parent task that happened
                    # to start in the same second cannot win over the child's
                    # later own boundary.
                    own_task_boundary = boundary
    except CodexMergeCancelled:
        return {"cancelled": True}
    return {
        "path": source_path,
        "size": sum(
            (candidate.stat().st_size for candidate in paths
             if candidate.is_file()),
            0,
        ),
        "session_id": session_id or _session_id_from_path(source_path),
        "forked_from_id": forked_from_id,
        "parent_thread_id": parent_thread_id,
        "is_subagent": is_subagent,
        "session_meta_count": session_meta_count,
        "session_started_at": session_started_at,
        "token_fingerprints": token_fingerprints,
        "token_times": token_times,
        "task_boundaries": task_boundaries,
        "first_task_boundary": first_task_boundary,
        "own_task_boundary": own_task_boundary,
        "parsed_record_count": parsed_record_count,
        "raw_token_count": raw_token_count,
    }


def _longest_prefix_suffix(child: list[str], parent: list[str]) -> int:
    limit = min(len(child), len(parent))
    for size in range(limit, 0, -1):
        if child[:size] == parent[-size:]:
            return size
    return 0


def _longest_prefix_inside(child: list[str], parent: list[str]) -> int:
    for size in range(min(len(child), len(parent)), 0, -1):
        prefix = child[:size]
        if any(parent[index:index + size] == prefix
               for index in range(len(parent) - size + 1)):
            return size
    return 0


def replay_skip_counts(files,
                       stop_event: threading.Event | None = None) -> dict[str, int]:
    """Return the raw token_count prefix to skip for each replaying file."""
    indexes = []
    for path in files:
        item = _session_index(path, stop_event)
        if item.get("cancelled"):
            return {}
        indexes.append(item)

    # During live/archive moves the same logical session can exist twice.
    # Prefer the most complete copy as the parent snapshot.
    by_session = {}
    for item in indexes:
        current = by_session.get(item["session_id"])
        count = item.get("parsed_record_count", 0)
        if current is None or count > current[0]:
            by_session[item["session_id"]] = (count, item)

    result = {}
    for item in indexes:
        parent_id = item["forked_from_id"] or (
            item["parent_thread_id"] if item["is_subagent"] else None)
        parent = by_session.get(parent_id, (0, None))[1] if parent_id else None
        # A child without a session start time has no known parent snapshot:
        # match against nothing instead of the parent's entire history.
        parent_tokens = []
        if parent is not None and item["session_started_at"] is not None:
            parent_tokens = [
                fingerprint for fingerprint, timestamp in zip(
                    parent["token_fingerprints"], parent["token_times"])
                if timestamp <= item["session_started_at"]
            ]
        child_tokens = item["token_fingerprints"]
        replay_count = _longest_prefix_suffix(child_tokens, parent_tokens)
        partial_count = (
            _longest_prefix_inside(child_tokens, parent_tokens)
            if item["is_subagent"] else 0)
        if item["is_subagent"]:
            matched_task = None
            if replay_count > 0 and item["session_started_at"] is not None:
                started_at = item["session_started_at"]
                start_second = math.floor(started_at / 1000) * 1000
                matching = [
                    boundary for boundary in item["task_boundaries"]
                    if boundary["raw_token_count"] == replay_count
                    and boundary.get("started_at") is not None
                    and boundary["started_at"] >= start_second
                ]
                if matching:
                    matched_task = matching[-1]
            direct = matched_task or item["own_task_boundary"]
            if direct is None and item["session_meta_count"] == 1 \
                    and not item["forked_from_id"]:
                direct = item["first_task_boundary"]
            if direct is not None:
                skipped = max(replay_count, partial_count,
                              direct["raw_token_count"])
            else:
                skipped = max(replay_count, partial_count)
        elif item["forked_from_id"]:
            skipped = replay_count
        else:
            skipped = 0
        if skipped:
            result[str(item["path"])] = skipped
    return result
