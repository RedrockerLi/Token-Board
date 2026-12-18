"""Huawei Cloud CodeArts Agent (CodeArts Doer) usage adapter."""

from __future__ import annotations

import os
from pathlib import Path

from ..common import (
    batch,
    config_value,
    make_event,
    project_name,
    safe_int,
    source,
    sqlite_rows_snapshot,
    timestamp,
)
from ..ir import ParseBatch, UsageSource

KIND = "codearts-agent"
LABEL = "CodeArts Agent"
DESCRIPTION = "CodeArts Agent 本地用量"
ALWAYS_SCAN = True
# One source carries every discovered database (``context["stores"]``) so
# copies of the same call can be merged by ``(sessionId, messageId)``.  Parse
# is therefore not a pure function of the representative file alone; caching
# on that file's stat would hide changes in the other databases.
PARSE_CACHE = False
DEFAULT_PATH = Path.home() / ".codeartsdoer" / "codearts-data" / "opencode.db"

USAGE_SQL = """
  WITH RECURSIVE session_tree(
    sessionId, logicalSessionId, logicalDirectory, isChild, trail
  ) AS (
    SELECT s.id, s.id, s.directory, 0, ',' || s.id || ','
    FROM session AS s
    WHERE s.parent_id IS NULL
      OR NOT EXISTS (SELECT 1 FROM session AS p WHERE p.id = s.parent_id)
    UNION ALL
    SELECT s.id, t.logicalSessionId, t.logicalDirectory, 1,
      t.trail || s.id || ','
    FROM session AS s
    JOIN session_tree AS t ON s.parent_id = t.sessionId
    WHERE instr(t.trail, ',' || s.id || ',') = 0
  ), session_map AS (
    SELECT
      s.id AS sessionId,
      coalesce(t.logicalSessionId, s.id) AS logicalSessionId,
      coalesce(t.logicalDirectory, s.directory) AS logicalDirectory,
      s.directory AS physicalDirectory,
      coalesce(t.isChild, 0) AS isChild
    FROM session AS s
    LEFT JOIN session_tree AS t ON t.sessionId = s.id
  )
  SELECT
    m.id AS messageId,
    m.session_id AS physicalSessionId,
    coalesce(sm.logicalSessionId, m.session_id) AS logicalSessionId,
    coalesce(sm.isChild, 0) AS isChild,
    sm.logicalDirectory AS logicalDirectory,
    sm.physicalDirectory AS physicalDirectory,
    m.time_created AS columnCreated,
    json_extract(m.data, '$.role') AS role,
    json_extract(m.data, '$.time.created') AS dataCreated,
    coalesce(
      json_extract(m.data, '$.modelID'),
      json_extract(m.data, '$.modelId'),
      json_extract(m.data, '$.model.modelID'),
      json_extract(m.data, '$.model.modelId')
    ) AS model,
    json_extract(m.data, '$.path.root') AS rootPath,
    json_extract(m.data, '$.path.cwd') AS cwdPath,
    json_extract(m.data, '$.tokens.input') AS inputTokens,
    json_extract(m.data, '$.tokens.output') AS outputTokens,
    json_extract(m.data, '$.tokens.cache.read') AS cacheReadTokens,
    json_extract(m.data, '$.tokens.cache.write') AS cacheWriteTokens,
    json_extract(m.data, '$.tokens.reasoning') AS reasoningTokens
  FROM message AS m
  LEFT JOIN session_map AS sm ON sm.sessionId = m.session_id
  ORDER BY m.time_created, m.id
"""


def _canonical(path: Path) -> Path:
    try:
        return path.resolve()
    except OSError:
        return path


def _is_file(path: Path) -> bool:
    """Existence probe that treats an inaccessible path as absent."""
    try:
        return path.is_file()
    except OSError:
        return False


def _find_dbs(software: dict | None = None) -> list[Path]:
    roots = []
    if software:
        override = config_value(software, "data_root", "path")
        if override:
            roots.append(Path(override).expanduser())
    env_dirs = os.environ.get("VIBE_USAGE_CODEARTS_AGENT_DIRS", "").strip()
    if env_dirs:
        for part in env_dirs.split(os.pathsep):
            if part.strip():
                roots.append(Path(part.strip()).expanduser())
    if not roots:
        roots.append(DEFAULT_PATH.parent)

    dbs = []
    seen = set()
    for root in roots:
        if _is_file(root) and root.name == "opencode.db":
            candidates = [root]
        else:
            candidates = [root / "opencode.db", root / "codearts-data" / "opencode.db"]
        for cand in candidates:
            if _is_file(cand):
                canonical = _canonical(cand)
                if canonical not in seen:
                    seen.add(canonical)
                    dbs.append(canonical)
                break
    return dbs


def discover(software: dict, stop_event=None) -> list[UsageSource]:
    dbs = _find_dbs(software)
    if not dbs:
        return []
    # One UsageSource carries every discovered database so identical calls
    # kept in copies or relocated profiles are merged once by ``parse``.  The
    # importer's cursor key stays the representative (first) database.
    return [source(dbs[0], stores=tuple(str(path) for path in dbs))]


def _resolve_ts(data_created, col_created) -> str | None:
    raw = data_created if data_created is not None else col_created
    if raw is None:
        return None
    return timestamp(raw)


def _token_footprint(row) -> int:
    return (
        safe_int(row["inputTokens"])
        + safe_int(row["outputTokens"])
        + safe_int(row["cacheReadTokens"])
        + safe_int(row["cacheWriteTokens"])
        + safe_int(row["reasoningTokens"])
    )


def parse(item: UsageSource, stop_event=None, **_) -> ParseBatch:
    stores = tuple(
        Path(value) for value in (item.context.get("stores") or ())
    )
    if not stores:
        stores = (item.path,)

    # A single missing source is the normal "this agent is not installed"
    # answer, matching the old per-file parse contract.
    if len(stores) == 1 and not _is_file(stores[0]):
        return batch([], 0)

    records: dict[tuple, dict] = {}
    warnings: list[str] = []
    record_count = 0
    # An interrupted scan is incomplete: mark it skipped so the caller neither
    # advances the cursor nor caches the partial batch.
    stopped = False

    for path in stores:
        if stop_event is not None and stop_event.is_set():
            stopped = True
            break
        if not _is_file(path):
            warnings.append(f"codearts-agent: cannot read {path}: file not found")
            continue
        try:
            rows = sqlite_rows_snapshot(path, USAGE_SQL, raise_on_error=True)
        except Exception as err:
            warnings.append(f"codearts-agent: cannot read {path}: {err}")
            continue
        record_count += len(rows)
        for index, row in enumerate(rows):
            if stop_event is not None and stop_event.is_set():
                stopped = True
                break

            ts = _resolve_ts(row["dataCreated"], row["columnCreated"])
            if not ts:
                continue

            session_id = str(row["physicalSessionId"] or "")
            message_id = str(row["messageId"] or "")
            if session_id and message_id:
                key = ("message", session_id, message_id)
                source_key = f"session:{session_id}"
                ordinal = message_id
            else:
                # Rows without ids have no portable call identity; keep them
                # tied to their physical database and row position.
                key = ("row", str(path), index)
                source_key = f"store:{path}"
                ordinal = f"idx:{index}"

            footprint = _token_footprint(row)
            model = str(row["model"] or "").strip()
            # Footprint decides the winner.  Equal-footprint copies can differ
            # in metadata, so break ties on path-independent values instead of
            # database discovery order.
            rank = (footprint, 1 if model else 0, model, ts)
            prev = records.get(key)
            if not prev or rank > prev["rank"]:
                records[key] = {
                    "row": row,
                    "timestamp": ts,
                    "footprint": footprint,
                    "rank": rank,
                    "source_key": source_key,
                    "ordinal": ordinal,
                }
        if stopped:
            break

    # A partial multi-database read would look like a complete one to the
    # incremental sync layer; suppress the whole batch as the reference does.
    if warnings:
        return batch([], record_count, skipped=True, warnings=tuple(warnings))

    events = []
    for rec in records.values():
        row = rec["row"]
        if row["role"] != "assistant":
            continue

        input_tokens = safe_int(row["inputTokens"]) + safe_int(row["cacheWriteTokens"])
        output_tokens = safe_int(row["outputTokens"])
        cache_read = safe_int(row["cacheReadTokens"])
        reasoning = safe_int(row["reasoningTokens"])
        if input_tokens + output_tokens + cache_read + reasoning == 0:
            continue

        raw_dir = row["rootPath"] or row["cwdPath"] or row["logicalDirectory"] or row["physicalDirectory"]
        project = project_name(raw_dir, "unknown") if raw_dir else "unknown"
        logical_session = str(row["logicalSessionId"] or row["physicalSessionId"] or "unknown")

        model = str(row["model"] or "unknown").strip() or "unknown"

        event = make_event(
            kind=KIND,
            source_key=rec["source_key"],
            ordinal=rec["ordinal"],
            model=model,
            requested_at=rec["timestamp"],
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cached_input_tokens=cache_read,
            reasoning_output_tokens=reasoning,
            project=project,
            session_id=logical_session,
        )
        if event:
            events.append(event)

    return batch(events, record_count, skipped=stopped)
