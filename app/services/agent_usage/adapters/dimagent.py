"""DimAgent legacy usage_ledger and Rust timeline store adapter.

The legacy TypeScript DimAgent store keeps ``usage_ledger`` rows in
``~/.dimcode/v2/dimcode.sqlite``.  The Rust Dim builds keep one store per
product home (``$DIMCODE_HOME``, ``~/.dimcode-alpha``, ``~/.dimcode`` and
``~/.dim``) under ``rust/dimcode.sqlite``, where ``timeline_events`` holds each
session's Timeline as JSON event bodies.  Imported legacy history carries the
``migration:legacy-import`` tag and no usage, so the two generations never
count the same call.

Forked legacy clones are recognised only by the UUID-shaped ``ledger_<uuid>``
id.  Other ``ledger_...`` ids are ordinary ledger rows and are kept, including
legitimate duplicate rows.  Rust forks copy events with unchanged ids; each
event is counted once, for the session created first.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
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
    timestamp_ms,
)
from ..ir import ParseBatch, UsageEvent, UsageSource

KIND = "dimagent"
LABEL = "DimAgent"
ALWAYS_SCAN = True
# One source spans the legacy store and every Rust home, so the batch is not
# a pure function of the source path's own stat signature.
PARSE_CACHE = False
DEFAULT_PATH = Path.home() / ".dimcode" / "v2" / "dimcode.sqlite"

FORKED_LEDGER_ID = re.compile(
    r"^ledger_[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\Z",
    re.IGNORECASE,
)
MIGRATION_TAG = "migration:legacy-import"
PRICED_TIERS = {"fast", "priority", "flex", "batch", "ultrafast"}
RUST_HOMES = (".dimcode-alpha", ".dimcode", ".dim")

_LEGACY_USAGE_SQL = """SELECT u.rowid AS usage_rowid, u.ledgerId,
    u.runId, u.providerId, u.modelId, u.usage, u.cost, u.createdAt, s.cwd
    FROM usage_ledger u LEFT JOIN sessions s ON s.sessionId=u.sessionId
    ORDER BY u.rowid"""


def _absolute(path: Path) -> Path:
    return Path(os.path.abspath(os.path.expanduser(str(path))))


def _configured_root(software: dict) -> str | None:
    return config_value(software, "data_root", "path")


def _legacy_db(software: dict) -> Path:
    configured = _configured_root(software)
    if configured:
        path = Path(configured).expanduser()
        if path.suffix.lower() in {".sqlite", ".db", ".sqlite3"} or path.is_file():
            return path
        return path / "dimcode.sqlite"

    override = (os.environ.get("VIBE_USAGE_DIMAGENT_DB") or "").strip()
    if override:
        path = Path(override).expanduser()
        if path.is_dir():
            return path / "dimcode.sqlite"
        if path.is_file() or path.suffix.lower() in {".sqlite", ".db", ".sqlite3"}:
            return path
        return path / "dimcode.sqlite"

    explicit_home = (os.environ.get("DIMCODE_HOME") or "").strip()
    if explicit_home:
        return Path(explicit_home).expanduser() / "dimcode.sqlite"

    xdg_config_home = (os.environ.get("XDG_CONFIG_HOME") or "").strip()
    if xdg_config_home:
        return Path(xdg_config_home).expanduser() / ".dimcode" / "v2" / "dimcode.sqlite"
    return Path.home() / ".dimcode" / "v2" / "dimcode.sqlite"


def _rust_db_paths(software: dict) -> list[Path]:
    override = os.environ.get("VIBE_USAGE_DIMAGENT_RUST_DBS")
    if override is not None:
        out: list[Path] = []
        seen: set[str] = set()
        for part in override.split(os.pathsep):
            part = part.strip()
            if not part:
                continue
            path = _absolute(Path(part))
            key = str(path)
            if key in seen:
                continue
            seen.add(key)
            out.append(path)
        return out

    # A fixture that points only the legacy store somewhere must not read the
    # developer's real Dim homes.
    if (os.environ.get("VIBE_USAGE_DIMAGENT_DB") or "").strip():
        return []

    configured = _configured_root(software)
    if configured:
        root = Path(configured).expanduser()
        if root.is_dir():
            return [root / "rust" / "dimcode.sqlite"]
        return []

    homes: list[Path] = []
    explicit_home = (os.environ.get("DIMCODE_HOME") or "").strip()
    if explicit_home:
        homes.append(_absolute(Path(explicit_home)))
    home = Path.home()
    for name in RUST_HOMES:
        homes.append(home / name)

    out = []
    seen = set()
    for base in homes:
        candidate = base / "rust" / "dimcode.sqlite"
        key = str(_absolute(candidate))
        if key in seen:
            continue
        seen.add(key)
        out.append(candidate)
    return out


def _canonical(path: Path) -> str:
    try:
        return os.path.realpath(path)
    except OSError:
        return str(path)


def discover(software: dict, stop_event=None) -> list[UsageSource]:
    legacy = _legacy_db(software)
    legacy_exists = legacy.is_file()

    rust_paths = []
    seen = set()
    for path in _rust_db_paths(software):
        try:
            if not path.is_file():
                continue
        except OSError:
            continue
        canonical = _canonical(path)
        if canonical in seen:
            continue
        seen.add(canonical)
        rust_paths.append(str(path))

    if not legacy_exists and not rust_paths:
        return []
    representative = legacy if legacy_exists else Path(rust_paths[0])
    return [source(
        representative,
        key=KIND,
        legacy_path=str(legacy) if legacy_exists else None,
        rust_paths=rust_paths,
    )]


def _service_tier_sql(document: str, path: str) -> str:
    options = f"{path}.config.providerOptions"
    openai = f"json_extract({document}, '{options}.openai.serviceTier')"
    compatible = (
        f"json_extract({document}, '{options}.\"openai-compatible\".serviceTier')"
    )
    return (
        f"CASE json_extract({document}, '{path}.metadata.providerProtocol') "
        f"WHEN 'openai-compatible' THEN {compatible} "
        f"WHEN 'openai-chat' THEN {openai} "
        f"WHEN 'openai-responses' THEN {openai} "
        f"ELSE coalesce({openai}, {compatible}) END"
    )


def _priced_model(model, service_tier) -> str | None:
    if not isinstance(model, str) or not model:
        return None
    name = "dimagent-auto" if model.strip().lower() == "auto" else model
    tier = service_tier.strip().lower() if isinstance(service_tier, str) else None
    if tier in PRICED_TIERS and name != "unknown":
        return f"{name}-{tier}"
    return name


def _has_tag(tags, tag: str) -> bool:
    if not isinstance(tags, str) or not tags:
        return False
    try:
        parsed = json.loads(tags)
    except (TypeError, ValueError):
        return False
    return isinstance(parsed, list) and tag in parsed


def _read_rust_store(path: Path) -> dict:
    tables = {
        str(row[0]) for row in sqlite_rows_snapshot(
            path,
            "SELECT name FROM sqlite_master WHERE type = 'table'",
            raise_on_error=True,
        )
    }
    # A store the daemon has only just created, before its schema exists.
    if not tables:
        return {"sessions": [], "events": []}
    if "timeline_events" not in tables or "agent_sessions" not in tables:
        raise ValueError("不认识的表结构")

    columns = {
        str(row["name"]) for row in sqlite_rows_snapshot(
            path, "PRAGMA table_info(agent_sessions)", raise_on_error=True,
        )
    }
    leader = "s.leader_session_id" if "leader_session_id" in columns else "NULL"
    catalog = "session_catalog" in tables

    sessions = sqlite_rows_snapshot(path, f"""SELECT
        s.session_id AS sessionId,
        s.created_at_ms AS createdAt,
        {leader} AS leaderId,
        {"c.cwd" if catalog else "NULL"} AS catalogCwd,
        json_extract(s.config, '$.cwd') AS configCwd,
        json_extract(s.config, '$.model.modelId') AS configModel,
        {_service_tier_sql("s.config", "$.model")} AS serviceTier
        FROM agent_sessions s
        {"LEFT JOIN session_catalog c ON c.session_id = s.session_id" if catalog else ""}
    """, raise_on_error=True)

    # Dim removes agent_sessions first and cleans up a deleted session's rows
    # in batches.  The join also covers deletion after the metadata query.
    events = sqlite_rows_snapshot(path, f"""WITH selected AS (
        SELECT e.session_id AS sessionId, e.branch_id AS branchId, e.sequence, e.kind,
          json_extract(e.body, '$.record.event.id') AS id,
          json_extract(e.body, '$.record.event.create_at') AS createdAt,
          json_extract(e.body, '$.record.event.tags') AS tags,
          json_extract(e.body, '$.record.event.data.request_id') AS requestId,
          CASE e.kind
            WHEN 'model/call' THEN json_extract(e.body, '$.record.event.data.request.modelId')
            WHEN 'context/configured' THEN json_extract(e.body, '$.record.event.data.settings.modelId')
          END AS modelId,
          CASE e.kind
            WHEN 'model/call' THEN {_service_tier_sql("e.body", "$.record.event.data.request")}
            WHEN 'context/configured' THEN {_service_tier_sql("e.body", "$.record.event.data.settings")}
          END AS serviceTier,
          CASE e.kind
            WHEN 'model/usage' THEN json_extract(e.body, '$.record.event.data.usage')
            WHEN 'context/compaction' THEN json_extract(e.body, '$.record.event.data.diagnostics.modelUsage')
          END AS usage,
          CASE e.kind
            WHEN 'input/message' THEN json_type(e.body, '$.record.event.data.user')
            WHEN 'input/applied' THEN json_extract(e.body, '$.record.event.data.input_id')
          END AS input
        FROM timeline_events e JOIN agent_sessions s ON s.session_id = e.session_id
        WHERE e.kind IN ('model/usage', 'model/call', 'context/compaction',
          'context/configured', 'input/message', 'input/applied', 'session/forked')
          OR (e.kind = 'step/model-output-end'
            AND json_extract(e.body, '$.record.event.data.status') = 'completed')
        LIMIT -1
      )
      SELECT sessionId, branchId, sequence, kind, id, createdAt, tags, requestId, modelId, serviceTier, input,
        json_extract(usage, '$.promptTokens') AS promptTokens,
        json_extract(usage, '$.completionTokens') AS completionTokens,
        json_extract(usage, '$.cacheReadTokens') AS cacheReadTokens,
        json_extract(usage, '$.cacheWriteTokens') AS cacheWriteTokens,
        json_extract(usage, '$.reasoningTokens') AS reasoningTokens
      FROM selected ORDER BY sessionId, branchId, sequence""", raise_on_error=True)

    session_rows = [dict(row) for row in sessions]
    session_ids = {row["sessionId"] for row in session_rows}
    return {
        "sessions": session_rows,
        "events": [dict(row) for row in events if row["sessionId"] in session_ids],
    }


def _rust_usage_events(stores: list[dict], source_key: str,
                       stop_event=None) -> tuple[list[UsageEvent], bool]:
    sessions: dict[str, dict] = {}
    for store in stores:
        for row in store["sessions"]:
            session_id = row["sessionId"]
            if not session_id or session_id in sessions:
                continue
            sessions[session_id] = {
                "createdAt": safe_int(row["createdAt"]),
                "project": project_name(row["catalogCwd"] or row["configCwd"]),
                "model": _priced_model(row["configModel"], row["serviceTier"]),
            }

    models: dict[str, str] = {}
    candidates = []
    for store in stores:
        # Manual compaction attributes to the branch's most recent
        # context/configured, and a branch's sequence is local to one store.
        configured: dict[str, str | None] = {}
        for row in store["events"]:
            kind = row["kind"]
            session_id = row["sessionId"]
            branch = f"{session_id}\0{row['branchId']}"
            request_id = row["requestId"]
            request = f"{branch}\0{request_id}" if request_id else None
            if kind == "model/call":
                model = _priced_model(row["modelId"], row["serviceTier"])
                if request and model and request not in models:
                    models[request] = model
            elif kind == "context/configured":
                configured[branch] = _priced_model(row["modelId"], row["serviceTier"])
            elif kind in ("model/usage", "context/compaction"):
                candidates.append({
                    "row": row,
                    "request": request,
                    "configuredModel": configured.get(branch),
                })

    # A fork holds copies of its source's events under the same ids: keep each
    # event for the Session created first (ties by id, so the choice is stable).
    candidates.sort(key=lambda candidate: (
        (sessions.get(candidate["row"]["sessionId"]) or {}).get("createdAt", 0),
        candidate["row"]["sessionId"] or "",
    ))

    events: list[UsageEvent] = []
    seen_usage: set[str] = set()
    stopped = False
    for candidate in candidates:
        if stop_event is not None and stop_event.is_set():
            stopped = True
            break
        row = candidate["row"]
        event_id = row["id"]
        if not event_id or _has_tag(row["tags"], MIGRATION_TAG):
            continue
        created_ms = timestamp_ms(row["createdAt"])
        if created_ms is None or created_ms <= 0:
            continue
        if event_id in seen_usage:
            continue

        prompt = safe_int(row["promptTokens"])
        completion = safe_int(row["completionTokens"])
        cached = safe_int(row["cacheReadTokens"])
        cache_write = safe_int(row["cacheWriteTokens"])
        reasoning = min(completion, safe_int(row["reasoningTokens"]))
        output = completion - reasoning
        input_tokens = max(0, prompt - cached - cache_write)
        if (input_tokens + output + cached + reasoning + cache_write) <= 0:
            continue
        # Keep prompt_tokens >= cache_read_tokens even if the source counters
        # are inconsistent; export enforces cache_read_tokens <= input.
        prompt_total = input_tokens + cached + cache_write
        seen_usage.add(event_id)

        session = sessions.get(row["sessionId"]) or {}
        model = (
            (models.get(candidate["request"])
             if candidate["request"] is not None else None)
            or candidate["configuredModel"]
            or session.get("model")
            or "unknown"
        )
        event = make_event(
            kind=KIND,
            source_key=source_key,
            ordinal=f"rust:{event_id}",
            model=model,
            requested_at=timestamp(row["createdAt"]),
            # Dim's promptTokens already includes cache reads and writes and
            # completionTokens already includes reasoningTokens.
            input_tokens=prompt_total,
            output_tokens=output,
            cached_input_tokens=cached,
            reasoning_output_tokens=reasoning,
            input_includes_cache=True,
            project=session.get("project") or "unknown",
        )
        if event:
            events.append(event)
    return events, stopped


def _legacy_signature(row) -> tuple:
    return (
        row["runId"] or "",
        row["providerId"] or "",
        row["modelId"] or "",
        row["usage"] or "",
        "" if row["cost"] is None else row["cost"],
        row["createdAt"] or "",
    )


def _legacy_usage_events(rows, source_key: str,
                         stop_event=None) -> tuple[list[UsageEvent], bool]:
    original = {
        _legacy_signature(row) for row in rows
        if not FORKED_LEDGER_ID.match(str(row["ledgerId"] or ""))
    }
    orphan_seen: set[tuple] = set()
    events: list[UsageEvent] = []
    stopped = False
    for row in rows:
        if stop_event is not None and stop_event.is_set():
            stopped = True
            break
        ledger = str(row["ledgerId"] or "")
        signature = _legacy_signature(row)
        if FORKED_LEDGER_ID.match(ledger):
            if signature in original or signature in orphan_seen:
                continue
            orphan_seen.add(signature)

        raw_usage = row["usage"]
        try:
            usage = json.loads(raw_usage) if isinstance(raw_usage, str) else raw_usage
        except (TypeError, ValueError):
            continue
        if not isinstance(usage, dict):
            continue
        created = timestamp(row["createdAt"])
        if created is None:
            continue
        prompt = safe_int(usage.get("promptTokens"))
        cache = safe_int(usage.get("cacheReadTokens"))
        event = make_event(
            kind=KIND,
            source_key=source_key,
            ordinal=row["usage_rowid"],
            model=row["modelId"] or "unknown",
            requested_at=created,
            input_tokens=max(0, prompt - cache),
            output_tokens=usage.get("completionTokens", 0),
            cached_input_tokens=cache,
            project=project_name(row["cwd"]),
        )
        if event:
            events.append(event)
    return events, stopped


def parse(item: UsageSource, stop_event=None, **_) -> ParseBatch:
    context = item.context or {}
    warnings = list(context.get("discovery_warnings") or ())
    if stop_event is not None and stop_event.is_set():
        return batch([], 0, skipped=True, warnings=warnings)
    if "legacy_path" in context or "rust_paths" in context:
        legacy_raw = context.get("legacy_path")
        rust_raw = list(context.get("rust_paths") or ())
    else:
        # A direct source constructs no context; preserve the single-store path.
        legacy_raw = str(item.path)
        rust_raw = []

    skipped = False
    record_count = 0
    events: list[UsageEvent] = []

    if legacy_raw:
        legacy_path = Path(legacy_raw)
        rows = []
        if legacy_path.is_file():
            try:
                rows = sqlite_rows_snapshot(
                    legacy_path, _LEGACY_USAGE_SQL, raise_on_error=True,
                )
            except (OSError, sqlite3.Error) as exc:
                skipped = True
                warnings.append(f"DimAgent: 无法读取 {legacy_raw}: {exc}")
        if rows:
            record_count += len(rows)
            # Preserve the historical source key and ordinal so existing
            # legacy receipts keep matching after the combined-source change.
            legacy_events, stopped = _legacy_usage_events(
                rows, str(legacy_raw), stop_event)
            events.extend(legacy_events)
            if stopped:
                skipped = True

    stores = []
    seen = set()
    for raw in rust_raw:
        if stop_event is not None and stop_event.is_set():
            skipped = True
            break
        path = Path(raw)
        try:
            exists = path.exists()
        except OSError:
            exists = False
        if not exists:
            continue
        canonical = _canonical(path)
        if canonical in seen:
            continue
        seen.add(canonical)
        try:
            store = _read_rust_store(Path(canonical))
        except (OSError, sqlite3.Error, ValueError) as exc:
            skipped = True
            reason = str(exc)
            if re.search(r"no such column:", reason, re.IGNORECASE):
                reason = "不认识的表结构（缺少必要列）"
            warnings.append(f"DimAgent: 无法读取 {raw}: {reason}")
            continue
        record_count += len(store["events"])
        stores.append(store)

    if stores and not (stop_event is not None and stop_event.is_set()):
        rust_events, stopped = _rust_usage_events(
            stores, f"{item.state_key}:rust", stop_event)
        events.extend(rust_events)
        if stopped:
            skipped = True
    elif stores and stop_event is not None and stop_event.is_set():
        skipped = True

    if warnings:
        warnings = list(dict.fromkeys(warnings))
    return batch(events, record_count, skipped=skipped, warnings=warnings)
