"""Gemini CLI JSON/JSONL session adapter."""

from pathlib import Path

from ..common import (
    batch,
    configured_root,
    iter_jsonl,
    make_event,
    project_name,
    read_json,
    safe_float,
    source,
    timestamp,
)
from ..ir import ParseBatch, UsageSource
from .record_identity import assign_ordinals

KIND = "gemini-cli"
LABEL = "Gemini CLI"
DEFAULT_PATH = Path.home() / ".gemini" / "tmp"

_SESSION_SUFFIXES = (".json", ".jsonl")
_MAX_CHAT_DEPTH = 2


def _is_session_file(path: Path, *, nested: bool) -> bool:
    if path.suffix not in _SESSION_SUFFIXES:
        return False
    if not nested and not path.name.startswith("session-"):
        return False
    # After the .jsonl migration Gemini CLI leaves the legacy .json next to
    # the live .jsonl; only the .jsonl describes the session.
    if path.suffix == ".json" and path.with_suffix(".jsonl").is_file():
        return False
    return True


def _collect_chat_files(directory: Path, *, depth: int, nested: bool) -> list[Path]:
    if depth > _MAX_CHAT_DEPTH:
        return []
    try:
        entries = sorted(directory.iterdir(), key=lambda path: path.name)
    except OSError:
        return []
    found = []
    for entry in entries:
        try:
            if entry.is_symlink():
                continue
            if entry.is_dir():
                found.extend(_collect_chat_files(
                    entry, depth=depth + 1, nested=True))
            elif entry.is_file() and _is_session_file(entry, nested=nested):
                found.append(entry)
        except OSError:
            continue
    return found


def discover(software: dict, stop_event=None) -> list[UsageSource]:
    root = configured_root(software, DEFAULT_PATH)
    try:
        projects = sorted(root.iterdir(), key=lambda path: path.name)
    except OSError:
        return []
    sources = []
    for project in projects:
        try:
            if not project.is_dir():
                continue
            chats = project / "chats"
            if not chats.is_dir():
                continue
        except OSError:
            continue
        sources.extend(source(path) for path in _collect_chat_files(
            chats, depth=0, nested=False))
    return sources


def _records(path: Path):
    if path.suffix == ".jsonl":
        records = []
        directories = None
        for _, obj in iter_jsonl(path):
            if directories is None and isinstance(obj.get("directories"), list):
                directories = obj["directories"]
            if isinstance(obj.get("type") or obj.get("role"), str):
                records.append((obj, directories))
        return records, directories
    data = read_json(path)
    if not isinstance(data, dict):
        return [], None
    directories = data.get("directories")
    if not isinstance(directories, list):
        directories = None
    return [
        (obj, directories)
        for obj in (data.get("messages") or data.get("history") or [])
        if isinstance(obj, dict)
    ], directories


def _extract_usage(obj: dict):
    """Return ``(input, output, cached, reasoning)`` buckets for one message.

    Gemini CLI's TokensSummary lives in ``tokens`` and already includes cached
    input and thoughts in its totals.  Only a dict uses that branch; a null or
    malformed ``tokens`` value falls back to the raw Gemini usageMetadata shape.
    """
    tokens = obj.get("tokens")
    if isinstance(tokens, dict):
        cached = tokens.get("cached", 0)
        reasoning = tokens.get("thoughts", 0)
        input_tokens = max(
            0.0, safe_float(tokens.get("input", 0)) - safe_float(cached))
        output_tokens = max(
            0.0, safe_float(tokens.get("output", 0)) - safe_float(reasoning))
        return input_tokens, output_tokens, cached, reasoning

    usage = obj.get("usageMetadata")
    if not isinstance(usage, dict) or not usage:
        fallback = obj.get("usage")
        if isinstance(fallback, dict):
            usage = fallback
    if not isinstance(usage, dict):
        return None
    cached = usage.get("cachedContentTokenCount", 0)
    reasoning = usage.get("thoughtsTokenCount", 0)
    input_total = usage.get(
        "promptTokenCount", usage.get("input_tokens", 0))
    output_total = usage.get(
        "candidatesTokenCount", usage.get("output_tokens", 0))
    input_tokens = max(
        0.0, safe_float(input_total) - safe_float(cached))
    output_tokens = max(
        0.0, safe_float(output_total) - safe_float(reasoning))
    return input_tokens, output_tokens, cached, reasoning


def parse(item: UsageSource, stop_event=None, **_) -> ParseBatch:
    records, directories = _records(item.path)
    project = project_name(directories[0]) if directories else "unknown"
    # Session logs are appended to and may be rewritten (rewind, compaction), so
    # the record index is not its identity; the record content is.
    payloads = []
    for obj, _ in records:
        role = obj.get("type") or obj.get("role")
        if not isinstance(role, str) or role not in {"gemini", "model", "assistant"}:
            continue
        usage = _extract_usage(obj)
        if usage is None:
            continue
        input_tokens, output_tokens, cached, reasoning = usage
        payloads.append(dict(
            kind=KIND, source_key=item.state_key, model=obj.get("model", "unknown"),
            requested_at=timestamp(obj.get("timestamp") or obj.get("createTime")),
            input_tokens=input_tokens, output_tokens=output_tokens,
            cached_input_tokens=cached, reasoning_output_tokens=reasoning,
            project=project, session_id=item.path.stem,
        ))
    events = []
    for payload, ordinal in zip(payloads, assign_ordinals(payloads)):
        if ordinal is None:
            continue
        event = make_event(**payload, ordinal=ordinal)
        if event:
            events.append(event)
    return batch(events, len(records))
