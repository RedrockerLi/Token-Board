"""WorkBuddy JSONL adapter."""

from __future__ import annotations

import math
import os
import re
from pathlib import Path

from ..common import (
    batch,
    config_value,
    iter_jsonl,
    make_event,
    project_name,
    source,
    timestamp,
)
from ..ir import ParseBatch, UsageSource

KIND = "workbuddy"
LABEL = "WorkBuddy"
DEFAULT_PATH = Path.home() / ".workbuddy-ai" / "projects"
# A record id can be copied into several project sessions or data roots.  The
# winning copy is chosen across every file, so one pass must read all of them.
ALWAYS_SCAN = True

_DRIVE_PART = re.compile(r"[A-Za-z]:")


def _find_jsonl_files(directory: Path) -> list[Path]:
    """List JSONL files below *directory* in deterministic child-name order."""
    try:
        children = sorted(directory.iterdir(), key=lambda path: path.name)
    except OSError:
        return []
    files: list[Path] = []
    for child in children:
        try:
            if child.is_dir():
                files.extend(_find_jsonl_files(child))
            elif child.is_file() and child.name.endswith(".jsonl"):
                files.append(child)
        except OSError:
            continue
    return files


def _projects_roots(software: dict) -> list[Path]:
    configured = config_value(software, "data_root", "path") or os.environ.get(
        "VIBE_USAGE_WORKBUDDY_DIRS")
    if configured:
        roots = [Path(value.strip()).expanduser()
                 for value in configured.split(os.pathsep) if value.strip()]
    else:
        roots = [
            Path.home() / ".workbuddy-ai" / "projects",
            Path.home() / ".workbuddy" / "projects",
        ]
    out: list[Path] = []
    seen: set[str] = set()
    for value in roots:
        projects = value if value.name == "projects" else value / "projects"
        key = os.path.abspath(str(projects))
        if key in seen:
            continue
        seen.add(key)
        out.append(projects)
    return out


def discover(software: dict, stop_event=None) -> list[UsageSource]:
    files: list[dict] = []
    seen: set[str] = set()
    for projects in _projects_roots(software):
        for path in _find_jsonl_files(projects):
            key = os.path.abspath(str(path))
            if key in seen:
                continue
            seen.add(key)
            files.append({"path": path, "projects_root": projects})
    if not files:
        return []
    files.sort(key=lambda entry: os.path.abspath(str(entry["path"])))
    # Every file shares one source: per-file sources cannot compare a record
    # with its copies in other sessions or roots, and the importer's upsert
    # would let whichever copy is parsed last decide.
    return [source(files[0]["path"], key=f"{KIND}-files", files=tuple(files))]


def _number(value):
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return 0
    return number if math.isfinite(number) and number >= 0 else 0


def _coalesce(*values):
    for value in values:
        if value is not None:
            return value
    return None


def _detail(value, *keys):
    values = value if isinstance(value, list) else [value]
    for item in values:
        if isinstance(item, dict):
            for key in keys:
                if item.get(key) is not None:
                    return _number(item[key])
    return 0


def _role(record: dict) -> str | None:
    role = record.get("role")
    if role is None and isinstance(record.get("message"), dict):
        role = record["message"].get("role")
    if role == "user":
        return "user"
    if role in {"assistant", "assistant_message"}:
        return "assistant"
    return None


def _completed_assistant(record: dict) -> bool:
    if record.get("type") != "message" or _role(record) != "assistant":
        return False
    message = record.get("message") if isinstance(record.get("message"), dict) else {}
    status = str(_coalesce(
        record.get("status"),
        message.get("status"),
        record.get("state"),
        message.get("state"),
        "",
    )).lower()
    return status in {"completed", "complete", "success"}


def _record_id(record: dict) -> str | None:
    value = record.get("id")
    if value is None or isinstance(value, bool):
        return None
    if not isinstance(value, (str, int, float)):
        return None
    value = str(value).strip()
    return value or None


def _project_from_record(record: dict) -> str | None:
    cwd = record.get("cwd")
    if not isinstance(cwd, str):
        return None
    cwd = cwd.strip()
    if not cwd:
        return None
    stripped = re.sub(r"[\\/]+$", "", cwd)
    parts = [
        part for part in re.split(r"[\\/]", stripped)
        if part and not _DRIVE_PART.fullmatch(part)
    ]
    return parts[-1] if parts else None


def _project_from_file(path: Path, projects_root: str | Path | None) -> str:
    if projects_root is None:
        return "unknown"
    try:
        relative = path.relative_to(Path(projects_root))
    except (TypeError, ValueError):
        return "unknown"
    parts = [part for part in relative.parts if part]
    return project_name(parts[0]) if parts else "unknown"


def _model_for(record: dict, provider: dict) -> str:
    for value in (
        provider.get("requestModelId"),
        record.get("requestModelName"),
        provider.get("requestModelName"),
        provider.get("model"),
    ):
        if isinstance(value, str) and value.strip():
            return value.strip()
    return "unknown"


def _timestamp_for(record: dict):
    message = record.get("message") if isinstance(record.get("message"), dict) else {}
    return _coalesce(
        record.get("completedAt"),
        record.get("completed_at"),
        record.get("timestamp"),
        record.get("createdAt"),
        record.get("created_at"),
        message.get("createdAt"),
        message.get("created_at"),
    )


def _session_id_for(record: dict, path: Path) -> str:
    explicit = record.get("sessionId")
    if explicit is None:
        explicit = record.get("session_id")
    if explicit is None or str(explicit).strip() == "":
        return path.stem
    return str(explicit)


def _usage_for(record: dict, provider: dict) -> dict | None:
    message = record.get("message") if isinstance(record.get("message"), dict) else {}
    primary = provider.get("usage") if isinstance(provider.get("usage"), dict) else (
        message.get("usage") if isinstance(message.get("usage"), dict) else None)
    raw = provider.get("rawUsage") if isinstance(provider.get("rawUsage"), dict) else None
    if primary is None and raw is None:
        return None

    input_details = _coalesce(
        primary.get("input_details") if primary else None,
        primary.get("inputDetails") if primary else None,
        primary.get("inputTokensDetails") if primary else None,
        raw.get("prompt_tokens_details") if raw else None,
    )
    output_details = _coalesce(
        primary.get("output_details") if primary else None,
        primary.get("outputDetails") if primary else None,
        primary.get("outputTokensDetails") if primary else None,
        raw.get("completion_tokens_details") if raw else None,
    )
    cache = _detail(input_details, "cached_tokens", "cachedTokens") or _number(
        _coalesce(
            primary.get("cachedInputTokens") if primary else None,
            primary.get("cache_read_input_tokens") if primary else None,
            primary.get("cacheReadInputTokens") if primary else None,
            raw.get("prompt_cache_hit_tokens") if raw else None,
            raw.get("cache_read_input_tokens") if raw else None,
        )
    )
    reasoning = _detail(
        output_details, "reasoning_tokens", "reasoningTokens"
    ) or _number(_coalesce(
        primary.get("reasoningOutputTokens") if primary else None,
        primary.get("completion_thinking_tokens") if primary else None,
        primary.get("reasoning_tokens") if primary else None,
        primary.get("reasoningTokens") if primary else None,
        raw.get("completion_thinking_tokens") if raw else None,
    ))
    inclusive_input = _number(_coalesce(
        primary.get("inputTokens") if primary else None,
        primary.get("input_tokens") if primary else None,
        raw.get("prompt_tokens") if raw else None,
    ))
    inclusive_output = _number(_coalesce(
        primary.get("outputTokens") if primary else None,
        primary.get("output_tokens") if primary else None,
        raw.get("completion_tokens") if raw else None,
    ))
    cache_miss = _number(raw.get("prompt_cache_miss_tokens") if raw else None)

    # WorkBuddy's aggregate input/output fields include cache reads/reasoning.
    input_tokens = cache_miss if cache_miss > 0 else max(0, inclusive_input - cache)
    output_tokens = max(0, inclusive_output - reasoning)
    score = input_tokens + output_tokens + cache + reasoning
    if score == 0:
        return None
    return {
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "cached_input_tokens": cache,
        "reasoning_output_tokens": reasoning,
        "score": score,
    }


def _source_files(item: UsageSource) -> list[tuple[Path, str | Path | None]]:
    files = item.context.get("files")
    pairs: list[tuple[Path, str | Path | None]] = []
    if isinstance(files, (list, tuple)):
        for entry in files:
            if isinstance(entry, dict):
                raw_path = entry.get("path")
                projects_root = entry.get("projects_root")
            else:
                try:
                    raw_path, projects_root = entry
                except (TypeError, ValueError):
                    continue
            if raw_path is None:
                continue
            pairs.append((Path(raw_path),
                          Path(projects_root) if projects_root else None))
    if not pairs:
        projects_root = item.context.get("projects_root")
        pairs = [(item.path, Path(projects_root) if projects_root else None)]
    pairs.sort(key=lambda pair: os.path.abspath(str(pair[0])))
    unique: list[tuple[Path, str | Path | None]] = []
    seen: set[str] = set()
    for path, projects_root in pairs:
        key = os.path.abspath(str(path))
        if key in seen:
            continue
        seen.add(key)
        unique.append((path, projects_root))
    return unique


def parse(item: UsageSource, stop_event=None, **_) -> ParseBatch:
    ordered: list[dict] = []
    entries_by_id: dict[str, dict] = {}
    count = 0
    skipped = False
    for path, projects_root in _source_files(item):
        if stop_event is not None and stop_event.is_set():
            skipped = True
            break
        project = _project_from_file(path, projects_root)
        file_entries: list[dict] = []
        file_count = 0
        for line_no, record in iter_jsonl(path):
            file_count = line_no
            if stop_event is not None and stop_event.is_set():
                skipped = True
                break
            if not isinstance(record, dict):
                continue
            project = _project_from_record(record) or project
            provider_value = record.get("providerData")
            provider = provider_value if isinstance(provider_value, dict) else {}
            is_function_call = (
                record.get("type") == "function_call"
                and isinstance(provider_value, dict)
            )
            if not (_completed_assistant(record) or is_function_call):
                continue
            usage = _usage_for(record, provider)
            if usage is None:
                continue
            requested_at = timestamp(_timestamp_for(record))
            if requested_at is None:
                continue
            ident = _record_id(record)
            file_entries.append({
                "id": ident,
                "path": path,
                "line_no": line_no,
                "score": usage["score"],
                "model": _model_for(record, provider),
                "requested_at": requested_at,
                "input_tokens": usage["input_tokens"],
                "output_tokens": usage["output_tokens"],
                "cached_input_tokens": usage["cached_input_tokens"],
                "reasoning_output_tokens": usage["reasoning_output_tokens"],
                "session_id": _session_id_for(record, path),
                "project": None,
            })
        count += file_count
        if skipped:
            break
        # WorkBuddy assigns the file's final cwd-derived project to every
        # record it kept from that file.
        for entry in file_entries:
            entry["project"] = project
            ident = entry["id"]
            if ident is None:
                ordered.append(entry)
                continue
            current = entries_by_id.get(ident)
            if current is None:
                entries_by_id[ident] = entry
                ordered.append(entry)
            elif entry["score"] > current["score"]:
                current.clear()
                current.update(entry)

    events = []
    for entry in ordered:
        if entry["id"] is not None:
            source_key = "record"
            ordinal = entry["id"]
        else:
            source_key = str(entry["path"])
            ordinal = f"{entry['path']}:{entry['line_no']}"
        event = make_event(
            kind=KIND, source_key=source_key, ordinal=ordinal,
            model=entry["model"], requested_at=entry["requested_at"],
            input_tokens=entry["input_tokens"],
            output_tokens=entry["output_tokens"],
            cached_input_tokens=entry["cached_input_tokens"],
            reasoning_output_tokens=entry["reasoning_output_tokens"],
            project=entry["project"], session_id=entry["session_id"],
        )
        if event:
            events.append(event)
    return batch(events, count, skipped=skipped)
