"""Alma Electron usage ledger adapter."""

import os
import sys
from pathlib import Path

from ..common import batch, config_value, configured_root, make_event, project_name, safe_int, source, sqlite_rows, timestamp
from ..ir import ParseBatch, UsageSource

KIND = "alma"
LABEL = "Alma"
ALWAYS_SCAN = True
# ``parse`` reads nothing but this source file (and its SQLite
# sidecars), so an unchanged fingerprint reproduces the batch exactly:
# the importer may replay it instead of re-reading the store.
PARSE_CACHE = True
DEFAULT_PATH = Path.home() / ".config" / "alma" / "chat_threads.db"


def discover(software: dict, stop_event=None) -> list[UsageSource]:
    override = config_value(software, "data_root", "path") or os.environ.get("VIBE_USAGE_ALMA_DB")
    if override:
        root = Path(override).expanduser()
    elif sys.platform == "darwin":
        root = Path.home() / "Library" / "Application Support" / "alma" / "chat_threads.db"
    elif sys.platform == "win32":
        root = Path(os.environ.get("APPDATA", Path.home() / "AppData" / "Roaming")) / "alma" / "chat_threads.db"
    else:
        root = configured_root(software, DEFAULT_PATH)
    path = root if root.suffix.lower() == ".db" or root.is_file() else root / "chat_threads.db"
    return [source(path)] if path.is_file() else []


def parse(item: UsageSource, stop_event=None, **_) -> ParseBatch:
    rows = sqlite_rows(item.path, """SELECT rowid AS usage_rowid,
        usage_records.model AS model, usage_records.timestamp AS timestamp,
        usage_records.input_tokens AS input_tokens,
        usage_records.output_tokens AS output_tokens,
        usage_records.cached_input_tokens AS cached_input_tokens,
        usage_records.reasoning_tokens AS reasoning_tokens,
        usage_records.cache_write_input_tokens AS cache_write_input_tokens,
        workspaces.name AS workspace_name
        FROM usage_records
        LEFT JOIN chat_threads ON chat_threads.id = usage_records.thread_id
        LEFT JOIN workspaces ON workspaces.id = chat_threads.workspace_id
        ORDER BY usage_records.rowid""")
    events = []
    # An interrupted scan is incomplete: mark it skipped so the caller neither
    # advances the cursor nor caches the partial batch.
    stopped = False
    for row in rows:
        if stop_event is not None and stop_event.is_set():
            stopped = True
            break
        model = str(row["model"] or "unknown").strip() or "unknown"
        if ":" in model:
            model = model.rsplit(":", 1)[-1].strip() or "unknown"
        # Alma stores AI SDK total input/output counts in input_tokens and
        # output_tokens: input_tokens includes cached_input_tokens (and Anthropic
        # cache_write_input_tokens), and output_tokens includes reasoning_tokens.
        # Subtract the overlapping counts per row so the downstream total does
        # not double-count them, while keeping cache writes non-double-counted
        # and never letting a row go negative.
        raw_input = safe_int(row["input_tokens"])
        raw_output = safe_int(row["output_tokens"])
        cached_input = safe_int(row["cached_input_tokens"])
        cache_write_input = safe_int(row["cache_write_input_tokens"])
        reasoning_output = safe_int(row["reasoning_tokens"])
        input_tokens = max(cache_write_input, max(0, raw_input - cached_input))
        output_tokens = max(0, raw_output - reasoning_output)
        event = make_event(
            kind=KIND, source_key=item.state_key, ordinal=row["usage_rowid"],
            model=model, requested_at=timestamp(row["timestamp"]),
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cached_input_tokens=cached_input,
            reasoning_output_tokens=reasoning_output,
            project=project_name(row["workspace_name"]),
        )
        if event:
            events.append(event)
    return batch(events, len(rows), skipped=stopped)
