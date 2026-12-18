"""ZCode SQLite message adapter."""

import json
import os
from pathlib import Path

from ..common import batch, configured_root, make_event, project_name, source, sqlite_rows, timestamp
from ..ir import ParseBatch, UsageSource

KIND = "zcode"
LABEL = "ZCode"
ALWAYS_SCAN = True
# ``parse`` reads nothing but this source file (and its SQLite
# sidecars), so an unchanged fingerprint reproduces the batch exactly:
# the importer may replay it instead of re-reading the store.
PARSE_CACHE = True
DEFAULT_PATH = Path.home() / ".zcode" / "cli" / "db" / "db.sqlite"


def discover(software: dict, stop_event=None) -> list[UsageSource]:
    root = Path(configured_root(
        software, Path(os.environ.get("VIBE_USAGE_ZCODE_DB", DEFAULT_PATH)),
    ))
    path = root if root.suffix in {".db", ".sqlite", ".sqlite3"} or root.is_file() else root / "db.sqlite"
    return [source(path)] if path.is_file() else []


def parse(item: UsageSource, stop_event=None, **_) -> ParseBatch:
    rows = sqlite_rows(item.path, """SELECT m.rowid AS message_rowid,
        m.session_id AS session_id, m.time_created AS created,
        json_extract(m.data,'$.role') AS role,
        COALESCE(json_extract(m.data,'$.modelID'),
                 json_extract(m.data,'$.modelId')) AS model_id,
        json_extract(m.data,'$.tokens') AS tokens,
        json_extract(m.data,'$.path.root') AS path_root,
        json_extract(m.data,'$.path.cwd') AS path_cwd,
        s.directory AS session_dir
        FROM message m LEFT JOIN session s ON s.id=m.session_id ORDER BY m.rowid""")
    events = []
    for row in rows:
        if row["role"] != "assistant":
            continue
        try:
            tokens = json.loads(row["tokens"]) if isinstance(row["tokens"], str) else row["tokens"]
        except (TypeError, ValueError):
            continue
        if not isinstance(tokens, dict):
            continue
        # Cache-only 行没有输入/输出 token,与上游一致跳过。
        if not tokens.get("input") and not tokens.get("output"):
            continue
        cache = tokens.get("cache") if isinstance(tokens.get("cache"), dict) else {}
        cached_input = cache.get("read", 0)
        reasoning = tokens.get("reasoning", 0)
        # ZCode 的 input 是 Anthropic 式、含 cache.read 的口径,规范化时扣除
        # cache.read 交由 cached_input_tokens 单独携带;cache.write 不并入 input。
        event = make_event(
            kind=KIND, source_key=item.state_key, ordinal=row["message_rowid"], model=row["model_id"] or "unknown",
            requested_at=timestamp(row["created"]),
            input_tokens=max(0, float(tokens.get("input", 0) or 0) - float(cached_input or 0)),
            output_tokens=max(0, float(tokens.get("output", 0) or 0) - float(reasoning or 0)),
            cached_input_tokens=cached_input, reasoning_output_tokens=reasoning,
            project=project_name(row["path_root"] or row["path_cwd"] or row["session_dir"]), session_id=str(row["session_id"] or "unknown"),
        )
        if event:
            events.append(event)
    return batch(events, len(rows))
