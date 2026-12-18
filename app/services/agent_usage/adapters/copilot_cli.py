"""GitHub Copilot CLI session-state adapter."""

import os
from pathlib import Path

from ..common import (
    batch,
    configured_root,
    iter_jsonl,
    make_event,
    project_name,
    safe_int,
    source,
    timestamp,
    walk_files,
)
from ..ir import ParseBatch, UsageSource

KIND = "copilot-cli"
LABEL = "GitHub Copilot CLI"
DEFAULT_PATH = Path.home() / ".copilot" / "session-state"


def discover(software: dict, stop_event=None) -> list[UsageSource]:
    root = configured_root(software, Path(os.environ.get("COPILOT_SESSION_STATE_DIR", DEFAULT_PATH)))
    return [source(path) for path in walk_files(root, ("events.jsonl",))]


def _text(value) -> str | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    return text or None


def _token_details(usage: dict) -> dict[str, int]:
    """Exact counters from ``usage.copilotUsage.tokenDetails`` when present."""
    copilot = usage.get("copilotUsage")
    details = copilot.get("tokenDetails") if isinstance(copilot, dict) else None
    result: dict[str, int] = {}
    if not isinstance(details, list):
        return result
    for item in details:
        if not isinstance(item, dict):
            continue
        token_type = item.get("tokenType")
        if not isinstance(token_type, str) or token_type in result:
            continue
        raw = item.get("tokenCount")
        if raw is None or isinstance(raw, bool):
            continue
        result[token_type] = safe_int(raw)
    return result


def _usage_tokens(usage: dict) -> tuple[int, int, int, int]:
    """Return ``(fresh_input, output, cache_read, cache_write)`` for one usage.

    ``tokenDetails`` carries exact counters when the CLI provides them.  Without
    it, ``inputTokens`` is inclusive of cache reads and cache writes, so fresh
    input is the remainder.  Cache writes have no dedicated IR column and are
    folded back into the prompt input.
    """
    details = _token_details(usage)
    cache_read = (details["cache_read"] if "cache_read" in details
                  else safe_int(usage.get("cacheReadTokens")))
    cache_write = (details["cache_write"] if "cache_write" in details
                   else safe_int(usage.get("cacheWriteTokens")))
    fresh_input = (details["input"] if "input" in details
                   else max(0, safe_int(usage.get("inputTokens"))
                            - cache_read - cache_write))
    output = (details["output"] if "output" in details
              else safe_int(usage.get("outputTokens")))
    return fresh_input, output, cache_read, cache_write


def _record_identity(event: dict, usage: dict, line_no: int) -> str:
    record_id = _text(event.get("id"))
    if record_id:
        return record_id
    accounting = usage.get("accounting")
    if isinstance(accounting, dict):
        sequence = accounting.get("sequence")
        if not isinstance(sequence, bool) and sequence is not None:
            if isinstance(sequence, int) and sequence >= 0:
                return f"seq{sequence}"
            if isinstance(sequence, float) and sequence.is_integer() and sequence >= 0:
                return f"seq{int(sequence)}"
            if isinstance(sequence, str) and sequence.strip().isdigit():
                return f"seq{int(sequence.strip())}"
    return f"line{line_no}"


def parse(item: UsageSource, stop_event=None, **_) -> ParseBatch:
    events = []
    shutdown_rows = []
    project = "unknown"
    session_id = item.path.parent.name
    selected_model = None
    saw_usage_record = False
    count = 0
    for line_no, obj in iter_jsonl(item.path):
        if stop_event is not None and stop_event.is_set():
            return batch(events, count, skipped=True)
        count = line_no
        kind = obj.get("type")
        data = obj.get("data")
        if not isinstance(data, dict):
            data = {}
        if kind in {"session.start", "session.resume"}:
            context = data.get("context")
            if isinstance(context, dict):
                project = project_name(context.get("gitRoot") or context.get("cwd"))
            selected = _text(data.get("selectedModel"))
            if selected:
                selected_model = selected
        elif kind == "session.model_change":
            selected = _text(data.get("newModel"))
            if selected:
                selected_model = selected
        elif kind == "session.usage_record":
            saw_usage_record = True
            ts = timestamp(obj.get("timestamp"))
            usage = data.get("usage")
            if not ts or not isinstance(usage, dict):
                continue
            fresh_input, output, cache_read, cache_write = _usage_tokens(usage)
            if not (fresh_input or output or cache_read or cache_write):
                continue
            event = make_event(
                kind=KIND,
                source_key=f"session:{session_id}",
                ordinal=_record_identity(obj, usage, line_no),
                model=selected_model or _text(usage.get("model")) or "unknown",
                requested_at=ts,
                input_tokens=fresh_input + cache_write,
                output_tokens=output,
                cached_input_tokens=cache_read,
                project=project,
                session_id=session_id,
            )
            if event:
                events.append(event)
        elif kind == "session.shutdown":
            ts = timestamp(obj.get("timestamp"))
            if not ts:
                continue
            metrics = data.get("modelMetrics")
            if not isinstance(metrics, dict):
                continue
            for model, metric in metrics.items():
                usage = metric.get("usage") if isinstance(metric, dict) else None
                if not isinstance(usage, dict):
                    continue
                shutdown_rows.append((line_no, ts, project, model, usage))

    # Older CLI versions never wrote per-call usage_record events; only those
    # files fall back to the shutdown summary so the two never double count.
    if saw_usage_record:
        return batch(events, count)

    for line_no, ts, project_at_shutdown, model, usage in shutdown_rows:
        fresh_input, output, cache_read, cache_write = _usage_tokens(usage)
        event = make_event(
            kind=KIND,
            source_key=item.state_key,
            ordinal=f"{line_no}:{model}",
            model=model,
            requested_at=ts,
            input_tokens=fresh_input + cache_write,
            output_tokens=output,
            cached_input_tokens=cache_read,
            project=project_at_shutdown,
            session_id=session_id,
        )
        if event:
            events.append(event)
    return batch(events, count)
