"""Cursor cloud usage adapter.

Cursor keeps only an auth token locally; the usage rows are obtained from its
dashboard export.  This adapter intentionally uses stdlib HTTP so the Python
dashboard has no extra dependency.  The flow mirrors the reference parser:

* the token is read as ``hex(value)`` so UTF-16LE BLOBs survive intact;
* a ``cursor-safe-storage:`` token pauses Cursor without any request;
* CSV exports are read in a rolling recent window plus weekly history blocks;
* an empty/unusable CSV falls back to the dashboard events endpoint, and a
  unified subscription account uses the Billing V2 endpoint.
"""

from __future__ import annotations

import base64
import copy
import csv
import errno as errno_codes
import io
import json
import logging
import math
import os
import socket
import sqlite3
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from ..common import (
    batch,
    config_value,
    make_event,
    source,
    sqlite_rows_snapshot,
)
from ..ir import ParseBatch, UsageSource
from .record_identity import assign_ordinals

log = logging.getLogger(__name__)

KIND = "cursor"
LABEL = "Cursor"
DEFAULT_PATH = Path.home() / ".config" / "Cursor" / "User" / "globalStorage" / "state.vscdb"
# Cursor usage is fetched from the cloud.  The local auth database's mtime is
# not a reliable indication that the remote export changed.
ALWAYS_SCAN = True

SESSION_COOKIE = "WorkosCursorSessionToken"
CSV_PATH = "/api/dashboard/export-usage-events-csv"
EVENTS_PATH = "/api/dashboard/get-filtered-usage-events"
BILLING_PATH = "/api/dashboard/v2/query-billing-items"

HOUR_MS = 60 * 60 * 1000
DAY_MS = 24 * HOUR_MS
HALF_HOUR_MS = 30 * 60 * 1000
PAGE_SIZE = 1000
MAX_PAGES = 200

# Rolling recent window: the export is computed over the requested date range
# (milliseconds, both ends inclusive), so every sync only reads the last 7 days
# and history is filled in weekly blocks.
RECENT_MS = 7 * DAY_MS
GAP_LIMIT_MS = 6 * DAY_MS
BACKFILL_BLOCK_MS = 7 * DAY_MS
BACKFILL_FLOOR = int(datetime(2024, 1, 1, tzinfo=timezone.utc).timestamp() * 1000)
BILLING_FLOOR = int(datetime(2026, 10, 1, tzinfo=timezone.utc).timestamp() * 1000)
BILLING_MIN_AGE_MS = 2 * HOUR_MS
# No new history block starts once Cursor has spent this long in one sync.
BACKFILL_BUDGET_MS = 40_000

ENCRYPTED_TOKEN_PREFIX = "cursor-safe-storage:"
ENCRYPTED_TOKEN_WARNING = (
    "cursor: 新版 Cursor 已加密保存登录凭证（cursor-safe-storage），"
    "Cursor 用量暂停同步，其他工具照常同步；请在 Cursor 中重新登录后再试。"
)


def _db(software: dict) -> Path:
    configured = config_value(software, "data_root", "path") or os.environ.get("CURSOR_STATE_DB_PATH")
    if configured:
        return Path(configured).expanduser()
    config_dir = os.environ.get("CURSOR_CONFIG_DIR", "").strip()
    if config_dir:
        candidates = []
        for raw in config_dir.split(","):
            value = Path(raw.strip()).expanduser()
            candidates.append(value if value.suffix == ".vscdb" else value / "User" / "globalStorage" / "state.vscdb")
        return next((value for value in candidates if value.is_file()), candidates[0])
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "Cursor" / "User" / "globalStorage" / "state.vscdb"
    if sys.platform == "win32":
        return Path(os.environ.get("APPDATA", Path.home() / "AppData" / "Roaming")) / "Cursor" / "User" / "globalStorage" / "state.vscdb"
    return Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "Cursor" / "User" / "globalStorage" / "state.vscdb"


def discover(software: dict, stop_event=None) -> list[UsageSource]:
    path = _db(software)
    return [source(path)] if path.is_file() else []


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


# Cursor computes the export over the requested range. Large accounts can take
# over a minute; the reference parser raised its default to 120s so a timeout
# is not mistaken for an empty usage snapshot.
DEFAULT_FETCH_TIMEOUT_MS = 120_000
MAX_FETCH_TIMEOUT_MS = 2_147_483_647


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


def _base_url() -> str:
    return os.environ.get("CURSOR_WEB_BASE_URL", "https://cursor.com").strip().rstrip("/") or "https://cursor.com"


def _base_headers(accept: str) -> dict[str, str]:
    return {
        "Accept": accept,
        "Origin": "https://cursor.com",
        "Referer": "https://cursor.com/dashboard?tab=usage",
        "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36",
    }


def _warning(message: str) -> str:
    text = str(message)
    return text if text.startswith("cursor: ") else f"cursor: {text}"


def _now_ms() -> int:
    return int(time.time() * 1000)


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
        "kind": KIND,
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


def _fetch_csv_attempt(auth_headers: dict, start_ms: int, end_ms: int,
                       timeout_ms: int) -> dict:
    query = urlencode({
        "startDate": str(int(start_ms)),
        "endDate": str(int(end_ms)),
        "strategy": "tokens",
    })
    url = f"{_base_url()}{CSV_PATH}?{query}"
    headers = {**_base_headers("text/csv,*/*;q=0.8"), **auth_headers}
    request = Request(url, headers=headers)
    try:
        with urlopen(request, timeout=timeout_ms / 1000) as response:
            text = response.read().decode("utf-8", errors="replace")
        return _entries_from_csv(text)
    except HTTPError as exc:
        if exc.code in (401, 403):
            raise _AuthRejected(
                f"{exc.code} {getattr(exc, 'reason', '')}".strip())
        raise _Skip(_warning(_network_warning(exc, timeout_ms)))
    except (OSError, URLError, TimeoutError) as exc:
        raise _Skip(_warning(_network_warning(exc, timeout_ms)))


def _fetch_csv(token: str, start_ms: int, end_ms: int, timeout_ms: int) -> dict:
    failures = []
    for form, auth_headers in enumerate(_credential_attempts(token)):
        try:
            result = _fetch_csv_attempt(auth_headers, start_ms, end_ms, timeout_ms)
            result["form"] = form
            return result
        except _AuthRejected as exc:
            failures.append(str(exc) or "auth rejected")
    detail = "; ".join(value for value in failures if value)
    message = "cursor: 会话凭据已被拒绝，请在 Cursor 中重新登录后重试。"
    if detail:
        message = f"cursor: 会话凭据已被拒绝（{detail}），请在 Cursor 中重新登录后重试。"
    raise _SessionRejected(message)


def _probe_csv(token: str, start_ms: int, end_ms: int, timeout_ms: int,
               check: dict) -> dict | None:
    """Daily probe with the credential form that last returned a CSV header.

    Only one attempt is sent.  A rejected form rotates the saved index for the
    next day's check; network/server failures keep the index and leave the
    usable Billing V2 data untouched.
    """
    forms = _credential_attempts(token)
    form = int(check.get("form") or 0)
    if not 0 <= form < len(forms):
        form = 0
    try:
        result = _fetch_csv_attempt(forms[form], start_ms, end_ms, timeout_ms)
        result["form"] = form
        return result
    except _AuthRejected:
        check["form"] = (form + 1) % len(forms)
        return None
    except _Skip:
        return None


def _fetch_event_pages(token: str, auth_headers: dict, start_ms: int, end_ms: int,
                       timeout_ms: int) -> dict:
    url = f"{_base_url()}{EVENTS_PATH}"
    headers = {
        **_base_headers("application/json"),
        "Content-Type": "application/json",
        **auth_headers,
    }
    events = []
    seen = set()
    total = None
    raw_count = 0
    for page in range(1, MAX_PAGES + 1):
        body = json.dumps({
            "page": page,
            "pageSize": PAGE_SIZE,
            "startDate": str(int(start_ms)),
            "endDate": str(int(end_ms)),
        })
        request = Request(url, data=body.encode("utf-8"), headers=headers, method="POST")
        try:
            with urlopen(request, timeout=timeout_ms / 1000) as response:
                text = response.read().decode("utf-8", errors="replace")
        except HTTPError as exc:
            if exc.code in (401, 403):
                raise _AuthRejected(f"auth rejected ({exc.code} {getattr(exc, 'reason', '')})".strip())
            raise _Skip(_warning(f"Cursor usage request skipped (HTTP {exc.code})"))
        except (OSError, URLError, TimeoutError) as exc:
            raise _Skip(_warning(_network_warning(exc, timeout_ms)))
        try:
            payload = json.loads(text)
        except (ValueError, json.JSONDecodeError):
            raise _Skip("cursor: Cursor usage request skipped (dashboard returned invalid JSON; the API may have changed).")

        page_events = payload.get("usageEventsDisplay") if isinstance(payload, dict) else None
        if not isinstance(page_events, list):
            if isinstance(payload, dict) and not payload:
                total = 0
                break
            reported = _token_count(payload.get("totalUsageEventsCount")) if isinstance(payload, dict) else 0
            if isinstance(payload, dict) and reported == 0 and "totalUsageEventsCount" in payload:
                total = 0
                break
            keys = ", ".join(str(key) for key in list(payload.keys())[:8]) if isinstance(payload, dict) else type(payload).__name__
            raise _Skip(
                "cursor: Cursor usage request skipped (dashboard response has no usageEventsDisplay; "
                f"the API may have changed). Keys: {keys}"
            )

        reported_total = payload.get("totalUsageEventsCount")
        if reported_total is not None:
            try:
                numeric_total = float(str(reported_total).replace(",", "").strip())
            except (TypeError, ValueError, OverflowError):
                numeric_total = None
            if numeric_total is not None and math.isfinite(numeric_total) and numeric_total >= 0:
                total = int(round(numeric_total))

        raw_count += len(page_events)
        for event in page_events:
            if isinstance(event, dict) and isinstance(event.get("usageEventId"), str) and event.get("usageEventId"):
                key = ("id", event["usageEventId"])
            else:
                try:
                    key = ("raw", json.dumps(
                        [event.get("timestamp") if isinstance(event, dict) else None,
                         event.get("model") if isinstance(event, dict) else None,
                         event.get("tokenUsage") if isinstance(event, dict) else None],
                        sort_keys=True, separators=(",", ":"), default=str,
                    ))
                except (TypeError, ValueError):
                    key = ("raw", repr(event))
            if key in seen:
                continue
            seen.add(key)
            events.append(event)

        if len(page_events) < PAGE_SIZE:
            break
        if total is not None and raw_count >= total:
            break
        if page == MAX_PAGES:
            raise _Skip(
                f"cursor: Cursor usage request skipped (more than {MAX_PAGES * PAGE_SIZE} events; history left unchanged)."
            )
    if total is not None and raw_count < total:
        raise _Skip(
            f"cursor: Cursor usage request skipped (received {raw_count} of {total} events; history left unchanged)."
        )
    return {"events": events, "total": total if total is not None else len(events)}


def _fetch_events(token: str, start_ms: int, end_ms: int, timeout_ms: int) -> dict:
    failures = []
    for auth_headers in _credential_attempts(token):
        try:
            return _fetch_event_pages(token, auth_headers, start_ms, end_ms, timeout_ms)
        except _AuthRejected as exc:
            failures.append(str(exc).removeprefix("auth rejected").strip() or "auth rejected")
            continue
    raise _SessionRejected(
        f"cursor: 会话凭据已被拒绝（{' ; '.join(failures)}），请在 Cursor 中重新登录后重试。"
    )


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


def _fetch_billing(token: str, start_ms: int, end_ms: int, timeout_ms: int,
                   diagnostics: dict) -> dict:
    if not _jwt_sub(token):
        raise _Skip("Cursor Billing V2 requires a session subject", billing_failure="no_subject")
    cookie = _session_cookie(token)
    if not cookie:
        raise _Skip("Cursor Billing V2 requires a session subject", billing_failure="no_subject")
    headers = {
        **_base_headers("application/json"),
        "Cookie": cookie,
        "x-cursor-dashboard-surface": "v2",
    }
    base_params = [
        ("scope", "user"),
        ("product", "cursor"),
        ("pageSize", "500"),
        ("startTime", _iso_from_ms(start_ms)),
        ("endTime", _iso_from_ms(end_ms)),
    ]
    seen_ids = set()
    cursors = set()
    entries = []
    latest_ms = None
    cursor_value = None
    for page in range(0, MAX_PAGES):
        params = list(base_params)
        if cursor_value is not None:
            params.append(("cursor", cursor_value))
        url = f"{_base_url()}{BILLING_PATH}?{urlencode(params)}"
        request = Request(url, headers=headers)
        try:
            with urlopen(request, timeout=timeout_ms / 1000) as response:
                text = response.read().decode("utf-8", errors="replace")
        except HTTPError as exc:
            failure = f"http_{exc.code}"
            if exc.code in (401, 403):
                raise _SessionRejected(
                    f"cursor: 会话凭据已被拒绝（{exc.code}），请在 Cursor 中重新登录后重试。",
                    billing_failure=failure,
                )
            raise _Skip(
                _warning(f"Cursor usage request skipped (HTTP {exc.code})"),
                billing_failure=failure,
            )
        except (OSError, URLError, TimeoutError) as exc:
            raise _Skip(_warning(_network_warning(exc, timeout_ms)), billing_failure="network")
        try:
            payload = json.loads(text)
        except (ValueError, json.JSONDecodeError):
            raise _invalid_billing_page()

        if not isinstance(payload, dict):
            raise _invalid_billing_page()
        data = payload.get("data")
        pagination = payload.get("pagination")
        availability = payload.get("availability")
        if (not isinstance(data, list) or not isinstance(pagination, dict)
                or isinstance(pagination, list)
                or (availability is not None and availability != "available")):
            raise _invalid_billing_page()

        for row in data:
            result = _billing_entry(row, diagnostics)
            if result is None:
                continue
            entry, item_id = result
            ms = entry["_ms"]
            if ms < start_ms or ms > end_ms or item_id in seen_ids:
                continue
            seen_ids.add(item_id)
            entries.append(entry)
            latest_ms = _later_ms(latest_ms, ms)

        next_cursor = pagination.get("nextCursor")
        if next_cursor is None or next_cursor == "":
            return {"entries": entries, "latest_ms": latest_ms, "latest_token_ms": latest_ms}
        if not isinstance(next_cursor, str) or next_cursor in cursors:
            raise _invalid_billing_page()
        cursors.add(next_cursor)
        cursor_value = next_cursor
    raise _Skip(
        "cursor: Cursor usage request skipped (Billing V2 pagination limit).",
        billing_failure="pagination_limit",
    )


def _probe_billing(token: str, start_ms: int, end_ms: int, timeout_ms: int,
                   diagnostics: dict) -> dict | None:
    try:
        return _fetch_billing(token, start_ms, end_ms, timeout_ms, diagnostics)
    except (_Skip, _SessionRejected) as exc:
        diagnostics["billingFailure"] = getattr(exc, "billing_failure", None) or "invalid_page"
        if isinstance(exc, _SessionRejected):
            diagnostics["rejection"] = exc
        return None


# ---------------------------------------------------------------------------
# Sync progress between import passes (in-process equivalent of parserMeta)
# ---------------------------------------------------------------------------

_STATE_LOCK = threading.Lock()
_PROGRESS: dict[str, dict] = {}


def reset_state() -> None:
    """Forget the in-process Cursor sync progress (tests / manual resets)."""
    with _STATE_LOCK:
        _PROGRESS.clear()


def _load_state(key: str) -> dict:
    with _STATE_LOCK:
        return copy.deepcopy(_PROGRESS.get(key) or {})


def _save_state(key: str, info: dict) -> None:
    with _STATE_LOCK:
        _PROGRESS[key] = copy.deepcopy(info)


def _range_from_state(value) -> dict | None:
    if not isinstance(value, dict):
        return None
    before = _parse_iso_ms(value.get("before"))
    until = _parse_iso_ms(value.get("until"))
    if before is None or until is None:
        return None
    return {"before": before, "until": until}


def _range_to_state(rng: dict | None) -> dict | None:
    if not rng:
        return None
    return {"before": _iso_from_ms(rng["before"]), "until": _iso_from_ms(rng["until"])}


def plan_backfill(previous_info: dict | None, now_ms: int, recent_start_ms: int) -> dict | None:
    synced_at = _parse_iso_ms((previous_info or {}).get("syncedAt"))
    current = _range_from_state((previous_info or {}).get("backfill"))
    if synced_at is None:
        return {"before": recent_start_ms, "until": BACKFILL_FLOOR}
    if now_ms - synced_at > GAP_LIMIT_MS:
        gap_until = _window_of(synced_at - DAY_MS)
        return {
            "before": recent_start_ms,
            "until": min(current["until"], gap_until) if current else gap_until,
        }
    return current


def _history_ranges(prev: dict, now_ms: int, recent_start_ms: int, use_billing: bool,
                    first_selection: bool) -> list[dict]:
    planned = plan_backfill(prev, now_ms, recent_start_ms)
    saved_csv = _range_from_state(prev.get("csvBackfill"))

    def pending(rng: dict | None) -> bool:
        return bool(rng and rng["before"] > rng["until"])

    if not use_billing:
        return [rng for rng in (planned, saved_csv) if pending(rng)]
    if first_selection:
        billing = {"before": recent_start_ms, "until": BILLING_FLOOR}
    else:
        billing = (
            {"before": planned["before"], "until": max(BILLING_FLOOR, planned["until"])}
            if planned else None
        )
    older = saved_csv or (
        {"before": min(BILLING_FLOOR, planned["before"]), "until": planned["until"]}
        if planned else None
    )
    return [rng for rng in (billing, older) if pending(rng)]


def _probe_csv_gap(token: str, boundary_ms: int, now_ms: int, timeout_ms: int,
                   diagnostics: dict, recent_billing: dict | None) -> dict | None:
    billing = recent_billing
    if billing is None and not diagnostics.get("billingFailure"):
        billing = _probe_billing(token, boundary_ms, now_ms, timeout_ms, diagnostics)
    if billing and billing.get("entries"):
        entries = [
            entry for entry in billing["entries"]
            if _window_of(entry["_ms"]) > _window_of(boundary_ms)
        ]
        if entries:
            latest = max(entry["_ms"] for entry in entries)
            return {
                "entries": entries, "events": len(entries),
                "latest_ms": latest, "latest_token_ms": latest,
                "token_event_count": len(entries), "source": "billing-v2",
            }
    try:
        page = _fetch_events(token, max(0, boundary_ms - HOUR_MS), now_ms, timeout_ms)
        newer = [
            event for event in page["events"]
            if (event_ms := _event_time_ms(event)) is not None
            and _window_of(event_ms) > _window_of(boundary_ms)
        ]
        result = _entries_from_events(newer)
        return {
            "entries": result["entries"], "events": len(newer),
            "latest_ms": result["latest_ms"], "latest_token_ms": result["latest_token_ms"],
            "token_event_count": result["token_event_count"], "source": "events",
        }
    except (_Skip, _SessionRejected):
        return None


def _recent_from_csv(csv_result: dict, token: str, prev: dict, recent_start_ms: int,
                     now_ms: int, timeout_ms: int, diagnostics: dict,
                     recent_billing: dict | None) -> dict:
    entries = list(csv_result.get("entries") or ())
    latest_ms = csv_result.get("latest_ms")
    latest_token_ms = csv_result.get("latest_token_ms")
    if latest_token_ms is None:
        latest_token_ms = latest_ms
    events = int(csv_result.get("events") or 0)
    fallback_latest_at = prev.get("fallbackLatestAt")
    warnings = []
    gap_groups = []
    gap = None

    boundary_ms = latest_token_ms
    if boundary_ms is not None and DAY_MS < now_ms - boundary_ms <= 7 * DAY_MS:
        extra = _probe_csv_gap(token, boundary_ms, now_ms, timeout_ms, diagnostics, recent_billing)
        if extra and extra.get("entries"):
            gap = extra
            gap_groups.append(list(extra["entries"]))
            latest_ms = _later_ms(latest_ms, extra.get("latest_ms"))
            latest_token_ms = _later_ms(latest_token_ms, extra.get("latest_token_ms"))
            events += int(extra.get("events") or 0)
            probed_through = _parse_iso_ms(fallback_latest_at)
            if probed_through is None or (
                    latest_token_ms is not None and probed_through < latest_token_ms):
                if extra["source"] == "billing-v2":
                    detail = f"Billing V2 补回 {len(extra['entries'])} 个更新的 token 事件。"
                else:
                    detail = (
                        f"已从仪表盘事件接口补回 {extra.get('token_event_count', len(extra['entries']))} "
                        "个更新的 token 事件；这些事件的模型名可能不完整（不影响 token 总量）。"
                    )
                warnings.append(
                    f"cursor: CSV 最新 token 事件停在 {_iso_from_ms(boundary_ms)}，{detail}"
                )
                fallback_latest_at = _iso_from_ms(latest_token_ms) if latest_token_ms is not None else None

    return {
        "entries": [
            entry for entry in entries
            if _window_of(entry["_ms"]) >= recent_start_ms
        ],
        "gap_groups": gap_groups,
        "latest_ms": latest_ms,
        "latest_token_ms": latest_token_ms,
        "events": events,
        "token_event_count": len(entries) + sum(len(group) for group in gap_groups),
        "fallback_latest_at": fallback_latest_at,
        "warnings": warnings,
        "gap": gap,
    }


def _events_fallback(token: str, csv_result: dict | None, prev: dict, now_ms: int,
                     timeout_ms: int, csv_confirmed: bool) -> dict:
    previous_latest = _parse_iso_ms(prev.get("latestTokenAt") or prev.get("latestEventAt"))
    has_previous_latest = previous_latest is not None
    fallback_start = (
        max(0, previous_latest - 2 * HOUR_MS)
        if has_previous_latest else now_ms - 7 * DAY_MS
    )
    idle = csv_result is None or bool(csv_result.get("empty"))
    reason = (
        f"CSV 导出不可用（{csv_result.get('unusable')}）"
        if csv_result is not None else "Billing V2 本次未读到用量"
    )

    try:
        events = _fetch_events(token, fallback_start, now_ms, timeout_ms)
    except _SessionRejected as exc:
        if csv_confirmed:
            return {
                "entries": [], "events": 0, "warnings": [],
                "latest_ms": None, "latest_token_ms": None, "token_event_count": 0,
            }
        return {
            "entries": [], "events": 0, "warnings": [_warning(str(exc))],
            "latest_ms": None, "latest_token_ms": None, "token_event_count": 0,
        }
    except _Skip as exc:
        message = str(exc)
        if message.startswith("cursor: "):
            message = message[len("cursor: "):]
        return {
            "entries": [], "events": 0,
            "warnings": [f"cursor: {reason}；事件接口也失败：{message}"],
            "latest_ms": None, "latest_token_ms": None, "token_event_count": 0,
        }

    all_events = events.get("events") or []
    if has_previous_latest:
        candidate_events = [
            event for event in all_events
            if (event_ms := _event_time_ms(event)) is not None and event_ms > previous_latest
        ]
    else:
        candidate_events = all_events
    fallback = _entries_from_events(candidate_events)
    new_windows = {_window_of(entry["_ms"]) for entry in fallback["entries"]}
    if has_previous_latest:
        window_events = [
            event for event in all_events
            if (event_ms := _event_time_ms(event)) is not None
            and _window_of(event_ms) in new_windows
        ]
        window_entries = _entries_from_events(window_events)["entries"]
    else:
        window_entries = fallback["entries"]
    window_label = (
        f"{_iso_from_ms(previous_latest)} 之后" if has_previous_latest else "最近 7 天"
    )

    warnings = []
    if fallback["token_event_count"] > 0:
        warnings.append(
            f"cursor: {reason}，已从仪表盘事件接口补回{window_label}的 "
            f"{fallback['token_event_count']} 个 token 事件；"
            "这些事件的模型名可能显示为 default（不影响 token 总量）。"
        )
    elif not idle:
        warnings.append(
            f"cursor: {reason}，Billing V2 和事件接口在{window_label}也没有读到 token 用量。本次保留历史。"
        )
    return {
        "entries": window_entries,
        "events": len(candidate_events),
        "warnings": warnings,
        "latest_ms": fallback["latest_ms"],
        "latest_token_ms": fallback["latest_token_ms"],
        "token_event_count": fallback["token_event_count"],
    }


def _history_from_events(token: str, start_ms: int, before_ms: int,
                         already_read: list[dict], timeout_ms: int) -> list[dict]:
    try:
        page = _fetch_events(token, start_ms, before_ms - 1, timeout_ms)
    except (_Skip, _SessionRejected):
        return []
    entries = _entries_from_events(page["events"])["entries"]
    seen = {_window_of(entry["_ms"]) for entry in already_read}
    return [
        entry for entry in entries
        if start_ms <= _window_of(entry["_ms"]) < before_ms
        and _window_of(entry["_ms"]) not in seen
    ]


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


def parse(item: UsageSource, stop_event=None, **_) -> ParseBatch:
    try:
        token = _token(item.path)
    except (OSError, sqlite3.Error):
        return batch([], 0, skipped=True,
                     warnings=("cursor: 无法读取本地会话数据库，已跳过本次用量导入。",))
    if not token:
        return batch([], 0)
    if token.startswith(ENCRYPTED_TOKEN_PREFIX):
        return batch([], 0, skipped=True, warnings=(ENCRYPTED_TOKEN_WARNING,))

    account = _cursor_account_label(_jwt_sub(token))
    now_ms = _now_ms()
    recent_start = _window_of(now_ms - RECENT_MS)
    timeout_ms = resolve_cursor_fetch_timeout(
        os.environ.get("VIBE_USAGE_CURSOR_FETCH_TIMEOUT_MS")
    )
    state_key = item.state_key
    previous = _load_state(state_key)
    account_changed = bool(
        previous.get("account") and account and previous.get("account") != account
    )
    prev = {} if account_changed else previous

    billing_accounts = list(previous.get("billingAccounts") or [])
    billing_csv_checks = dict(previous.get("billingCsvChecks") or {})
    pinned = account is not None and account in billing_accounts
    diagnostics: dict = {"billingSkippedRows": 0}
    billing = None
    csv_result = None
    check = {
        "at": _iso_from_ms(now_ms),
        "form": int((billing_csv_checks.get(account) or {}).get("form") or 0),
    }

    if pinned:
        billing = _probe_billing(token, recent_start, now_ms, timeout_ms, diagnostics)
        if billing is not None:
            last_check = _parse_iso_ms((billing_csv_checks.get(account) or {}).get("at"))
            if last_check is None or now_ms - last_check >= DAY_MS:
                csv_result = _probe_csv(
                    token, recent_start, now_ms, timeout_ms, check)
                billing_csv_checks[account] = check
        else:
            try:
                csv_result = _fetch_csv(token, recent_start, now_ms, timeout_ms)
                check["form"] = int(csv_result.get("form") or 0)
            except _SessionRejected as exc:
                if diagnostics.get("rejection"):
                    return batch([], 0, skipped=True, warnings=(str(exc),))
            except _Skip as exc:
                if diagnostics.get("rejection"):
                    return batch([], 0, skipped=True, warnings=(str(exc),))
            billing_csv_checks[account] = check
    else:
        try:
            csv_result = _fetch_csv(token, recent_start, now_ms, timeout_ms)
            check["form"] = int(csv_result.get("form") or 0)
        except _SessionRejected as exc:
            return batch([], 0, skipped=True, warnings=(str(exc),))
        except _Skip as exc:
            return batch([], 0, skipped=True, warnings=(str(exc),))

    usable_csv = bool(csv_result and not csv_result.get("unusable"))
    csv_confirmed = bool(
        usable_csv or (csv_result and (csv_result.get("empty") or (csv_result.get("events") or 0) > 0))
    )
    if pinned and usable_csv:
        billing_accounts = [label for label in billing_accounts if label != account]
        billing_csv_checks.pop(account, None)
    if not pinned and not usable_csv:
        billing = _probe_billing(token, recent_start, now_ms, timeout_ms, diagnostics)
    if pinned and diagnostics.get("rejection") and not csv_confirmed:
        reason = csv_result.get("unusable") if csv_result else "未返回"
        return batch(
            [], 0, skipped=True,
            warnings=(f"cursor: CSV 导出不可用（{reason}），下次同步重试。",),
        )
    first_selection = bool(
        not pinned and csv_result is not None and csv_result.get("empty")
        and billing is not None
        and any(entry["_ms"] <= now_ms - BILLING_MIN_AGE_MS for entry in billing.get("entries") or ())
    )
    if first_selection and account:
        if account not in billing_accounts:
            billing_accounts.append(account)
        billing_csv_checks[account] = check
    use_billing = account is not None and account in billing_accounts
    history = _history_ranges(prev, now_ms, recent_start, use_billing, first_selection)

    warnings: list[str] = []
    primary_groups: list[list[dict]] = []
    fallback_groups: list[list[dict]] = []
    latest_ms = None
    latest_token_ms = None
    fallback_latest_at = prev.get("fallbackLatestAt")
    events_count = 0
    token_events = 0
    synced_at_ms = now_ms
    used_fallback = False

    if billing is not None and not usable_csv and (use_billing or billing.get("entries")):
        entries = list(billing.get("entries") or ())
        primary_groups.append(entries)
        latest_ms = billing.get("latest_ms")
        latest_token_ms = billing.get("latest_token_ms")
        events_count += len(entries)
        token_events += len(entries)
    elif usable_csv:
        recent = _recent_from_csv(
            csv_result, token, prev, recent_start, now_ms, timeout_ms, diagnostics, billing,
        )
        entries = list(recent["entries"])
        if entries:
            primary_groups.append(entries)
        for group in recent["gap_groups"]:
            if group:
                primary_groups.append(group)
        latest_ms = recent.get("latest_ms")
        latest_token_ms = recent.get("latest_token_ms")
        fallback_latest_at = recent.get("fallback_latest_at", fallback_latest_at)
        events_count += int(recent.get("events") or 0)
        token_events += int(recent.get("token_event_count") or 0)
        warnings.extend(recent.get("warnings") or ())
    else:
        used_fallback = True
        fallback = _events_fallback(
            token, None if pinned else csv_result, prev, now_ms, timeout_ms, csv_confirmed,
        )
        entries = list(fallback.get("entries") or ())
        if entries:
            fallback_groups.append(entries)
        csv_latest = csv_result.get("latest_ms") if csv_result else None
        csv_latest_token = csv_result.get("latest_token_ms") if csv_result else None
        latest_ms = _later_ms(fallback.get("latest_ms"), csv_latest)
        latest_token_ms = _later_ms(fallback.get("latest_token_ms"), csv_latest_token)
        events_count += int(fallback.get("events") or 0)
        token_events += len(entries)
        warnings.extend(fallback.get("warnings") or ())
        if pinned and billing is None:
            synced_at_ms = _parse_iso_ms(prev.get("syncedAt")) or now_ms
            warnings.append("cursor: Billing V2 本次读取失败，已尝试仪表盘事件接口；下次重试 Billing V2。")

    if not (use_billing and billing is None):
        while history and (_now_ms() - now_ms) < BACKFILL_BUDGET_MS:
            range_item = history[0]
            before_ms = range_item["before"]
            billing_block = use_billing and before_ms > BILLING_FLOOR
            start_ms = max(range_item["until"], before_ms - BACKFILL_BLOCK_MS)
            block = None
            try:
                if billing_block:
                    block = _fetch_billing(token, start_ms, before_ms, timeout_ms, diagnostics)
                else:
                    block = _fetch_csv(token, start_ms, before_ms - 1, timeout_ms)
            except (_Skip, _SessionRejected) as exc:
                if billing_block:
                    diagnostics["billingFailure"] = getattr(exc, "billing_failure", None) or "invalid_page"
                if isinstance(exc, _SessionRejected):
                    label = "历史请求被拒绝"
                else:
                    label = str(exc)
                    if label.startswith("cursor: "):
                        label = label[len("cursor: "):]
                warnings.append(f"cursor: 历史补齐本次暂停，下次同步继续（{label}）")
                if billing_block:
                    missing = _history_from_events(
                        token, start_ms, before_ms, fallback_groups and _dedupe_entry_groups(fallback_groups) or [], timeout_ms,
                    )
                    if missing:
                        fallback_groups.append(missing)
                        events_count += len(missing)
                        token_events += len(missing)
                break
            if block.get("headerMismatch"):
                break
            if billing_block:
                in_block = [
                    entry for entry in block.get("entries") or ()
                    if start_ms <= _window_of(entry["_ms"]) < before_ms
                ]
                if in_block:
                    primary_groups.append(in_block)
                latest_ms = _later_ms(latest_ms, block.get("latest_ms"))
                latest_token_ms = _later_ms(latest_token_ms, block.get("latest_token_ms"))
                events_count += len(in_block)
                token_events += len(in_block)
            else:
                in_block = [
                    entry for entry in block.get("entries") or ()
                    if start_ms <= _window_of(entry["_ms"]) < before_ms
                ]
                if in_block:
                    primary_groups.append(in_block)
                latest_ms = _later_ms(latest_ms, block.get("latest_ms"))
                latest_token_ms = _later_ms(latest_token_ms, block.get("latest_token_ms"))
                events_count += int(block.get("events") or 0)
                token_events += len(block.get("entries") or ())
            range_item["before"] = start_ms
            if start_ms == range_item["until"]:
                history.pop(0)

    primary_entries = _dedupe_entry_groups(primary_groups)
    fallback_entries = _dedupe_entry_groups(fallback_groups)
    primary_windows = {_window_of(entry["_ms"]) for entry in primary_entries}
    extra_entries = [
        entry for entry in fallback_entries
        if _window_of(entry["_ms"]) not in primary_windows
    ]
    combined = _dedupe_entry_groups([primary_entries, extra_entries]) if extra_entries else primary_entries

    payloads = []
    for entry in combined:
        payload = {key: value for key, value in entry.items() if key != "_ms"}
        payload["source_key"] = item.state_key
        payloads.append(payload)
    events = []
    for payload, ordinal in zip(payloads, assign_ordinals(payloads)):
        if ordinal is None:
            continue
        event = make_event(**payload, ordinal=ordinal)
        if event:
            events.append(event)

    if diagnostics.get("billingSkippedRows"):
        warnings.append(
            f"cursor: Billing V2 跳过 {diagnostics['billingSkippedRows']} 条缺少模型名或 token 明细的用量记录。"
        )

    state_latest = _later_ms(latest_ms, _parse_iso_ms(prev.get("latestEventAt")))
    state_latest_token = _later_ms(latest_token_ms, _parse_iso_ms(prev.get("latestTokenAt")))
    info = {
        "account": account,
        "syncedAt": _iso_from_ms(synced_at_ms),
        "latestEventAt": _iso_from_ms(state_latest) if state_latest is not None else None,
        "latestTokenAt": _iso_from_ms(state_latest_token) if state_latest_token is not None else None,
        "fallbackLatestAt": fallback_latest_at,
        "backfill": _range_to_state(history[0]) if history else None,
        "csvBackfill": _range_to_state(history[1]) if len(history) > 1 else None,
        "billingAccounts": billing_accounts,
        "billingCsvChecks": billing_csv_checks,
    }
    _save_state(state_key, info)

    skipped = bool(used_fallback or warnings)
    return batch(events, events_count, skipped=skipped, warnings=tuple(warnings))
