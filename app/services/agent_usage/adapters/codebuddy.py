"""CodeBuddy Code CLI usage adapter (Tencent terminal agent)."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from ..common import (
    batch,
    config_value,
    iter_jsonl,
    make_event,
    project_name,
    safe_int,
    source,
    timestamp,
    walk_files,
)
from ..ir import ParseBatch, UsageSource

KIND = "codebuddy"
LABEL = "CodeBuddy"
DESCRIPTION = "CodeBuddy 本地用量"
DEFAULT_PATH = Path.home() / ".codebuddy" / "projects"
# A source groups every transcript of its projects directory: the same call
# can be copied into more than one file, and the copy with the highest usage
# score has to win regardless of which file is scanned last.  The cursor
# therefore cannot depend on one file's stat alone.
ALWAYS_SCAN = True

ROUTING_TIER_IDS = {
    "auto", "default", "default-model", "fast", "turbo", "lite",
    "ultimate", "performance", "efficient",
}


def strip_custom_prefix(model: str) -> str:
    """Drop CodeBuddy's ``custom-*:<id>`` routing prefix from a model id."""
    prefix, separator, rest = model.partition(":")
    if separator and prefix.startswith("custom-") and rest.strip():
        return rest.strip()
    return model


def normalize_model(model: Any) -> str:
    m = strip_custom_prefix(str(model or "").strip())
    if not m:
        return "unknown"
    lower = m.lower()
    return f"codebuddy-{lower}" if lower in ROUTING_TIER_IDS else m


def resolve_roots(software: dict | None = None) -> list[Path]:
    if software:
        override = config_value(software, "data_root", "path")
        if override:
            root = Path(override).expanduser()
            if root.name == "projects" or not (root / "projects").is_dir():
                return [root]
            return [root / "projects"]
    env_dirs = os.environ.get("VIBE_USAGE_CODEBUDDY_DIRS", "").strip()
    if env_dirs:
        return [Path(part.strip()).expanduser() for part in env_dirs.split(os.pathsep) if part.strip()]
    config_dir = os.environ.get("CODEBUDDY_CONFIG_DIR", "").strip()
    if config_dir:
        return [Path(config_dir).expanduser() / "projects"]
    return [DEFAULT_PATH]


def discover(software: dict, stop_event=None) -> list[UsageSource]:
    warnings: list[UsageSource] = []
    entries: list[tuple[Path, Path]] = []
    seen: set[Path] = set()
    for root in resolve_roots(software):
        projects_dir = root if root.name == "projects" or not (root / "projects").is_dir() else root / "projects"
        if not projects_dir.is_dir():
            continue
        try:
            found = sorted(walk_files(projects_dir, (".jsonl",)), key=str)
        except OSError as err:
            warnings.append(source(
                projects_dir,
                key=f"{KIND}-discovery",
                discovery_warnings=(f"codebuddy: cannot read directory {projects_dir}: {err}",),
            ))
            continue
        for path in found:
            if stop_event is not None and stop_event.is_set():
                break
            try:
                identity = path.resolve()
            except OSError:
                identity = path
            if identity in seen:
                continue
            seen.add(identity)
            entries.append((path, projects_dir))
        if stop_event is not None and stop_event.is_set():
            break
    if not entries:
        return warnings
    paths = tuple(path for path, _ in entries)
    projects_dirs = tuple((str(path), str(projects_dir)) for path, projects_dir in entries)
    root_key = "|".join(dict.fromkeys(str(projects_dir) for _, projects_dir in entries))
    return [
        *warnings,
        source(
            paths[0],
            key=f"{KIND}:{root_key}",
            projects_dir=root_key if len({projects_dir for _, projects_dir in entries}) == 1
            else None,
            files=paths,
            file_projects=projects_dirs,
        ),
    ]


def _extract_fallback_project(file_path: Path, projects_dir: Path) -> str:
    try:
        relative = file_path.relative_to(projects_dir)
        folder = relative.parts[0] if relative.parts else ""
    except ValueError:
        folder = file_path.parent.name
    parts = [part for part in folder.split("-") if part]
    return parts[-1] if parts else "unknown"


def _text_id(value: Any) -> str:
    if value is None or isinstance(value, bool):
        return ""
    if isinstance(value, (str, int)):
        return str(value).strip()
    return ""


def _step_seq(provider_data: dict) -> str | None:
    value = provider_data.get("stepSeq")
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        return str(int(value)) if value.is_integer() else None
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def _nested_number(mapping: dict, *keys: str) -> int:
    current: Any = mapping
    for key in keys:
        if not isinstance(current, dict):
            return 0
        current = current.get(key)
    return safe_int(current)


def _raw_usage_counts(raw: dict) -> tuple[int, int, int]:
    """CodeBuddy's OpenAI-style ``rawUsage`` in adapter input buckets."""
    prompt = safe_int(raw.get("prompt_tokens"))
    cache_read = max(
        safe_int(raw.get("prompt_cache_hit_tokens")),
        safe_int(raw.get("cache_read_input_tokens")),
        safe_int(raw.get("cached_tokens")),
        _nested_number(raw, "prompt_tokens_details", "cached_tokens"),
    )
    cache_write = max(
        safe_int(raw.get("prompt_cache_write_tokens")),
        safe_int(raw.get("cache_creation_input_tokens")),
    )
    # completion_tokens already includes completion_thinking_tokens /
    # completion_tokens_details.reasoning_tokens; adding them would double count.
    output = safe_int(raw.get("completion_tokens"))
    fresh_input = max(0, prompt - cache_read - cache_write)
    # Cache writes fold into the prompt bucket; cache reads stay separate.
    return fresh_input + cache_write, output, cache_read


def _provider_usage_counts(usage: dict) -> tuple[int, int, int]:
    """CodeBuddy's normalized ``providerData.usage`` shape."""
    if not any(key in usage for key in (
            "inputTokens", "outputTokens", "inputTokensDetails", "outputTokensDetails")):
        # Also accept an Anthropic-style usage block if a build stores one here.
        if any(key in usage for key in (
                "input_tokens", "output_tokens",
                "cache_read_input_tokens", "cache_creation_input_tokens")):
            return _message_usage_counts(usage)
    prompt = safe_int(usage.get("inputTokens"))
    cache_read = 0
    details = usage.get("inputTokensDetails")
    if isinstance(details, list):
        cache_read = sum(
            safe_int(item.get("cached_tokens"))
            for item in details if isinstance(item, dict)
        )
    # outputTokensDetails[].reasoning_tokens is already part of outputTokens.
    fresh_input = max(0, prompt - cache_read)
    return fresh_input, safe_int(usage.get("outputTokens")), cache_read


def _message_usage_counts(usage: dict) -> tuple[int, int, int]:
    cache_write = safe_int(usage.get("cache_creation_input_tokens"))
    return (
        safe_int(usage.get("input_tokens")) + cache_write,
        safe_int(usage.get("output_tokens")),
        safe_int(usage.get("cache_read_input_tokens")),
    )


def _record_usage(obj: dict, message: dict | None, provider_data: dict) -> tuple[int, int, int] | None:
    record_type = str(obj.get("type") or "").strip().lower()
    role_value: Any = obj.get("role")
    if not isinstance(role_value, str) or not role_value.strip():
        role_value = message.get("role") if isinstance(message, dict) else None
    role = str(role_value or "").strip().lower()
    is_function_call = record_type == "function_call"
    is_assistant = record_type == "assistant" or (
        record_type in {"message", ""}
        and role in {"assistant", "assistant_message"}
    )
    if is_function_call or is_assistant:
        raw = provider_data.get("rawUsage")
        if isinstance(raw, dict):
            return _raw_usage_counts(raw)
        normalized = provider_data.get("usage")
        if isinstance(normalized, dict):
            return _provider_usage_counts(normalized)
    if isinstance(message, dict) and isinstance(message.get("usage"), dict):
        return _message_usage_counts(message["usage"])
    return None


def _call_identity(obj: dict, message: dict | None, provider_data: dict) -> str | None:
    message_id = _text_id(message.get("id")) if isinstance(message, dict) else ""
    provider_id = _text_id(provider_data.get("messageId"))
    if message_id or provider_id:
        base = message_id or provider_id
        step = _step_seq(provider_data)
        return f"{base}:{step}" if step is not None else base
    record_id = _text_id(obj.get("id"))
    return record_id or None


def parse(item: UsageSource, stop_event=None, **_) -> ParseBatch:
    discovery_warnings = tuple(item.context.get("discovery_warnings") or ())
    if discovery_warnings:
        return batch([], 0, skipped=True, warnings=discovery_warnings)

    default_projects_dir = Path(
        item.context.get("projects_dir") or item.path.parent.parent)
    raw_files = item.context.get("files")
    if isinstance(raw_files, (list, tuple)) and raw_files:
        directories = {
            str(path): Path(directory)
            for path, directory in (item.context.get("file_projects") or ())
        }
        files = [
            (Path(path), directories.get(str(path), default_projects_dir))
            for path in raw_files
        ]
    else:
        files = [(item.path, default_projects_dir)]
    if not any(path.is_file() for path, _ in files):
        return batch([], 0)

    by_key: dict[str, dict] = {}
    anonymous: list[dict] = []
    count = 0

    for path, projects_dir in files:
        if stop_event is not None and stop_event.is_set():
            break
        if not path.is_file():
            continue
        fallback_project = _extract_fallback_project(path, projects_dir)
        session_id = path.stem
        file_count = 0
        try:
            for line_no, obj in iter_jsonl(path):
                file_count = line_no
                if stop_event is not None and stop_event.is_set():
                    break
                if not isinstance(obj, dict):
                    continue

                message = obj.get("message") if isinstance(obj.get("message"), dict) else None
                provider_data = obj.get("providerData") if isinstance(obj.get("providerData"), dict) else {}
                tokens = _record_usage(obj, message, provider_data)
                if tokens is None:
                    continue
                input_tokens, output_tokens, cached_input_tokens = tokens
                if input_tokens + output_tokens + cached_input_tokens == 0:
                    continue

                raw_ts = obj.get("timestamp")
                if raw_ts is None and isinstance(message, dict):
                    raw_ts = message.get("timestamp")
                ts = timestamp(raw_ts)
                if not ts:
                    continue

                candidates = [
                    message.get("model") if isinstance(message, dict) else None,
                    provider_data.get("requestModelId"),
                    provider_data.get("model"),
                ]
                raw_model = next(
                    (str(c).strip() for c in candidates if isinstance(c, str) and str(c).strip()),
                    "unknown",
                )
                model = normalize_model(raw_model)

                cwd = obj.get("cwd")
                project = project_name(cwd, fallback_project) if cwd else fallback_project
                s_id = _text_id(obj.get("sessionId")) or session_id

                call_identity = _call_identity(obj, message, provider_data)
                entry = {
                    "dedup_key": call_identity,
                    "source_key": "call" if call_identity else "line",
                    "ordinal": call_identity or f"{path}:{line_no}",
                    "usage_score": input_tokens + output_tokens + cached_input_tokens,
                    "model": model,
                    "project": project,
                    "requested_at": ts,
                    "input_tokens": input_tokens,
                    "output_tokens": output_tokens,
                    "cached_input_tokens": cached_input_tokens,
                    "session_id": s_id,
                }

                if not call_identity:
                    anonymous.append(entry)
                else:
                    current = by_key.get(call_identity)
                    if not current or entry["usage_score"] > current["usage_score"]:
                        by_key[call_identity] = entry
        except OSError as err:
            return batch([], count + file_count, skipped=True,
                         warnings=(f"codebuddy: cannot read {path}: {err}",))
        count += file_count

    events = []
    for entry in [*anonymous, *by_key.values()]:
        event = make_event(
            kind=KIND,
            source_key=entry["source_key"],
            ordinal=entry["ordinal"],
            model=entry["model"],
            requested_at=entry["requested_at"],
            input_tokens=entry["input_tokens"],
            output_tokens=entry["output_tokens"],
            cached_input_tokens=entry["cached_input_tokens"],
            project=entry["project"],
            session_id=entry["session_id"],
        )
        if event:
            events.append(event)

    return batch(events, count)
