"""Amp thread JSON adapter."""

import logging
import os
import sys
from pathlib import Path

from ..common import (
    batch, config_value, make_event, read_json, safe_int, source, timestamp,
    walk_files,
)
from ..ir import ParseBatch, UsageSource
from .record_identity import assign_ordinals

KIND = "amp"
LABEL = "Amp"
DEFAULT_PATH = Path.home() / ".local" / "share" / "amp" / "threads"
log = logging.getLogger(__name__)


def _default_root() -> Path:
    """The XDG-style default, or the Windows native store when it exists.

    Amp on Windows keeps its threads under ``%LOCALAPPDATA%\\amp\\threads`` and
    never writes the XDG-style default there, so without this probe the source
    silently collected nothing.  The native store is used only when it already
    exists; the default root stays the fallback, and POSIX hosts never probe it.
    """
    local_app_data = os.environ.get("LOCALAPPDATA", "").strip()
    if sys.platform == "win32" and local_app_data:
        native = Path(local_app_data).expanduser() / "amp" / "threads"
        try:
            if native.is_dir():
                return native
        except OSError:
            log.debug("Amp native store is unavailable", exc_info=True)
    return DEFAULT_PATH


def discover(software: dict, stop_event=None) -> list[UsageSource]:
    configured = config_value(software, "data_root", "path")
    if configured:
        root = Path(configured).expanduser()
    elif os.environ.get("AMP_DATA_DIR"):
        root = Path(os.environ["AMP_DATA_DIR"]).expanduser()
    elif os.environ.get("XDG_DATA_HOME"):
        root = Path(os.environ["XDG_DATA_HOME"]).expanduser() / "amp" / "threads"
    else:
        root = _default_root()
    return [source(path) for path in walk_files(root, (".json",)) if path.name.startswith("T-")]


def _timestamp(value) -> str | None:
    """Malformed timestamps must skip the record, never abort the import."""
    try:
        return timestamp(value)
    except (OverflowError, TypeError, ValueError):
        return None


def _message_index(value) -> int | None:
    """Match JS ``Number.isInteger``: bools are not indices, ``1.0`` is."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    return None


def parse(item: UsageSource, stop_event=None, **_) -> ParseBatch:
    thread = read_json(item.path)
    if not isinstance(thread, dict):
        return batch([], 0)
    messages = thread.get("messages") if isinstance(thread.get("messages"), list) else []
    ledger = thread.get("usageLedger", {}).get("events") if isinstance(thread.get("usageLedger"), dict) else []
    ledger = ledger if isinstance(ledger, list) else []
    # Both shapes are arrays that the app may rewrite in place, so the record's
    # position is not its identity: the ledger/message content is.
    payloads = []
    if ledger:
        for record in ledger:
            if not isinstance(record, dict):
                continue
            to_id = _message_index(record.get("toMessageId"))
            target = (messages[to_id]
                      if to_id is not None and 0 <= to_id < len(messages)
                      else {})
            usage = target.get("usage") if isinstance(target, dict) else {}
            usage = usage if isinstance(usage, dict) else {}
            tokens = record.get("tokens")
            tokens = tokens if isinstance(tokens, dict) else {}
            payloads.append(dict(
                kind=KIND, source_key=item.state_key,
                model=record.get("model", "unknown"), requested_at=_timestamp(record.get("timestamp")),
                input_tokens=safe_int(tokens.get("input"))
                + safe_int(usage.get("cacheCreationInputTokens")),
                output_tokens=safe_int(tokens.get("output")),
                cached_input_tokens=safe_int(usage.get("cacheReadInputTokens")),
                project="unknown", session_id=str(thread.get("id") or item.path.stem),
            ))
    else:
        for message in messages:
            if not isinstance(message, dict):
                continue
            usage = message.get("usage")
            if not isinstance(usage, dict):
                continue
            payloads.append(dict(
                kind=KIND, source_key=item.state_key,
                model=usage.get("model", "unknown"),
                requested_at=_timestamp(message.get("timestamp") or thread.get("created")),
                input_tokens=safe_int(usage.get("inputTokens"))
                + safe_int(usage.get("cacheCreationInputTokens")),
                output_tokens=safe_int(usage.get("outputTokens")),
                cached_input_tokens=safe_int(usage.get("cacheReadInputTokens")),
                project="unknown", session_id=str(thread.get("id") or item.path.stem),
            ))
    events = []
    for payload, ordinal in zip(payloads, assign_ordinals(payloads)):
        if ordinal is None:
            continue
        event = make_event(**payload, ordinal=ordinal)
        if event:
            events.append(event)
    return batch(events, len(ledger) if ledger else len(messages))
