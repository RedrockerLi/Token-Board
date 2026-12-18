"""Qwen Code (Gemini CLI fork) adapter."""

import math
import os
from pathlib import Path

from ..common import batch, configured_root, iter_jsonl, make_event, project_name, source, timestamp, walk_files
from ..ir import ParseBatch, UsageSource

KIND = "qwen-code"
LABEL = "Qwen Code"
DEFAULT_PATH = Path.home() / ".qwen" / "tmp"


def discover(software: dict, stop_event=None) -> list[UsageSource]:
    root = configured_root(software, Path(os.environ.get("QWEN_TMP_DIR", DEFAULT_PATH)))
    paths = (path for path in walk_files(root, (".jsonl",)) if path.parent.name == "chats")
    # Sorted so repeated imports scan duplicate message uuids in a stable order.
    return [source(path) for path in sorted(paths)]


def _token_value(value) -> float | None:
    """Parse one token field; None marks the whole usage row malformed."""
    if value is None:
        return 0.0
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def parse(item: UsageSource, stop_event=None, **_) -> ParseBatch:
    events = []
    seen = set()
    count = 0
    for line_no, obj in iter_jsonl(item.path):
        count = line_no
        if obj.get("type") != "assistant":
            continue
        uid = obj.get("uuid")
        if uid is not None:
            try:
                hash(uid)
            except TypeError:
                uid = None
        if uid and uid in seen:
            continue
        # Validate the timestamp and the usage object before consuming the
        # uuid: Qwen Code copies and rewrites session lines, so an unusable
        # copy may precede the valid one with the same uuid.  Marking it seen
        # before validation would suppress the valid copy in this file.
        # Cross-file duplicates keep the same message event id and are
        # deduplicated by the importer receipt.
        raw_timestamp = obj.get("timestamp")
        if not raw_timestamp:
            continue
        try:
            requested_at = timestamp(raw_timestamp)
        except (OverflowError, TypeError, ValueError):
            continue
        if requested_at is None:
            continue
        usage = obj.get("usageMetadata")
        if not isinstance(usage, dict):
            continue
        prompt_count = _token_value(usage.get("promptTokenCount"))
        candidates_count = _token_value(usage.get("candidatesTokenCount"))
        cached = _token_value(usage.get("cachedContentTokenCount"))
        reasoning = _token_value(usage.get("thoughtsTokenCount"))
        if any(value is None for value in
               (prompt_count, candidates_count, cached, reasoning)):
            continue
        if prompt_count <= 0 and candidates_count <= 0:
            continue
        event = make_event(
            kind=KIND, source_key=f"message:{uid}" if uid else item.state_key, ordinal=uid or line_no,
            model=obj.get("model", "unknown"), requested_at=requested_at,
            input_tokens=max(0.0, prompt_count - cached),
            output_tokens=max(0.0, candidates_count - reasoning),
            cached_input_tokens=cached, reasoning_output_tokens=reasoning,
            project=project_name(obj.get("cwd") or item.path.parent.parent.name), session_id=item.path.stem,
        )
        if event:
            if uid:
                seen.add(uid)
            events.append(event)
    return batch(events, count)
