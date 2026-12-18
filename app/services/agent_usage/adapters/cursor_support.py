"""Pure helpers for the Cursor usage adapter.

The module holds Cursor-specific credential decoding, network warning
formatting, CSV/event parsing and entry deduplication.  HTTP requests and sync
state stay in :mod:`app.services.agent_usage.adapters.cursor`.
"""

from __future__ import annotations

import base64
import csv
import errno as errno_codes
import io
import json
import math
import os
import socket
from datetime import datetime, timezone
from pathlib import Path
from urllib.error import HTTPError

from ..common import sqlite_rows_snapshot

_KIND = "cursor"
SESSION_COOKIE = "WorkosCursorSessionToken"
HALF_HOUR_MS = 30 * 60 * 1000

# Cursor computes the export over the requested range. Large accounts can take
# over a minute; the reference parser raised its default to 120s so a timeout
# is not mistaken for an empty usage snapshot.
DEFAULT_FETCH_TIMEOUT_MS = 120_000
MAX_FETCH_TIMEOUT_MS = 2_147_483_647


def _base_url() -> str:
    return os.environ.get("CURSOR_WEB_BASE_URL", "https://cursor.com").strip().rstrip("/") or "https://cursor.com"


def _base_headers(accept: str) -> dict[str, str]:
    return {
        "Accept": accept,
        "Origin": "https://cursor.com",
        "Referer": "https://cursor.com/dashboard?tab=usage",
        "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36",
    }


def decode_token_value(value) -> str | None:
    """Decode Cursor's stored access token (TEXT, UTF-16LE BLOB, or NUL text)."""
    if isinstance(value, memoryview):
        value = value.tobytes()
    if isinstance(value, bytearray):
        value = bytes(value)
    if isinstance(value, str):
        if "\x00" in value:
            try:
                raw = value.encode("latin-1")
            except UnicodeEncodeError:
                raw = None
            if raw is not None and len(raw) % 2 == 0:
                try:
                    decoded = raw.decode("utf-16-le").replace("\x00", "").strip()
                except UnicodeDecodeError:
                    decoded = ""
                if decoded:
                    return decoded
            return value.replace("\x00", "").strip() or None
        return value.strip() or None
    if isinstance(value, (bytes, bytearray, memoryview)):
        raw = bytes(value)
        if not raw:
            return None
        # ASCII UTF-16LE has a zero high byte for every character.  Check that
        # before UTF-8: the byte stream is also valid UTF-8, just with NULs.
        utf16 = len(raw) % 2 == 0 and all(raw[i] == 0 for i in range(1, len(raw), 2))
        if utf16:
            decoded = raw.decode("utf-16-le", errors="replace").replace("\x00", "")
        else:
            decoded = raw.decode("utf-8", errors="replace").replace("\x00", "")
        return decoded.strip() or None
    # Defensive: a wrapper that JSON-encodes SQLite BLOBs.
    if isinstance(value, dict) and value.get("type") == "Buffer" and isinstance(value.get("data"), list):
        try:
            return decode_token_value(bytes(int(item) & 0xFF for item in value["data"]))
        except (TypeError, ValueError):
            return None
    return None


def _token(db: Path) -> str | None:
    rows = sqlite_rows_snapshot(
        db,
        "SELECT hex(value) FROM ItemTable WHERE key='cursorAuth/accessToken' LIMIT 1",
        raise_on_error=True,
    )
    if not rows:
        return None
    raw = rows[0][0]
    if raw is None:
        return None
    if isinstance(raw, (bytes, bytearray, memoryview)):
        return decode_token_value(bytes(raw))
    if isinstance(raw, str):
        try:
            return decode_token_value(bytes.fromhex(raw.strip()))
        except ValueError:
            return decode_token_value(raw)
    return None


def _jwt_payload(token: str) -> dict | None:
    try:
        parts = token.split(".")
        if len(parts) < 2:
            return None
        payload = parts[1]
        payload += "=" * (-len(payload) % 4)
        decoded = json.loads(base64.urlsafe_b64decode(payload).decode("utf-8"))
        return decoded if isinstance(decoded, dict) else None
    except (IndexError, ValueError, TypeError, json.JSONDecodeError):
        return None


def _jwt_sub(token: str) -> str | None:
    decoded = _jwt_payload(token)
    sub = decoded.get("sub") if decoded else None
    return sub.strip() if isinstance(sub, str) and sub.strip() else None


def _cursor_user_id(token: str) -> str | None:
    sub = _jwt_sub(token)
    if not sub:
        return None
    return sub.split("|")[-1].strip() or None


def _cursor_account_label(sub: str | None) -> str | None:
    if not sub:
        return None
    if "|" in sub:
        provider = sub.split("|", 1)[0]
        identifier = sub.split("|")[-1].strip()
    else:
        provider, identifier = None, sub
    masked = f"{identifier[:4]}…{identifier[-4:]}" if len(identifier) > 12 else identifier
    return f"{provider}|{masked}" if provider else masked


def _cookie_value(token: str) -> str:
    sub = _jwt_sub(token)
    return f"{sub}%3A%3A{token}" if sub else token


def _cookie_values(token: str) -> list[str]:
    """Return the browser and legacy Cursor cookie formats in priority order."""
    sub = _jwt_sub(token)
    values = []
    if sub:
        values.append(f"{sub}%3A%3A{token}")
    user_id = _cursor_user_id(token)
    if user_id:
        values.append(f"{user_id}%3A%3A{token}")
    values.append(token)
    return list(dict.fromkeys(values))


def _credential_attempts(token: str) -> list[dict[str, str]]:
    attempts = [
        {"Cookie": f"{SESSION_COOKIE}={value}"}
        for value in _cookie_values(token)
    ]
    attempts.append({"Authorization": f"Bearer {token}"})
    return attempts


def _session_cookie(token: str) -> str | None:
    user_id = _cursor_user_id(token)
    if not user_id:
        return None
    return f"{SESSION_COOKIE}={user_id}%3A%3A{token}"


def resolve_cursor_fetch_timeout(value) -> int:
    try:
        parsed = float(value)
    except (TypeError, ValueError, OverflowError):
        return DEFAULT_FETCH_TIMEOUT_MS
    if not parsed.is_integer() or not 0 < parsed <= MAX_FETCH_TIMEOUT_MS:
        return DEFAULT_FETCH_TIMEOUT_MS
    return int(parsed)


def _network_warning(exc: BaseException, timeout_ms: int) -> str:
    codes = []
    seen = set()
    timed_out = False

    def visit(value) -> None:
        nonlocal timed_out
        if value is None or id(value) in seen:
            return
        seen.add(id(value))
        if isinstance(value, TimeoutError):
            timed_out = True
        code = getattr(value, "errno", None) or getattr(value, "code", None)
        if isinstance(code, int):
            code = errno_codes.errorcode.get(code) or next(
                (name for name in ("EAI_AGAIN", "EAI_NONAME", "EAI_FAIL")
                 if getattr(socket, name, None) == code),
                None,
            )
            if code == "EAI_NONAME":
                code = "ENOTFOUND"
        if isinstance(code, str) and code not in codes:
            codes.append(code)
        reason = getattr(value, "reason", None)
        if isinstance(reason, BaseException):
            visit(reason)
        elif isinstance(reason, str) and "timed out" in reason.lower():
            timed_out = True
        cause = getattr(value, "__cause__", None)
        if isinstance(cause, BaseException):
            visit(cause)

    visit(exc)
    code = codes[0] if codes else None
    if isinstance(exc, HTTPError):
        detail = f"HTTP {exc.code}"
    elif timed_out or any(value in {"ETIMEDOUT", "UND_ERR_CONNECT_TIMEOUT"}
                          for value in codes):
        detail = f"timeout after {timeout_ms}ms"
    elif isinstance(code, str):
        detail = ", ".join(codes)
    else:
        detail = "network error"
    if "timeout" in detail.lower():
        hint = "Cursor 用量导出超时，请稍后重试；可通过 VIBE_USAGE_CURSOR_FETCH_TIMEOUT_MS 增大等待时间。"
    elif any(value in {"ENOTFOUND", "EAI_AGAIN"} for value in codes):
        hint = "请检查 DNS 和终端代理配置。"
    elif any("CERT" in value or value in {
            "SELF_SIGNED_CERT_IN_CHAIN", "UNABLE_TO_VERIFY_LEAF_SIGNATURE",
            "ERR_TLS_CERT_ALTNAME_INVALID",
    } for value in codes):
        hint = "请检查系统时间及代理或公司网络的 CA 证书配置。"
    else:
        hint = "请检查终端网络和代理配置。"
    return f"cursor: 用量导入暂跳过（{detail}）。{hint}"


class _Skip(Exception):
    """A soft skip: the run is skipped with a warning, state is preserved."""

    def __init__(self, message: str, *, billing_failure: str | None = None):
        super().__init__(message)
        self.billing_failure = billing_failure


class _AuthRejected(Exception):
    pass


class _SessionRejected(Exception):
    def __init__(self, message: str, *, billing_failure: str | None = None):
        super().__init__(message)
        self.billing_failure = billing_failure


def _warning(message: str) -> str:
    text = str(message)
    return text if text.startswith("cursor: ") else f"cursor: {text}"


def _round_half_hour(ms: int) -> int:
    return (int(ms) // HALF_HOUR_MS) * HALF_HOUR_MS


def _window_of(ms: int) -> int:
    return _round_half_hour(ms)


def _iso_from_ms(ms: int) -> str:
    moment = datetime.fromtimestamp(ms / 1000.0, tz=timezone.utc)
    millis = int(ms) % 1000
    return moment.strftime("%Y-%m-%dT%H:%M:%S") + f".{millis:03d}Z"


def _iso_seconds_from_ms(ms: int) -> str:
    moment = datetime.fromtimestamp(ms / 1000.0, tz=timezone.utc).replace(microsecond=0)
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_iso_ms(value) -> int | None:
    parsed = _parse_time_ms(value)
    return parsed[0] if parsed else None


def _parse_time_ms(value) -> tuple[int, str] | None:
    if value is None:
        return None
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        if len(text) == 10 and text[4] == "-" and text[7] == "-":
            text = f"{text}T00:00:00Z"
    else:
        text = value
    try:
        if isinstance(value, bool):
            return None
        from app.core.time import parse_external_timestamp, format_utc
        parsed = parse_external_timestamp(text)
    except (ValueError, TypeError, OverflowError):
        return None
    if parsed is None:
        return None
    try:
        ms = int(round(parsed.timestamp() * 1000))
        return ms, format_utc(parsed)
    except (OverflowError, OSError, ValueError):
        return None


def _later_ms(left: int | None, right: int | None) -> int | None:
    if left is None:
        return right
    if right is None:
        return left
    return max(left, right)


def _token_count(value) -> int:
    if value is None:
        return 0
    try:
        raw = str(value).replace(",", "").strip()
        if not raw:
            return 0
        number = float(raw)
    except (TypeError, ValueError, OverflowError):
        return 0
    if not math.isfinite(number) or number <= 0:
        return 0
    return int(round(number))


def _csv_int(value) -> int:
    return _token_count(value)


def _entry(model: str, ms: int, input_tokens: int, output_tokens: int,
           cached_input_tokens: int) -> dict:
    return {
        "kind": _KIND,
        "model": model,
        "requested_at": _iso_seconds_from_ms(ms),
        "input_tokens": max(0, int(input_tokens)),
        "output_tokens": max(0, int(output_tokens)),
        "cached_input_tokens": max(0, int(cached_input_tokens)),
        "reasoning_output_tokens": 0,
        "project": "unknown",
        "input_includes_cache": False,
        "_ms": int(ms),
    }


def _entries_from_csv(text) -> dict:
    """Parse one CSV export, reporting empty/unusable responses explicitly."""
    raw_text = str(text or "").lstrip("﻿")
    if not raw_text.strip():
        return {
            "entries": [], "events": 0, "latest_ms": None, "latest_token_ms": None,
            "headerMismatch": True, "unusable": "未返回 CSV 表头",
        }
    try:
        rows = list(csv.reader(io.StringIO(raw_text)))
    except csv.Error as exc:
        return {
            "entries": [], "events": 0, "latest_ms": None, "latest_token_ms": None,
            "headerMismatch": True, "unusable": f"CSV 解析失败: {exc}",
        }
    if not rows:
        return {
            "entries": [], "events": 0, "latest_ms": None, "latest_token_ms": None,
            "headerMismatch": True, "unusable": "未返回 CSV 表头",
        }

    header = [str(h).strip() for h in rows[0]]

    def idx(name: str) -> int:
        try:
            return header.index(name)
        except ValueError:
            lowered = name.lower()
            for index, value in enumerate(header):
                if value.lower() == lowered:
                    return index
            return -1

    date_idx = idx("Date")
    model_idx = idx("Model")
    input_cache_write_idx = idx("Input (w/ Cache Write)")
    input_no_cache_idx = idx("Input (w/o Cache Write)")
    cache_read_idx = idx("Cache Read")
    output_idx = idx("Output Tokens")
    has_token_column = (
        input_cache_write_idx >= 0 or input_no_cache_idx >= 0
        or cache_read_idx >= 0 or output_idx >= 0
    )

    if len(rows) == 1:
        return {
            "entries": [], "events": 0, "latest_ms": None, "latest_token_ms": None,
            "empty": date_idx >= 0 and model_idx >= 0 and has_token_column,
            "unusable": "返回了空表",
        }
    if date_idx < 0 or model_idx < 0 or not has_token_column:
        sample = ", ".join(header[:8])
        return {
            "entries": [], "events": 0, "latest_ms": None, "latest_token_ms": None,
            "headerMismatch": True,
            "unusable": f"导出表头与预期不符（当前表头: {sample}）",
        }

    entries = []
    latest_ms = None
    latest_token_ms = None
    event_count = 0
    empty = True
    for row in rows[1:]:
        if not row or (len(row) == 1 and not row[0].strip()):
            continue
        empty = False

        def cell(index: int) -> str:
            return row[index] if 0 <= index < len(row) else ""

        parsed = _parse_time_ms(cell(date_idx))
        model = cell(model_idx).strip()
        if not parsed or not model:
            continue
        ms, _ = parsed
        event_count += 1
        latest_ms = _later_ms(latest_ms, ms)

        input_cache_write = _csv_int(cell(input_cache_write_idx)) if input_cache_write_idx >= 0 else 0
        input_no_cache = _csv_int(cell(input_no_cache_idx)) if input_no_cache_idx >= 0 else 0
        cache_read = _csv_int(cell(cache_read_idx)) if cache_read_idx >= 0 else 0
        output = _csv_int(cell(output_idx)) if output_idx >= 0 else 0
        if input_cache_write + input_no_cache + cache_read + output <= 0:
            continue
        latest_token_ms = _later_ms(latest_token_ms, ms)
        entries.append(_entry(model, ms, input_cache_write + input_no_cache, output, cache_read))

    if not entries:
        unusable = (
            f"返回了 {event_count} 行，但没有任何 token 计数"
            if event_count > 0 else "没有返回任何用量行"
        )
        return {
            "entries": entries, "events": event_count, "latest_ms": latest_ms,
            "latest_token_ms": latest_token_ms, "empty": empty, "unusable": unusable,
        }
    return {
        "entries": entries, "events": event_count, "latest_ms": latest_ms,
        "latest_token_ms": latest_token_ms, "empty": empty,
    }


def _event_time_ms(event) -> int | None:
    if not isinstance(event, dict):
        return None
    parsed = _parse_time_ms(event.get("timestamp"))
    return parsed[0] if parsed else None


def _entries_from_events(events) -> dict:
    entries = []
    latest_ms = None
    latest_token_ms = None
    token_event_count = 0
    for event in events or ():
        ms = _event_time_ms(event)
        if ms is not None:
            latest_ms = _later_ms(latest_ms, ms)
        if not isinstance(event, dict):
            continue
        model = event.get("model")
        model = model.strip() if isinstance(model, str) else ""
        if ms is None or not model:
            continue
        usage = event.get("tokenUsage")
        if not isinstance(usage, dict):
            continue
        input_tokens = _token_count(usage.get("inputTokens")) + _token_count(usage.get("cacheWriteTokens"))
        output_tokens = _token_count(usage.get("outputTokens"))
        cached_input_tokens = _token_count(usage.get("cacheReadTokens"))
        if input_tokens + output_tokens + cached_input_tokens <= 0:
            continue
        latest_token_ms = _later_ms(latest_token_ms, ms)
        token_event_count += 1
        entries.append(_entry(model, ms, input_tokens, output_tokens, cached_input_tokens))
    return {
        "entries": entries, "latest_ms": latest_ms, "latest_token_ms": latest_token_ms,
        "token_event_count": token_event_count,
    }


def _invalid_billing_page() -> _Skip:
    return _Skip(
        "cursor: Cursor usage request skipped (invalid Billing V2 page).",
        billing_failure="invalid_page",
    )


def _billing_entry(row, diagnostics: dict):
    if not isinstance(row, dict):
        raise _invalid_billing_page()
    if not isinstance(row.get("product"), str) or not isinstance(row.get("chargeCategory"), str):
        raise _invalid_billing_page()
    if row.get("product") != "cursor" or row.get("chargeCategory") != "usage":
        return None
    usage = row.get("usage") if isinstance(row.get("usage"), dict) else {}
    input_tokens = (
        _token_count(usage.get("prompt-text-tokens"))
        + _token_count(usage.get("cache-write-text-tokens"))
    )
    cached_input_tokens = _token_count(usage.get("cached-prompt-text-tokens"))
    output_tokens = _token_count(usage.get("completion-text-tokens"))
    model = None
    if isinstance(row.get("displayExtras"), dict):
        model = row["displayExtras"].get("model")
    if input_tokens + cached_input_tokens + output_tokens <= 0:
        if _token_count(row.get("totalTokens")):
            diagnostics["billingSkippedRows"] = diagnostics.get("billingSkippedRows", 0) + 1
        return None
    if not isinstance(model, str) or not model.strip():
        diagnostics["billingSkippedRows"] = diagnostics.get("billingSkippedRows", 0) + 1
        return None
    parsed = _parse_time_ms(row.get("eventTime"))
    item_id = row.get("billingItemId")
    if not parsed or not isinstance(item_id, str) or not item_id:
        raise _invalid_billing_page()
    ms, _ = parsed
    return _entry(model.strip(), ms, input_tokens, output_tokens, cached_input_tokens), item_id


def _entry_key(entry: dict) -> tuple:
    return (
        entry.get("requested_at"), entry.get("model"),
        entry.get("input_tokens"), entry.get("output_tokens"),
        entry.get("cached_input_tokens"), entry.get("reasoning_output_tokens"),
    )


def _dedupe_entry_groups(groups: list[list[dict]]) -> list[dict]:
    """Union entries from range requests, keeping the max multiplicity per row.

    Identical rows inside one response stay distinct (content ordinal assigns
    them separate ids).  A row returned twice because two responses overlap
    (fixtures or a misbehaving server) is one physical row, and rows with the
    same timestamp always belong to the same 7-day window, so the maximum
    count across responses is the correct multiplicity.
    """
    max_counts: dict[tuple, int] = {}
    group_counts = []
    for group in groups:
        counts: dict[tuple, int] = {}
        for entry in group:
            key = _entry_key(entry)
            counts[key] = counts.get(key, 0) + 1
        group_counts.append(counts)
        for key, count in counts.items():
            if count > max_counts.get(key, 0):
                max_counts[key] = count
    emitted: dict[tuple, int] = {}
    result = []
    for group in groups:
        for entry in group:
            key = _entry_key(entry)
            if emitted.get(key, 0) < max_counts.get(key, 0):
                emitted[key] = emitted.get(key, 0) + 1
                result.append(entry)
    return result


def _decode_error_warning(exc: BaseException, timeout_ms: int) -> str:
    return _warning(_network_warning(exc, timeout_ms))
