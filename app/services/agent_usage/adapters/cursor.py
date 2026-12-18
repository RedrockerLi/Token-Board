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

import copy
import json
import logging
import math
import os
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
)
from ..ir import ParseBatch, UsageSource
from .record_identity import assign_ordinals
from . import cursor_support as _support

log = logging.getLogger(__name__)

decode_token_value = _support.decode_token_value
resolve_cursor_fetch_timeout = _support.resolve_cursor_fetch_timeout
_token = _support._token
_round_half_hour = _support._round_half_hour
_iso_from_ms = _support._iso_from_ms
_Skip = _support._Skip
_AuthRejected = _support._AuthRejected
_SessionRejected = _support._SessionRejected

KIND = "cursor"
LABEL = "Cursor"
DEFAULT_PATH = Path.home() / ".config" / "Cursor" / "User" / "globalStorage" / "state.vscdb"
# Cursor usage is fetched from the cloud.  The local auth database's mtime is
# not a reliable indication that the remote export changed.
ALWAYS_SCAN = True

SESSION_COOKIE = _support.SESSION_COOKIE
CSV_PATH = "/api/dashboard/export-usage-events-csv"
EVENTS_PATH = "/api/dashboard/get-filtered-usage-events"
BILLING_PATH = "/api/dashboard/v2/query-billing-items"

HOUR_MS = 60 * 60 * 1000
DAY_MS = 24 * HOUR_MS
HALF_HOUR_MS = _support.HALF_HOUR_MS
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


def _now_ms() -> int:
    return int(time.time() * 1000)


def _fetch_csv_attempt(auth_headers: dict, start_ms: int, end_ms: int,
                       timeout_ms: int) -> dict:
    query = urlencode({
        "startDate": str(int(start_ms)),
        "endDate": str(int(end_ms)),
        "strategy": "tokens",
    })
    url = f"{_support._base_url()}{CSV_PATH}?{query}"
    headers = {**_support._base_headers("text/csv,*/*;q=0.8"), **auth_headers}
    request = Request(url, headers=headers)
    try:
        with urlopen(request, timeout=timeout_ms / 1000) as response:
            text = response.read().decode("utf-8", errors="replace")
        return _support._entries_from_csv(text)
    except HTTPError as exc:
        if exc.code in (401, 403):
            raise _AuthRejected(
                f"{exc.code} {getattr(exc, 'reason', '')}".strip())
        raise _Skip(_support._warning(_support._network_warning(exc, timeout_ms)))
    except (OSError, URLError, TimeoutError) as exc:
        raise _Skip(_support._warning(_support._network_warning(exc, timeout_ms)))


def _fetch_csv(token: str, start_ms: int, end_ms: int, timeout_ms: int) -> dict:
    failures = []
    for form, auth_headers in enumerate(_support._credential_attempts(token)):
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
    forms = _support._credential_attempts(token)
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
    url = f"{_support._base_url()}{EVENTS_PATH}"
    headers = {
        **_support._base_headers("application/json"),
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
            raise _Skip(_support._warning(f"Cursor usage request skipped (HTTP {exc.code})"))
        except (OSError, URLError, TimeoutError) as exc:
            raise _Skip(_support._warning(_support._network_warning(exc, timeout_ms)))
        try:
            payload = json.loads(text)
        except (ValueError, json.JSONDecodeError):
            raise _Skip("cursor: Cursor usage request skipped (dashboard returned invalid JSON; the API may have changed).")

        page_events = payload.get("usageEventsDisplay") if isinstance(payload, dict) else None
        if not isinstance(page_events, list):
            if isinstance(payload, dict) and not payload:
                total = 0
                break
            reported = _support._token_count(payload.get("totalUsageEventsCount")) if isinstance(payload, dict) else 0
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
    for auth_headers in _support._credential_attempts(token):
        try:
            return _fetch_event_pages(token, auth_headers, start_ms, end_ms, timeout_ms)
        except _AuthRejected as exc:
            failures.append(str(exc).removeprefix("auth rejected").strip() or "auth rejected")
            continue
    raise _SessionRejected(
        f"cursor: 会话凭据已被拒绝（{' ; '.join(failures)}），请在 Cursor 中重新登录后重试。"
    )


def _fetch_billing(token: str, start_ms: int, end_ms: int, timeout_ms: int,
                   diagnostics: dict) -> dict:
    if not _support._jwt_sub(token):
        raise _Skip("Cursor Billing V2 requires a session subject", billing_failure="no_subject")
    cookie = _support._session_cookie(token)
    if not cookie:
        raise _Skip("Cursor Billing V2 requires a session subject", billing_failure="no_subject")
    headers = {
        **_support._base_headers("application/json"),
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
        url = f"{_support._base_url()}{BILLING_PATH}?{urlencode(params)}"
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
                _support._warning(f"Cursor usage request skipped (HTTP {exc.code})"),
                billing_failure=failure,
            )
        except (OSError, URLError, TimeoutError) as exc:
            raise _Skip(_support._warning(_support._network_warning(exc, timeout_ms)), billing_failure="network")
        try:
            payload = json.loads(text)
        except (ValueError, json.JSONDecodeError):
            raise _support._invalid_billing_page()

        if not isinstance(payload, dict):
            raise _support._invalid_billing_page()
        data = payload.get("data")
        pagination = payload.get("pagination")
        availability = payload.get("availability")
        if (not isinstance(data, list) or not isinstance(pagination, dict)
                or isinstance(pagination, list)
                or (availability is not None and availability != "available")):
            raise _support._invalid_billing_page()

        for row in data:
            result = _support._billing_entry(row, diagnostics)
            if result is None:
                continue
            entry, item_id = result
            ms = entry["_ms"]
            if ms < start_ms or ms > end_ms or item_id in seen_ids:
                continue
            seen_ids.add(item_id)
            entries.append(entry)
            latest_ms = _support._later_ms(latest_ms, ms)

        next_cursor = pagination.get("nextCursor")
        if next_cursor is None or next_cursor == "":
            return {"entries": entries, "latest_ms": latest_ms, "latest_token_ms": latest_ms}
        if not isinstance(next_cursor, str) or next_cursor in cursors:
            raise _support._invalid_billing_page()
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
    before = _support._parse_iso_ms(value.get("before"))
    until = _support._parse_iso_ms(value.get("until"))
    if before is None or until is None:
        return None
    return {"before": before, "until": until}


def _range_to_state(rng: dict | None) -> dict | None:
    if not rng:
        return None
    return {"before": _iso_from_ms(rng["before"]), "until": _iso_from_ms(rng["until"])}


def plan_backfill(previous_info: dict | None, now_ms: int, recent_start_ms: int) -> dict | None:
    synced_at = _support._parse_iso_ms((previous_info or {}).get("syncedAt"))
    current = _range_from_state((previous_info or {}).get("backfill"))
    if synced_at is None:
        return {"before": recent_start_ms, "until": BACKFILL_FLOOR}
    if now_ms - synced_at > GAP_LIMIT_MS:
        gap_until = _support._window_of(synced_at - DAY_MS)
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
            if _support._window_of(entry["_ms"]) > _support._window_of(boundary_ms)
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
            if (event_ms := _support._event_time_ms(event)) is not None
            and _support._window_of(event_ms) > _support._window_of(boundary_ms)
        ]
        result = _support._entries_from_events(newer)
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
            latest_ms = _support._later_ms(latest_ms, extra.get("latest_ms"))
            latest_token_ms = _support._later_ms(latest_token_ms, extra.get("latest_token_ms"))
            events += int(extra.get("events") or 0)
            probed_through = _support._parse_iso_ms(fallback_latest_at)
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
            if _support._window_of(entry["_ms"]) >= recent_start_ms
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
    previous_latest = _support._parse_iso_ms(prev.get("latestTokenAt") or prev.get("latestEventAt"))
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
            "entries": [], "events": 0, "warnings": [_support._warning(str(exc))],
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
            if (event_ms := _support._event_time_ms(event)) is not None and event_ms > previous_latest
        ]
    else:
        candidate_events = all_events
    fallback = _support._entries_from_events(candidate_events)
    new_windows = {_support._window_of(entry["_ms"]) for entry in fallback["entries"]}
    if has_previous_latest:
        window_events = [
            event for event in all_events
            if (event_ms := _support._event_time_ms(event)) is not None
            and _support._window_of(event_ms) in new_windows
        ]
        window_entries = _support._entries_from_events(window_events)["entries"]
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
    entries = _support._entries_from_events(page["events"])["entries"]
    seen = {_support._window_of(entry["_ms"]) for entry in already_read}
    return [
        entry for entry in entries
        if start_ms <= _support._window_of(entry["_ms"]) < before_ms
        and _support._window_of(entry["_ms"]) not in seen
    ]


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

    account = _support._cursor_account_label(_support._jwt_sub(token))
    now_ms = _now_ms()
    recent_start = _support._window_of(now_ms - RECENT_MS)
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
            last_check = _support._parse_iso_ms((billing_csv_checks.get(account) or {}).get("at"))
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
        latest_ms = _support._later_ms(fallback.get("latest_ms"), csv_latest)
        latest_token_ms = _support._later_ms(fallback.get("latest_token_ms"), csv_latest_token)
        events_count += int(fallback.get("events") or 0)
        token_events += len(entries)
        warnings.extend(fallback.get("warnings") or ())
        if pinned and billing is None:
            synced_at_ms = _support._parse_iso_ms(prev.get("syncedAt")) or now_ms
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
                        token, start_ms, before_ms, fallback_groups and _support._dedupe_entry_groups(fallback_groups) or [], timeout_ms,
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
                    if start_ms <= _support._window_of(entry["_ms"]) < before_ms
                ]
                if in_block:
                    primary_groups.append(in_block)
                latest_ms = _support._later_ms(latest_ms, block.get("latest_ms"))
                latest_token_ms = _support._later_ms(latest_token_ms, block.get("latest_token_ms"))
                events_count += len(in_block)
                token_events += len(in_block)
            else:
                in_block = [
                    entry for entry in block.get("entries") or ()
                    if start_ms <= _support._window_of(entry["_ms"]) < before_ms
                ]
                if in_block:
                    primary_groups.append(in_block)
                latest_ms = _support._later_ms(latest_ms, block.get("latest_ms"))
                latest_token_ms = _support._later_ms(latest_token_ms, block.get("latest_token_ms"))
                events_count += int(block.get("events") or 0)
                token_events += len(block.get("entries") or ())
            range_item["before"] = start_ms
            if start_ms == range_item["until"]:
                history.pop(0)

    primary_entries = _support._dedupe_entry_groups(primary_groups)
    fallback_entries = _support._dedupe_entry_groups(fallback_groups)
    primary_windows = {_support._window_of(entry["_ms"]) for entry in primary_entries}
    extra_entries = [
        entry for entry in fallback_entries
        if _support._window_of(entry["_ms"]) not in primary_windows
    ]
    combined = _support._dedupe_entry_groups([primary_entries, extra_entries]) if extra_entries else primary_entries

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

    state_latest = _support._later_ms(latest_ms, _support._parse_iso_ms(prev.get("latestEventAt")))
    state_latest_token = _support._later_ms(latest_token_ms, _support._parse_iso_ms(prev.get("latestTokenAt")))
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
