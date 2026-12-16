"""Pending recurring-charge FX prewarming and settlement helpers.

Keeps ``app/db/proxy/billing.py`` concise while giving both proxy Plan and Agent
subscription paths one shared implementation for:
  * per-(currency, date) FX retry backoff for periodic background workers;
  * transaction-external FX prewarming for write paths and pending ledger rows;
  * transaction-internal read-only settlement of already-created pending rows
    whose period rolled over or whose live binding/software/key was removed.
"""

from __future__ import annotations

import sqlite3
import threading
import time
from collections.abc import Callable, Iterable
from datetime import datetime

from app.core.time import as_utc, billing_period, format_utc, utc_now
from app.db.proxy.common import _parse_iso_date
from app.services import fx
from app.services.billing_units import BillingUnitResolver

# Backoff ladder (seconds) for periodic workers when the FX provider fails or
# does not return an exact row for the requested date: 1m -> 5m -> 30m -> 6h.
_FX_RETRY_SCHEDULE = (60, 300, 1800, 21600)
_fx_retry_lock = threading.Lock()
_fx_retry_state: dict[tuple[str, str], tuple[int, float]] = {}


def reset_fx_retry_backoff() -> None:
    """Clear in-memory FX retry backoff state (used by tests)."""
    with _fx_retry_lock:
        _fx_retry_state.clear()


def ensure_fx_with_backoff(
        conn: sqlite3.Connection,
        currency: str,
        target_date: str,
        *,
        respect_backoff: bool = False,
        now_mono: float | None = None) -> fx.FxResolution:
    """Resolve one FX date, optionally skipping recent failed retries."""
    if currency == "CNY":
        return fx.FxRateResolver.resolve(conn, currency, "CNY", target_date)
    resolution = fx.FxRateResolver.resolve(conn, currency, "CNY", target_date)
    key = (currency, target_date)
    if resolution.locked:
        with _fx_retry_lock:
            _fx_retry_state.pop(key, None)
        return resolution
    current = time.monotonic() if now_mono is None else now_mono
    if respect_backoff:
        with _fx_retry_lock:
            entry = _fx_retry_state.get(key)
        if entry is not None and current < entry[1]:
            return resolution
    resolution = fx.FxRateResolver.ensure(conn, currency, "CNY", target_date)
    with _fx_retry_lock:
        if resolution.locked:
            _fx_retry_state.pop(key, None)
        else:
            previous = _fx_retry_state.get(key)
            failures = (previous[0] + 1) if previous is not None else 1
            delay = _FX_RETRY_SCHEDULE[min(failures - 1, len(_FX_RETRY_SCHEDULE) - 1)]
            _fx_retry_state[key] = (failures, current + delay)
    return resolution


def prewarm_fx_dates_conn(
        conn: sqlite3.Connection,
        currency: str,
        target_dates: Iterable[str],
        *,
        seen: set[tuple[str, str]] | None = None,
        respect_backoff: bool = False) -> None:
    """Prewarm exact FX rows for *target_dates* while outside a transaction."""
    if currency == "CNY" or conn.in_transaction:
        return
    dedup = seen if seen is not None else set()
    for raw in target_dates:
        if not raw:
            continue
        target = str(raw)[:10]
        key = (currency, target)
        if key in dedup:
            continue
        dedup.add(key)
        ensure_fx_with_backoff(
            conn, currency, target, respect_backoff=respect_backoff)


def prewarm_pending_fx_rates_conn(
        conn: sqlite3.Connection,
        moment: datetime,
        *,
        agent: bool,
        seen: set[tuple[str, str]] | None = None,
        respect_backoff: bool = False) -> None:
    """Fetch missing exact FX rows for already-created pending ledger rows."""
    if conn.in_transaction:
        return
    cutoff = format_utc(as_utc(moment).replace(microsecond=0))
    if agent:
        rows = conn.execute(
            "SELECT DISTINCT currency,substr(period_start,1,10) target "
            "FROM agent_subscription_period_charges "
            "WHERE is_finalized=0 AND currency<>'CNY' AND period_start<=?",
            (cutoff,),
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT DISTINCT currency,substr(period_start,1,10) target "
            "FROM billing_period_charges "
            "WHERE finalized_at IS NULL AND currency<>'CNY' AND period_start<=?",
            (cutoff,),
        ).fetchall()
    dedup = seen if seen is not None else set()
    for row in rows:
        currency = str(row["currency"] or "CNY")
        target = str(row["target"] or "")
        if not target or currency == "CNY":
            continue
        key = (currency, target)
        if key in dedup:
            continue
        dedup.add(key)
        ensure_fx_with_backoff(
            conn, currency, target, respect_backoff=respect_backoff)


def settle_pending_charges_conn(
        conn: sqlite3.Connection,
        moment: datetime,
        *,
        agent: bool,
        normalize_fn: Callable[[sqlite3.Connection, float, str, str],
                               tuple[float | None, str | None, bool]],
        skip_keys: set | None = None) -> int:
    """Finalize already-created pending rows whose exact FX rate now exists.

    Purely read-only against ``fx_rates`` (never performs network I/O) and
    never backfills periods that were never materialized in the first place.
    """
    moment = as_utc(moment).replace(microsecond=0)
    cutoff = format_utc(moment)
    skipped = skip_keys or set()
    changed = 0
    if agent:
        now_stamp = moment.date().isoformat()
        rows = conn.execute(
            "SELECT id,instance_id,period_start,recurring_charge,currency,"
            "normalized_recurring_cost,fx_rate_date "
            "FROM agent_subscription_period_charges "
            "WHERE is_finalized=0 AND period_start<=? ORDER BY id",
            (cutoff,),
        ).fetchall()
        for row in rows:
            if (int(row["instance_id"]), str(row["period_start"])) in skipped:
                continue
            price = float(row["recurring_charge"] or 0)
            row_currency = str(row["currency"] or "CNY")
            if (row["normalized_recurring_cost"] is not None
                    and (row_currency == "CNY" or row["fx_rate_date"] is not None)):
                normalized = float(row["normalized_recurring_cost"])
                fx_date = row["fx_rate_date"]
                can_finalize = True
            else:
                normalized, fx_date, can_finalize = normalize_fn(
                    conn, price, row_currency, str(row["period_start"])[:10])
            if can_finalize:
                conn.execute(
                    "UPDATE agent_subscription_period_charges "
                    "SET normalized_recurring_cost=?,base_currency='CNY',"
                    "fx_rate_date=?,is_finalized=1,finalized_on=? WHERE id=?",
                    (normalized, fx_date, now_stamp, row["id"]),
                )
                changed += 1
        return changed

    now_stamp = format_utc(moment)
    rows = conn.execute(
        "SELECT id,contract_id,credential_uuid,period_start,recurring_charge,"
        "currency,normalized_recurring_cost,fx_rate_date "
        "FROM billing_period_charges "
        "WHERE finalized_at IS NULL AND period_start<=? ORDER BY id",
        (cutoff,),
    ).fetchall()
    for row in rows:
        key = (int(row["contract_id"]), row["credential_uuid"],
               str(row["period_start"]))
        if key in skipped:
            continue
        price = float(row["recurring_charge"] or 0)
        row_currency = str(row["currency"] or "CNY")
        if (row["normalized_recurring_cost"] is not None
                and (row_currency == "CNY" or row["fx_rate_date"] is not None)):
            normalized = float(row["normalized_recurring_cost"])
            fx_date = row["fx_rate_date"]
            can_finalize = True
        else:
            normalized, fx_date, can_finalize = normalize_fn(
                conn, price, row_currency, str(row["period_start"])[:10])
        if can_finalize:
            conn.execute(
                "UPDATE billing_period_charges "
                "SET normalized_recurring_cost=?,base_currency='CNY',"
                "fx_rate_date=?,finalized_at=? WHERE id=?",
                (normalized, fx_date, now_stamp, row["id"]),
            )
            changed += 1
    return changed


def prewarm_agent_subscriptions_fx_conn(
        conn: sqlite3.Connection,
        subscription_ids: Iterable[object],
        moment: datetime,
        *,
        extra_dates: Iterable[str] = ()) -> None:
    """Prewarm exact period-start FX rows for target Agent subscriptions."""
    if conn.in_transaction:
        return
    ids = sorted({int(value) for value in subscription_ids
                  if str(value).isdigit()})
    if not ids:
        return
    moment = as_utc(moment).replace(microsecond=0)
    today = moment.date().isoformat()
    cutoff = format_utc(moment)
    placeholders = ",".join("?" for _ in ids)
    seen: set[tuple[str, str]] = set()
    rows = conn.execute(
        "SELECT s.id,s.currency,i.id instance_id,i.valid_from "
        "FROM agent_subscriptions s "
        "LEFT JOIN agent_subscription_instances i "
        "  ON i.subscription_id=s.id AND (i.ends_on IS NULL OR i.ends_on>?) "
        f"WHERE s.id IN ({placeholders}) "
        "AND (s.ends_on IS NULL OR s.ends_on>?)",
        (today, *ids, today),
    ).fetchall()
    currencies: dict[int, str] = {}
    for row in rows:
        currency = str(row["currency"] or "CNY")
        currencies[int(row["id"])] = currency
        if currency == "CNY" or row["instance_id"] is None:
            continue
        start_date = _parse_iso_date(str(row["valid_from"])[:10])
        if start_date is None or start_date.isoformat() > today:
            continue
        period_start = format_utc(billing_period(moment, start_date.day).start)
        frozen = conn.execute(
            "SELECT 1 FROM agent_subscription_period_charges "
            "WHERE instance_id=? AND period_start=? AND is_finalized=1 LIMIT 1",
            (row["instance_id"], period_start),
        ).fetchone()
        if frozen is None:
            prewarm_fx_dates_conn(conn, currency, (period_start[:10],), seen=seen)

    for raw_date in extra_dates:
        parsed = _parse_iso_date(str(raw_date)[:10]) if raw_date else None
        if parsed is None or parsed.isoformat() > today:
            continue
        target = billing_period(moment, parsed.day).start.date().isoformat()
        for currency in currencies.values():
            prewarm_fx_dates_conn(conn, currency, (target,), seen=seen)

    pending = conn.execute(
        "SELECT DISTINCT currency,substr(period_start,1,10) target "
        "FROM agent_subscription_period_charges "
        f"WHERE subscription_id IN ({placeholders}) "
        "AND is_finalized=0 AND currency<>'CNY' AND period_start<=?",
        (*ids, cutoff),
    ).fetchall()
    for row in pending:
        prewarm_fx_dates_conn(
            conn, str(row["currency"]), (str(row["target"]),), seen=seen)


def prewarm_plan_account_fx_conn(
        conn: sqlite3.Connection,
        account_id: int,
        moment: datetime,
        *,
        extra_dates: Iterable[str] = (),
        override_currency: str | None = None,
        resolve_period_fn: Callable | None = None) -> None:
    """Prewarm exact period-start FX rows for one proxy Plan account."""
    if conn.in_transaction:
        return
    if resolve_period_fn is None:
        from app.db.proxy.billing import resolve_unit_period
        resolve_period_fn = resolve_unit_period
    moment = as_utc(moment).replace(microsecond=0)
    cutoff = format_utc(moment)
    today = moment.date().isoformat()
    seen: set[tuple[str, str]] = set()
    account_currency = override_currency
    for unit in BillingUnitResolver.proxy_units(conn, at=moment):
        if unit.account_id != account_id:
            continue
        currency = override_currency or unit.currency
        account_currency = account_currency or currency
        if currency == "CNY":
            continue
        period = resolve_period_fn(conn, unit, moment)
        if period is None:
            continue
        start_stamp = format_utc(period[0])
        frozen = conn.execute(
            "SELECT 1 FROM billing_period_charges "
            "WHERE contract_id=? AND credential_uuid IS ? AND period_start=? "
            "AND finalized_at IS NOT NULL LIMIT 1",
            (unit.contract_id, unit.credential_uuid, start_stamp),
        ).fetchone()
        if frozen is None:
            prewarm_fx_dates_conn(conn, currency, (start_stamp[:10],), seen=seen)

    if account_currency is None:
        row = conn.execute(
            "SELECT currency FROM billing_contracts WHERE account_id=? "
            "ORDER BY id DESC LIMIT 1", (account_id,),
        ).fetchone()
        account_currency = str(row["currency"]) if row else "CNY"

    if account_currency != "CNY":
        for raw_date in extra_dates:
            parsed = _parse_iso_date(str(raw_date)[:10]) if raw_date else None
            if parsed is None or parsed.isoformat() > today:
                continue
            target = billing_period(moment, parsed.day).start.date().isoformat()
            prewarm_fx_dates_conn(conn, account_currency, (target,), seen=seen)

    pending = conn.execute(
        "SELECT DISTINCT c.currency,substr(c.period_start,1,10) target "
        "FROM billing_period_charges c "
        "WHERE c.finalized_at IS NULL AND c.currency<>'CNY' AND c.period_start<=? "
        "AND COALESCE(c.account_identity_id,"
        "(SELECT bc.account_id FROM billing_contracts bc WHERE bc.id=c.contract_id))=?",
        (cutoff, account_id),
    ).fetchall()
    for row in pending:
        prewarm_fx_dates_conn(
            conn, str(row["currency"]), (str(row["target"]),), seen=seen)


def prewarm_period_fx_rates_conn(
        conn: sqlite3.Connection,
        at: datetime | None = None,
        *,
        agent: bool = False,
        respect_backoff: bool = False,
        resolve_period_fn: Callable | None = None) -> None:
    """Fetch missing period-start FX rows before a write transaction begins.

    The caller owns the connection, but this helper must be called while it is
    outside a transaction. The materializer itself only resolves stored rows.
    """
    if resolve_period_fn is None and not agent:
        from app.db.proxy.billing import resolve_unit_period
        resolve_period_fn = resolve_unit_period
    moment = as_utc(at or utc_now()).replace(microsecond=0)
    units = (BillingUnitResolver.agent_units(conn, at=moment)
             if agent else BillingUnitResolver.proxy_units(conn, at=moment))
    seen: set[tuple[str, str]] = set()
    for unit in units:
        if unit.currency == "CNY":
            continue
        if agent:
            start_stamp = format_utc(
                billing_period(moment, unit.anchor_day).start)
        else:
            period = resolve_period_fn(conn, unit, moment)
            if period is None:
                continue
            start_stamp = format_utc(period[0])
        target = start_stamp[:10]
        if agent:
            frozen = conn.execute(
                "SELECT 1 FROM agent_subscription_period_charges "
                "WHERE instance_id=? AND period_start=? AND is_finalized=1 LIMIT 1",
                (unit.owner_id, start_stamp),
            ).fetchone()
        else:
            frozen = conn.execute(
                "SELECT 1 FROM billing_period_charges "
                "WHERE contract_id=? AND credential_uuid IS ? AND period_start=? "
                "AND finalized_at IS NOT NULL LIMIT 1",
                (unit.contract_id, unit.credential_uuid, start_stamp),
            ).fetchone()
        if frozen is not None:
            continue
        key = (unit.currency, target)
        if key in seen:
            continue
        seen.add(key)
        ensure_fx_with_backoff(
            conn, unit.currency, target, respect_backoff=respect_backoff)
    prewarm_pending_fx_rates_conn(
        conn, moment, agent=agent, seen=seen, respect_backoff=respect_backoff)
