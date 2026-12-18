"""Kimi Code current and legacy wire-format adapter.

The current-format reader is shared with the Kiki adapter: both tools write
the same per-agent ``wire.jsonl`` protocol.  Record identities are content
fingerprints (plus an occurrence counter for identical real calls in one
wire), so copied homes cannot count the same record twice while repeated
calls inside a session stay distinct.
"""

import errno
import hashlib
import json
import logging
import os
import re
import stat
import sys
from collections import deque
from pathlib import Path
from typing import Iterator

from ..common import (
    batch,
    config_value,
    configured_extra_roots,
    make_event,
    project_name,
    read_json,
    safe_int,
    source,
    timestamp,
    walk_files,
)
from ..ir import ParseBatch, UsageSource

KIND = "kimi-code"
LABEL = "Kimi Code"
DEFAULT_PATH = Path.home() / ".kimi-code"
# A logical session may be assembled from several wire files (main/sub-agent
# wires, copied homes), so its source changed-state cannot be inferred from
# one file's stat signature alone.
ALWAYS_SCAN = True
log = logging.getLogger(__name__)

_UNPAIRABLE_MODELS = frozenset({"agent-loop", "unknown"})


def _kimi_work_home() -> Path:
    if os.name == "nt":
        user_data = Path(os.environ.get(
            "APPDATA", Path.home() / "AppData" / "Roaming"))
    elif sys.platform == "darwin":
        user_data = Path.home() / "Library" / "Application Support"
    else:
        user_data = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config"))
    return user_data / "kimi-desktop" / "daimon-share" / "daimon" / "runtime" / "kimi-code" / "home"


def _roots(software: dict) -> tuple[list[Path], Path]:
    configured = (config_value(software, "data_root", "path")
                  or os.environ.get("VIBE_USAGE_KIMI_CODE_DIR"))
    if configured:
        current = [Path(configured).expanduser()]
    else:
        current = [Path(os.environ.get(
            "KIMI_CODE_HOME", Path.home() / ".kimi-code")).expanduser(),
                   _kimi_work_home()]
    current.extend(configured_extra_roots(software, KIND))
    unique = []
    seen = set()
    for root in current:
        try:
            key = root.resolve()
        except OSError:
            key = root
        if key not in seen:
            seen.add(key)
            unique.append(root)
    legacy = Path(os.environ.get(
        "KIMI_USAGE_LEGACY_ROOT", os.environ.get(
            "VIBE_USAGE_KIMI_DIR", Path.home() / ".kimi"))).expanduser()
    return unique, legacy


def _read_failure(path: Path, exc: OSError, kind: str = KIND) -> str:
    """One warning line for a path that exists but cannot be read."""
    code = errno.errorcode.get(exc.errno) if exc.errno is not None else None
    return f"{kind}: 无法读取 {path}: {code or exc}"


def _is_directory(entry: Path, failures: list[tuple[Path, str]],
                  kind: str = KIND) -> bool:
    """Classify one directory entry without letting a stat failure escape."""
    try:
        return entry.is_dir()
    except OSError as exc:
        failures.append((entry, _read_failure(entry, exc, kind)))
        return False


def _wire_files(sessions: Path, failures: list[tuple[Path, str]],
                kind: str = KIND) -> list[Path]:
    """Every ``wire.jsonl`` under one current-format store, at any depth.

    A missing directory is a normal empty result: Kimi homes are optional and a
    session may legitimately have no agent wire yet.  Any other read failure
    means sessions the adapter would otherwise collect are unreadable, so it is
    recorded and the caller reports it instead of an empty success.
    """
    out = []
    pending = [sessions]
    while pending:
        directory = pending.pop()
        try:
            entries = sorted(directory.iterdir(), key=lambda entry: entry.name)
        except (FileNotFoundError, NotADirectoryError):
            continue
        except OSError as exc:
            failures.append((directory, _read_failure(directory, exc, kind)))
            continue
        for entry in entries:
            if _is_directory(entry, failures, kind):
                pending.append(entry)
                continue
            if entry.name != "wire.jsonl":
                continue
            try:
                if entry.is_file():
                    out.append(entry)
            except OSError as exc:
                failures.append((entry, _read_failure(entry, exc, kind)))
    return sorted(out, key=str)


def _resolved(path: Path) -> Path:
    try:
        return Path(path).resolve()
    except OSError:
        return Path(path)


def _session_dir_for(path: Path) -> Path:
    parents = path.parents
    return parents[2] if len(parents) > 2 else path.parent


def _read_session_index(root: Path) -> tuple[dict[str, str], OSError | None]:
    """Read one home's ``session_index.jsonl``; missing is normal, failure is not."""
    path = root / "session_index.jsonl"
    try:
        info = path.stat()
    except (FileNotFoundError, NotADirectoryError):
        return {}, None
    except OSError as exc:
        return {}, exc
    if not stat.S_ISREG(info.st_mode):
        return {}, OSError(errno.EISDIR, "not a file", str(path))
    out: dict[str, str] = {}
    try:
        with path.open("r", encoding="utf-8", errors="replace") as handle:
            for raw in handle:
                if not raw.strip():
                    continue
                try:
                    row = json.loads(raw)
                except (ValueError, TypeError):
                    continue
                if not isinstance(row, dict):
                    continue
                session_dir = row.get("sessionDir")
                work_dir = row.get("workDir")
                if not isinstance(session_dir, str) or not session_dir:
                    continue
                if not isinstance(work_dir, str) or not work_dir:
                    continue
                value = project_name(work_dir)
                out[session_dir] = value
                try:
                    out[str(Path(session_dir).expanduser().resolve())] = value
                except OSError:
                    log.debug("Kimi Code project path is unavailable", exc_info=True)
    except FileNotFoundError:
        return {}, None
    except OSError as exc:
        return {}, exc
    return out, None


def _load_index(root: Path) -> dict[str, str]:
    return _read_session_index(root)[0]


def _project_from_bucket(name: str) -> str:
    value = str(name or "unknown")
    match = re.match(r"^wd_(.+)_[0-9a-fA-F]+$", value)
    return project_name(match.group(1) if match else value)


def _collect_current_sources(
    root_sessions: list[tuple[Path, Path]],
    *,
    kind: str,
    failures: list[tuple[Path, str]],
    stop_event=None,
) -> list[UsageSource]:
    """Enumerate current-format wire files with first-copy session attribution.

    Copied homes keep the session/agent directory ids.  The first root that
    contains a logical session (default home before extra roots) owns its
    project attribution, while every root still contributes records the others
    lack.  File-level de-duplication also folds symlink aliases of one store.
    """
    groups: dict[tuple[str, str], dict] = {}
    seen_files: set[Path] = set()
    logical_sessions: dict[str, tuple[Path, str]] = {}
    for root, sessions_dir in root_sessions:
        if stop_event is not None and stop_event.is_set():
            break
        index_map, index_error = _read_session_index(root)
        if index_error is not None:
            index_path = root / "session_index.jsonl"
            failures.append(
                (index_path, _read_failure(index_path, index_error, kind)))
            continue
        for path in _wire_files(sessions_dir, failures, kind):
            if stop_event is not None and stop_event.is_set():
                break
            identity = _resolved(path)
            if identity in seen_files:
                continue
            seen_files.add(identity)
            session_dir = _session_dir_for(path)
            session_id = session_dir.name
            agent_id = path.parent.name
            project = (
                index_map.get(str(session_dir))
                or index_map.get(str(_resolved(session_dir)))
                or _project_from_bucket(session_dir.parent.name)
            )
            owner = logical_sessions.get(session_id)
            if owner is None:
                owner = (session_dir, project)
                logical_sessions[session_id] = owner
            logical_session_dir, logical_project = owner
            key = (session_id, agent_id)
            group = groups.get(key)
            if group is None:
                group = {
                    "path": path,
                    "root": root,
                    "session_dir": logical_session_dir,
                    "project": logical_project,
                    "agent_id": agent_id,
                    "files": [],
                }
                groups[key] = group
            group["files"].append(path)
    out: list[UsageSource] = []
    for group in groups.values():
        out.append(source(
            group["path"],
            layout="current",
            session_dir=group["session_dir"],
            root=group["root"],
            project=group["project"],
            agent_id=group["agent_id"],
            wire_files=tuple(str(path) for path in group["files"]),
        ))
    return out


def discover(software: dict, stop_event=None) -> list[UsageSource]:
    current_roots, legacy = _roots(software)
    legacy_sessions = legacy if legacy.name == "sessions" else legacy / "sessions"
    failures: list[tuple[Path, str]] = []
    root_sessions = []
    for current in current_roots:
        current_sessions = current if current.name == "sessions" else current / "sessions"
        root_sessions.append((current, current_sessions))
    out = _collect_current_sources(
        root_sessions, kind=KIND, failures=failures, stop_event=stop_event)
    out.extend(source(path, layout="legacy", work_dir_hash=path.parents[1].name, root=legacy)
               for path in walk_files(legacy_sessions, ("wire.jsonl",)))
    if failures:
        # Unreadable paths get their own warning source so their cursors never
        # advance; the readable sources above still import, like the reference
        # parser, which keeps the buckets it could read and only marks the
        # result skipped.
        out.append(source(
            failures[0][0],
            key="kimi-code-discovery",
            discovery_warnings=tuple(dict.fromkeys(
                message for _, message in failures)),
        ))
    return list(dict.fromkeys(out))


def _legacy_project_map(root: Path) -> dict[str, str]:
    data = read_json(root / "kimi.json", {})
    out = {}
    if not isinstance(data, dict):
        return out
    for entry in data.get("work_dirs", []) if isinstance(data.get("work_dirs"), list) else []:
        if isinstance(entry, dict) and entry.get("path"):
            out[hashlib.md5(str(entry["path"]).encode()).hexdigest()] = project_name(entry["path"])
    for key in ("workspaces", "projects"):
        values = data.get(key)
        if not isinstance(values, dict):
            continue
        for digest, info in values.items():
            if isinstance(info, str):
                path = info
            elif isinstance(info, dict):
                path = info.get("path") or info.get("dir")
            else:
                path = None
            if path:
                out[str(digest)] = project_name(path)
    return out


def _legacy_model(root: Path) -> str:
    try:
        text = (root / "config.toml").read_text(encoding="utf-8")
    except OSError:
        return "unknown"
    match = re.search(r"^\s*default_model\s*=\s*[\"']([^\"']+)", text, re.M)
    if match:
        return match.group(1)
    match = re.search(r"^\s*\[models\.(?:\"([^\"]+)\"|([A-Za-z0-9_-]+))\]", text, re.M)
    return (match.group(1) or match.group(2)) if match else "unknown"


def _wire_records(path: Path) -> Iterator[tuple[int, dict]]:
    """Yield parsed wire records with their one-based physical line number.

    Same contract as ``common.iter_jsonl``, except that read failures reach the
    caller: the shared helper swallows ``OSError``, which would turn an
    existing-but-unreadable wire file into an empty success and let the
    importer advance that file's cursor past records it never read.
    """
    with path.open("r", encoding="utf-8", errors="replace") as source:
        for line_no, raw in enumerate(source, 1):
            if not raw.strip():
                continue
            try:
                value = json.loads(raw)
            except (ValueError, TypeError):
                continue
            if isinstance(value, dict):
                yield line_no, value


def _usage_values(usage: dict) -> tuple[int, int, int, int]:
    """Token buckets in the wire order (inputOther, output, cacheRead, cacheCreation)."""
    return (
        safe_int(usage.get("inputOther")),
        safe_int(usage.get("output")),
        safe_int(usage.get("inputCacheRead")),
        safe_int(usage.get("inputCacheCreation")),
    )


def _pair_model(raw: dict) -> str | None:
    """Model candidate carried by a preceding ``usage.record`` for step pairing."""
    value = raw.get("model")
    if isinstance(value, str):
        if value.strip() and value not in _UNPAIRABLE_MODELS:
            return value
    return None


def _fingerprint_ordinal(occurrences: dict[str, int], fields: list) -> str:
    """Content identity plus per-wire occurrence count for identical calls."""
    try:
        payload = json.dumps(fields, ensure_ascii=False, separators=(",", ":"),
                             default=str)
    except (TypeError, ValueError):
        payload = repr(fields)
    occurrence = occurrences.get(payload, 0)
    occurrences[payload] = occurrence + 1
    digest = hashlib.sha256(
        payload.encode("utf-8", "surrogatepass")).hexdigest()[:32]
    return f"{digest}:{occurrence}"


def _wire_event(
    *,
    kind: str,
    source_key: str,
    ordinal: str,
    model_raw,
    normalize_model,
    requested_at: str,
    values: tuple[int, int, int, int],
    project: str,
    session_id: str,
):
    input_other, output, cache_read, cache_creation = values
    return make_event(
        kind=kind,
        source_key=source_key,
        ordinal=ordinal,
        model=normalize_model(model_raw),
        requested_at=requested_at,
        # Cache creation is billed as non-cached input, matching the common
        # bucket model; cache reads stay in their own field.
        input_tokens=input_other + cache_creation,
        output_tokens=output,
        cached_input_tokens=cache_read,
        project=project,
        session_id=session_id,
    )


def _parse_current_wire(
    item: UsageSource,
    *,
    kind: str,
    normalize_model,
    stop_event=None,
    warning_kind: str | None = None,
) -> ParseBatch:
    discovery_warnings = tuple(item.context.get("discovery_warnings") or ())
    if discovery_warnings:
        return batch([], 0, skipped=True, warnings=discovery_warnings)
    warning_kind = warning_kind or kind
    root_value = item.context.get("root")
    if root_value:
        root = Path(root_value)
    else:
        try:
            root = item.path.parents[5]
        except IndexError:
            return batch([], 0)
    session_dir_value = item.context.get("session_dir")
    if session_dir_value:
        session_dir = Path(session_dir_value)
    else:
        session_dir = _session_dir_for(item.path)
    session_id = session_dir.name
    agent_id = str(item.context.get("agent_id") or item.path.parent.name)
    project = item.context.get("project")
    if project is None:
        index_map, index_error = _read_session_index(root)
        if index_error is not None:
            index_path = root / "session_index.jsonl"
            return batch(
                [], 0, skipped=True,
                warnings=(_read_failure(index_path, index_error, warning_kind),),
            )
        project = (
            index_map.get(str(session_dir))
            or index_map.get(str(_resolved(session_dir)))
            or _project_from_bucket(session_dir.parent.name)
        )

    # Main and sub-agent wires share one logical session directory but each
    # carries independent usage deltas, so the agent id is part of the source
    # identity.  The path of a copied home never enters it.
    source_key = f"current:{session_id}:{agent_id}"
    event_session_id = str(session_dir)
    wire_files = item.context.get("wire_files")
    paths = ([Path(value) for value in wire_files] if wire_files
             else [item.path])
    events = []
    count = 0
    warnings: list[str] = []
    # Fingerprint + occurrence identities are stable across copied homes: a
    # record already emitted from an earlier copy of the same session/agent is
    # skipped here, while a repeated identical call inside one wire gets a
    # different occurrence number and stays distinct.
    seen_ordinals: set[str] = set()

    def append_event(ordinal: str, event) -> None:
        if event is None or ordinal in seen_ordinals:
            return
        seen_ordinals.add(ordinal)
        events.append(event)

    for file_path in paths:
        occurrences: dict[str, int] = {}
        pending_models: dict[tuple[int, int, int, int], deque] = {}
        pending_records: list[dict] = []
        new_protocol = False
        file_base_count = count
        try:
            for line_no, raw in _wire_records(file_path):
                count = file_base_count + line_no
                if stop_event is not None and stop_event.is_set():
                    return batch(events, count, skipped=True)
                record_agent = raw.get("agentId")
                if isinstance(record_agent, str) and record_agent != agent_id:
                    continue
                record_type = raw.get("type")
                if record_type in ("agent.switched", "agent.turn.started"):
                    pending_models.clear()
                    continue
                if record_type == "usage.record":
                    usage = raw.get("usage") if isinstance(raw.get("usage"), dict) else {}
                    values = _usage_values(usage)
                    candidate = {"raw": raw, "values": values, "consumed": False}
                    pending_records.append(candidate)
                    pending_models.setdefault(values, deque()).append(
                        (_pair_model(raw), candidate))
                    continue
                if record_type != "context.append_loop_event":
                    continue
                loop_event = raw.get("event") if isinstance(raw.get("event"), dict) else {}
                event_type = loop_event.get("type")
                if event_type == "step.begin":
                    pending_models.clear()
                    continue
                if event_type != "step.end":
                    continue
                step_models = pending_models
                pending_models = {}
                step_usage = loop_event.get("usage")
                if not isinstance(step_usage, dict):
                    continue
                # Newer protocol 1.5 wires carry step usage on step.end;
                # usage.record only supplies the model for its matching step.
                new_protocol = True
                values = _usage_values(step_usage)
                matched_model = None
                matched_candidate = None
                queue = step_models.get(values)
                if queue:
                    matched_model, matched_candidate = queue.popleft()
                requested_at = timestamp(raw.get("time"))
                if requested_at is None or sum(values) <= 0:
                    continue
                ordinal = _fingerprint_ordinal(occurrences, [
                    session_id, agent_id, event_type, raw.get("time"),
                    matched_model if matched_model is not None else "unknown",
                    loop_event.get("usageScope"),
                    loop_event.get("turnId", raw.get("turnId")),
                    values[0], values[2], values[3], values[1],
                ])
                event = _wire_event(
                    kind=kind,
                    source_key=source_key,
                    ordinal=ordinal,
                    model_raw=matched_model,
                    normalize_model=normalize_model,
                    requested_at=requested_at,
                    values=values,
                    project=project,
                    session_id=event_session_id,
                )
                if event:
                    if matched_candidate is not None:
                        matched_candidate["consumed"] = True
                    append_event(ordinal, event)
        except OSError as exc:
            # Whatever parsed before the failure is kept, but the batch is
            # marked skipped so the importer neither advances this file's
            # cursor nor treats the unread records as gone.
            warnings.append(_read_failure(file_path, exc, warning_kind))
            continue
        if not new_protocol:
            for candidate in pending_records:
                if candidate["consumed"]:
                    continue
                raw = candidate["raw"]
                values = candidate["values"]
                requested_at = timestamp(raw.get("time"))
                if requested_at is None or sum(values) <= 0:
                    continue
                model_raw = raw.get("model")
                ordinal = _fingerprint_ordinal(occurrences, [
                    session_id, agent_id, raw.get("type"), raw.get("time"),
                    model_raw, raw.get("usageScope"), raw.get("turnId"),
                    values[0], values[2], values[3], values[1],
                ])
                event = _wire_event(
                    kind=kind,
                    source_key=source_key,
                    ordinal=ordinal,
                    model_raw=model_raw,
                    normalize_model=normalize_model,
                    requested_at=requested_at,
                    values=values,
                    project=project,
                    session_id=event_session_id,
                )
                append_event(ordinal, event)
    if warnings:
        return batch(events, count, skipped=True, warnings=tuple(warnings))
    return batch(events, count)


def _parse_legacy_wire(item: UsageSource, stop_event=None) -> ParseBatch:
    if item.context.get("root"):
        root = Path(item.context["root"])
    else:
        try:
            root = item.path.parents[3]
        except IndexError:
            return batch([], 0)
    root = Path(root)
    project_map = _legacy_project_map(root)
    work_hash = str(item.context.get("work_dir_hash") or "")
    project = project_map.get(work_hash) or _project_from_bucket(work_hash)
    model = _legacy_model(root)
    events = []
    count = 0
    seen = set()
    last_ts = None
    try:
        for line_no, raw in _wire_records(item.path):
            count = line_no
            envelope = raw.get("message") if isinstance(raw.get("message"), dict) else raw
            payload = envelope.get("payload") if isinstance(envelope, dict) else None
            if not isinstance(payload, dict):
                continue
            last_ts = timestamp(raw.get("timestamp") or payload.get("timestamp")) or last_ts
            if payload.get("model"):
                model = payload["model"]
            if envelope.get("type") != "StatusUpdate" or not isinstance(payload.get("token_usage"), dict):
                continue
            message_id = payload.get("message_id")
            if message_id and message_id in seen:
                continue
            if message_id:
                seen.add(message_id)
            usage = payload["token_usage"]
            event = make_event(
                kind=KIND, source_key="legacy", ordinal=message_id or f"{item.path.stem}:{line_no}", model=model,
                requested_at=last_ts, input_tokens=usage.get("input_other", 0) + usage.get("input_cache_creation", 0),
                output_tokens=usage.get("output", 0), cached_input_tokens=usage.get("input_cache_read", 0),
                project=project, session_id=item.path.stem,
            )
            if event:
                events.append(event)
    except OSError as exc:
        # Whatever parsed before the failure is kept, but the batch is marked
        # skipped so the importer neither advances this file's cursor nor
        # treats the unread records as gone.
        return batch(events, count, skipped=True,
                     warnings=(_read_failure(item.path, exc),))
    return batch(events, count)


def parse(item: UsageSource, stop_event=None, **_) -> ParseBatch:
    discovery_warnings = tuple(item.context.get("discovery_warnings") or ())
    if discovery_warnings:
        return batch([], 0, skipped=True, warnings=discovery_warnings)
    layout = item.context.get("layout") or "legacy"
    if layout == "current":
        return _parse_current_wire(
            item,
            kind=KIND,
            normalize_model=lambda value: value or "unknown",
            stop_event=stop_event,
        )
    return _parse_legacy_wire(item, stop_event)
