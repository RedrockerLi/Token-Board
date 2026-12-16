"""Subscription (plan/agent) FX locking at the billing period start date.

Covers the period_start-lock contract (04-C-06 policy change: a provisional
rate is never frozen as a financial fact):

  * a foreign-currency row is finalized only when fx_rates has an exact row for
    period_start (fx_rate_date == period_start afterwards; the rate is never
    re-fetched, even when later daily rates arrive or prices change);
  * a provisional resolution (nearest-earlier, or the earliest stored row when
    none precedes the period start) leaves the row pending: the native amount
    is kept, normalized_recurring_cost/fx_rate_date/finalized_at stay NULL, a
    warning says the charge stays pending, the incomplete-charge counter grows,
    and later materializations retry it until the exact rate exists;
  * missing historical rates are fetched on demand via ?date=period_start and
    pre-1999 dates never reach the network;
  * CNY rows pass through untouched; frozen rows are never touched.
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone
import threading
from unittest import mock

from app.core.time import utc_now
from app.db.proxy.billing import (
    materialize_all_period_charges,
    materialize_period_charges_conn,
    materialize_agent_subscription_charges,
    materialize_period_charges,
)
from app.db.proxy.billing_pending import reset_fx_retry_backoff
from app.core import sqlite_runtime
from app.db.proxy_db import ProxyDatabase
from app.services import fx
from app.services.billing_report import actual_cost
from app.services.runtime_tasks import _periodic

from app.tests.support import AppDatabaseTestCase, sqlite_connection


class _FakeResponse:
    def __init__(self, payload=None, error: Exception | None = None):
        self._payload = payload
        self._error = error

    def raise_for_status(self) -> None:
        if self._error is not None:
            raise self._error

    def json(self) -> dict:
        return self._payload


def _at() -> datetime:
    return datetime(2026, 7, 20, tzinfo=timezone.utc)


def _rates(conn, period_start: str) -> tuple:
    return conn.execute(
        "SELECT recurring_charge,currency,normalized_recurring_cost,"
        "fx_rate_date,finalized_at FROM billing_period_charges "
        "WHERE period_start=?", (period_start,)
    ).fetchone()


class BillingFxLockTest(AppDatabaseTestCase):
    def setUp(self) -> None:
        super().setUp()
        reset_fx_retry_backoff()

    def _usd_plan(self, db, valid_from: str = "2026-07-15",
                  price: float = 10.0, account_type: str = "plan",
                  name: str = "usd-plan", keys: list[str] | None = None) -> int:
        keys = keys or ["sk-usd"]
        data = {
            "name": name, "account_type": account_type, "currency": "USD",
            "monthly_price": price, "valid_from": valid_from,
        }
        if account_type == "plan":
            data.update({
                "base_url": "http://example.test", "upstream_keys": keys,
                "new_valid_froms": [valid_from] * len(keys),
            })
        with mock.patch("app.services.fx.requests.get",
                        side_effect=RuntimeError("offline")):
            account_id = db.create_account(data)
        # create_account stamps effective_at with real wall-clock now, which
        # lies after the fixed timestamps these tests materialize at; move the
        # price event into the past so _rate() finds it (and a later
        # update_account can insert a fresh row with a unique effective_at).
        with sqlite_connection(self.proxy_path) as conn:
            conn.execute(
                "UPDATE billing_rate_events SET effective_at='1990-01-01T00:00:00Z'")
        return account_id

    def _seed_rate(self, date: str, rate: float) -> None:
        with sqlite_connection(self.proxy_path) as conn:
            conn.execute(
                "INSERT INTO fx_rates(base_currency,quote_currency,date,rate) "
                "VALUES('USD','CNY',?,?)", (date, rate))

    def test_current_period_locks_on_period_start_rate(self) -> None:
        db = self.proxy_database()
        self._usd_plan(db)
        self._seed_rate("2026-07-15", 7.0)
        with mock.patch("app.services.fx.requests.get") as get:
            materialize_period_charges(str(self.proxy_path), _at())
            with sqlite_connection(self.proxy_path) as conn:
                row = _rates(conn, "2026-07-15T00:00:00Z")
                self.assertEqual(row[:3], (10.0, "USD", 70.0))
                self.assertEqual(row[3], "2026-07-15")  # fx_rate_date == period_start
                self.assertIsNotNone(row[4])
                # Later daily rates arrive — the locked value must not move.
                conn.execute(
                    "INSERT INTO fx_rates(base_currency,quote_currency,date,rate) "
                    "VALUES('USD','CNY','2026-07-18',7.2),('USD','CNY','2026-07-20',7.4)")
            materialize_period_charges(str(self.proxy_path), _at())
            with sqlite_connection(self.proxy_path) as conn:
                self.assertEqual(_rates(conn, "2026-07-15T00:00:00Z")[:3],
                                 (10.0, "USD", 70.0))
            get.assert_not_called()  # locked rows never touch the network

    def test_cloud_only_plan_slots_still_accrue_subscription(self) -> None:
        db = self.proxy_database()
        self._usd_plan(db, keys=["sk-usd-key-1-abcdef", "sk-usd-key-2-efghij"])
        self._seed_rate("2026-07-15", 7.0)
        with sqlite_connection(self.proxy_path) as conn:
            conn.execute("DELETE FROM upstream_secrets")
        materialize_period_charges(str(self.proxy_path), _at())
        with sqlite_connection(self.proxy_path) as conn:
            count = conn.execute(
                "SELECT count(*) FROM billing_period_charges "
                "WHERE period_start='2026-07-15T00:00:00Z'").fetchone()[0]
        self.assertEqual(count, 2)

    def test_price_change_does_not_rewrite_frozen_period(self) -> None:
        db = self.proxy_database()
        account_id = self._usd_plan(db)
        self._seed_rate("2026-07-15", 7.0)
        with mock.patch("app.services.fx.requests.get") as get:
            materialize_period_charges(str(self.proxy_path), _at())
            self.assertTrue(db.update_account(account_id, {"monthly_price": 12}))
            # A price event written after period_start belongs to the next
            # period, even if its historical rule says immediate.
            with sqlite_connection(self.proxy_path) as conn:
                conn.execute(
                    "UPDATE billing_rate_events "
                    "SET effective_at='2026-07-16T00:00:00Z' "
                    "WHERE recurring_price=12")
            materialize_period_charges(str(self.proxy_path), _at())
            with sqlite_connection(self.proxy_path) as conn:
                row = _rates(conn, "2026-07-15T00:00:00Z")
                self.assertEqual(row[:3], (10.0, "USD", 70.0))
                self.assertEqual(row[3], "2026-07-15")
                self.assertIsNotNone(row[4])
            get.assert_not_called()

    def test_historical_fetch_stores_period_start_exact_row(self) -> None:
        db = self.proxy_database()
        self._usd_plan(db)
        payload = {"date": "2026-07-15", "rate": 6.9}
        with mock.patch("app.services.fx.requests.get",
                        return_value=_FakeResponse(payload)) as get:
            materialize_period_charges(str(self.proxy_path), _at())
            with sqlite_connection(self.proxy_path) as conn:
                self.assertEqual(_rates(conn, "2026-07-15T00:00:00Z")[:3],
                                 (10.0, "USD", 69.0))
                self.assertEqual(_rates(conn, "2026-07-15T00:00:00Z")[3],
                                 "2026-07-15")
                row = conn.execute(
                    "SELECT rate FROM fx_rates WHERE base_currency='USD' "
                    "AND quote_currency='CNY' AND date='2026-07-15'").fetchone()
                self.assertEqual(row, (6.9,))
            # A second run finds the exact row and must not fetch again.
            materialize_period_charges(str(self.proxy_path), _at())
            get.assert_called_once()
            self.assertEqual(get.call_args.kwargs["params"],
                             {"date": "2026-07-15"})

    def test_caller_owned_materializer_never_fetches_inside_write_transaction(self) -> None:
        db = self.proxy_database()
        self._usd_plan(db)
        conn = sqlite_runtime.connect(self.proxy_path, "billing_write")
        try:
            with mock.patch("app.services.fx.requests.get",
                            side_effect=AssertionError("network in write transaction")):
                with sqlite_runtime.transaction(conn, "immediate"):
                    materialize_period_charges_conn(conn, _at())
            with sqlite_connection(self.proxy_path) as check:
                row = _rates(check, "2026-07-15T00:00:00Z")
                self.assertIsNone(row[2])
                self.assertIsNone(row[4])
        finally:
            conn.close()

    def test_fetch_failure_keeps_provisional_rate_pending(self) -> None:
        """04-C-06 policy change: a provisional rate is never frozen."""
        db = self.proxy_database()
        self._usd_plan(db, valid_from="2026-06-15")
        self._seed_rate("2026-07-01", 6.5)  # nearest earlier, not the start day
        before_incomplete = db.get_perf_realtime()["billing_incomplete"]
        with mock.patch("app.services.fx.requests.get",
                        side_effect=RuntimeError("offline")):
            with self.assertLogs("app.db.proxy.billing",
                                 level="WARNING") as captured:
                materialize_period_charges(
                    str(self.proxy_path),
                    datetime(2026, 7, 20, tzinfo=timezone.utc))
            with sqlite_connection(self.proxy_path) as conn:
                row = _rates(conn, "2026-07-15T00:00:00Z")
                # The native amount is kept; the conversion is not a fact yet.
                self.assertEqual(row[:2], (10.0, "USD"))
                self.assertIsNone(row[2])
                self.assertIsNone(row[3])
                self.assertIsNone(row[4])
        self.assertIn("charge stays pending",
                      " ".join(record.getMessage()
                               for record in captured.records))
        self.assertEqual(db.get_perf_realtime()["billing_incomplete"],
                         before_incomplete + 1)

        # The pending charge is retried: once the exact period-start rate
        # exists, the same row finalizes without being re-created.
        self._seed_rate("2026-07-15", 7.0)
        with mock.patch("app.services.fx.requests.get") as get:
            materialize_period_charges(
                str(self.proxy_path),
                datetime(2026, 7, 20, tzinfo=timezone.utc))
            with sqlite_connection(self.proxy_path) as conn:
                row = _rates(conn, "2026-07-15T00:00:00Z")
                self.assertEqual(row[:3], (10.0, "USD", 70.0))
                self.assertEqual(row[3], "2026-07-15")
                self.assertIsNotNone(row[4])
            get.assert_not_called()
        self.assertEqual(db.get_perf_realtime()["billing_incomplete"],
                         before_incomplete)

    def test_existing_unfrozen_rows_are_corrected_and_frozen_rows_untouched(
            self) -> None:
        db = self.proxy_database()
        account_id = self._usd_plan(db)
        self._seed_rate("2026-07-15", 7.0)
        with sqlite_connection(self.proxy_path) as conn:
            contract_id = conn.execute(
                "SELECT bc.id FROM billing_contracts bc JOIN accounts a "
                "ON a.id=bc.account_id WHERE a.id=?", (account_id,)
            ).fetchone()[0]
            cred_uuid = conn.execute(
                "SELECT uuid FROM upstream_credentials LIMIT 1").fetchone()[0]
            # Legacy-rule row with an unresolved FX conversion. Runtime may
            # fill the missing conversion but must not rewrite its native
            # amount; V1.12 performs the one-time price re-anchoring.
            conn.execute(
                "INSERT INTO billing_period_charges"
                "(contract_id,credential_uuid,period_start,period_end,"
                "recurring_charge,currency,normalized_recurring_cost,"
                "base_currency,fx_rate_date) VALUES(?,?,?,?,?,?,?,?,?)",
                (contract_id, cred_uuid, "2026-07-15T00:00:00Z",
                 "2026-08-15T00:00:00Z", 10.0, "USD", None, "CNY", None))
            # Closed frozen row in the old rule: must never be rewritten.
            conn.execute(
                "INSERT INTO billing_period_charges"
                "(contract_id,credential_uuid,period_start,period_end,"
                "recurring_charge,currency,normalized_recurring_cost,"
                "base_currency,fx_rate_date,finalized_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
                (contract_id, cred_uuid, "2026-06-15T00:00:00Z",
                 "2026-07-15T00:00:00Z", 10.0, "USD", 66.0, "CNY",
                 "2026-06-20", "2026-07-16T00:00:00Z"))
        with mock.patch("app.services.fx.requests.get") as get:
            materialize_period_charges(str(self.proxy_path), _at())
            with sqlite_connection(self.proxy_path) as conn:
                current = _rates(conn, "2026-07-15T00:00:00Z")
                self.assertEqual(current[:3], (10.0, "USD", 70.0))
                self.assertEqual(current[3], "2026-07-15")  # corrected + locked
                self.assertIsNotNone(current[4])
                frozen = _rates(conn, "2026-06-15T00:00:00Z")
                self.assertEqual(frozen[:3], (10.0, "USD", 66.0))
                self.assertEqual(frozen[3], "2026-06-20")  # untouched
            get.assert_not_called()

    def test_cny_passthrough_and_finalization(self) -> None:
        db = self.proxy_database()
        db.create_account({
            "name": "cny-plan", "account_type": "plan", "currency": "CNY",
            "monthly_price": 20, "valid_from": "2026-07-15",
            "base_url": "http://example.test", "upstream_keys": ["sk-cny"],
            "new_valid_froms": ["2026-07-15"],
        })
        with sqlite_connection(self.proxy_path) as conn:
            conn.execute(
                "UPDATE billing_rate_events SET effective_at='1990-01-01T00:00:00Z'")
        materialize_period_charges(str(self.proxy_path),
                                   datetime(2026, 8, 20, tzinfo=timezone.utc))
        with sqlite_connection(self.proxy_path) as conn:
            self.assertIsNone(_rates(conn, "2026-07-15T00:00:00Z"))
            current = _rates(conn, "2026-08-15T00:00:00Z")
            self.assertEqual(current[:3], (20.0, "CNY", 20.0))
            self.assertIsNotNone(current[4])   # current period freezes at start

    def test_weekend_period_start_echoes_requested_date(self) -> None:
        # 2026-07-18 is a Saturday; v2 echoes the requested date with the
        # last trading day's rate, which is exactly the locked row we need.
        db = self.proxy_database()
        self._usd_plan(db, valid_from="2026-07-18")
        with mock.patch("app.services.fx.requests.get",
                        return_value=_FakeResponse(
                            {"date": "2026-07-18", "rate": 7.1})):
            materialize_period_charges(str(self.proxy_path), _at())
            with sqlite_connection(self.proxy_path) as conn:
                row = _rates(conn, "2026-07-18T00:00:00Z")
                self.assertEqual(row[:3], (10.0, "USD", 71.0))
                self.assertEqual(row[3], "2026-07-18")

    def test_pre_1999_period_start_never_fetches_and_stays_pending(self) -> None:
        db = self.proxy_database()
        self._usd_plan(db, valid_from="1998-12-15")
        self._seed_rate("1999-01-01", 6.5)  # provisional for the 1999-02-15 start
        with mock.patch("app.services.fx.requests.get",
                        side_effect=RuntimeError("offline")) as get:
            with self.assertLogs("app.db.proxy.billing",
                                 level="WARNING") as captured:
                materialize_period_charges(
                    str(self.proxy_path),
                    datetime(1999, 2, 20, tzinfo=timezone.utc))
            requested = [c.kwargs["params"]["date"] for c in get.call_args_list]
            self.assertTrue(requested)  # 1999-01-15 period did try
            self.assertTrue(all(d >= "1999-01-01" for d in requested))
            with sqlite_connection(self.proxy_path) as conn:
                row = _rates(conn, "1999-02-15T00:00:00Z")
                self.assertEqual(row[:2], (10.0, "USD"))
                self.assertIsNone(row[2])
                self.assertIsNone(row[3])
                self.assertIsNone(row[4])
        self.assertIn("charge stays pending",
                      " ".join(record.getMessage()
                               for record in captured.records))

    def test_rate_only_after_period_start_keeps_the_period_pending(self) -> None:
        db = self.proxy_database()
        self._usd_plan(db)
        self._seed_rate("2026-08-01", 6.8)  # after the 2026-07-15 period start
        with mock.patch("app.services.fx.requests.get",
                        side_effect=RuntimeError("offline")):
            with self.assertLogs("app.db.proxy.billing",
                                 level="WARNING") as captured:
                materialize_period_charges(str(self.proxy_path), _at())
            with sqlite_connection(self.proxy_path) as conn:
                row = _rates(conn, "2026-07-15T00:00:00Z")
                # The later row is a fallback, never a period-start fact.
                self.assertEqual(row[:2], (10.0, "USD"))
                self.assertIsNone(row[2])
                self.assertIsNone(row[3])
                self.assertIsNone(row[4])
        self.assertIn("charge stays pending",
                      " ".join(record.getMessage()
                               for record in captured.records))

    def test_no_stored_fx_rate_keeps_native_price_pending(self) -> None:
        db = self.proxy_database()
        self._usd_plan(db, valid_from="2026-07-15")
        with mock.patch("app.services.fx.requests.get",
                        side_effect=RuntimeError("offline")):
            materialize_period_charges(str(self.proxy_path), _at())
        with sqlite_connection(self.proxy_path) as conn:
            row = _rates(conn, "2026-07-15T00:00:00Z")
            self.assertEqual(row[0], 10.0)
            self.assertIsNone(row[2])
            self.assertIsNone(row[3])
            self.assertIsNone(row[4])

    def test_agent_subscription_locks_like_plan(self) -> None:
        db = self.proxy_database()
        subscription_id = db.create_agent_subscription({
            "name": "codex-sub", "valid_from": "2026-07-15",
            "monthly_price": 10, "currency": "USD",
        })
        self._seed_rate("2026-07-15", 7.0)
        with mock.patch("app.services.fx.requests.get",
                        side_effect=RuntimeError("offline")):
            software_id = db.create_agent_software({
                "name": "codex-agent", "agent_kind": "codex",
                "subscription_ids": [subscription_id],
            })
        with sqlite_connection(self.proxy_path) as conn:
            conn.execute(
                "UPDATE agent_subscription_bindings SET valid_from=? "
                "WHERE subscription_id=? AND software_id=?",
                ("2026-07-15", subscription_id, software_id),
            )
            conn.commit()
        materialize_agent_subscription_charges(str(self.proxy_path), _at())
        with sqlite_connection(self.proxy_path) as conn:
            row = conn.execute(
                "SELECT subscription_id,software_id,recurring_charge,currency,"
                "normalized_recurring_cost,fx_rate_date,is_finalized,finalized_on "
                "FROM agent_subscription_period_charges "
                "WHERE subscription_id=? AND period_start=?",
                (subscription_id, "2026-07-15T00:00:00Z"),
            ).fetchone()
            self.assertEqual(row[0], subscription_id)
            self.assertEqual(row[1], software_id)
            self.assertEqual(row[2:5], (10.0, "USD", 70.0))
            self.assertEqual(row[5], "2026-07-15")
            self.assertEqual(row[6], 1)
            self.assertIsNotNone(row[7])

    def test_agent_first_binding_freezes_direct_period_charge(self) -> None:
        db = self.proxy_database()
        subscription_id = db.create_agent_subscription({
            "name": "direct-sub", "valid_from": "2026-07-15",
            "monthly_price": 10, "currency": "CNY",
        })
        software_id = db.create_agent_software({
            "name": "direct-agent", "agent_kind": "codex",
            "subscription_ids": [subscription_id],
        })
        with sqlite_connection(self.proxy_path) as conn:
            conn.execute(
                "UPDATE agent_subscription_bindings SET valid_from=? "
                "WHERE subscription_id=? AND software_id=?",
                ("2026-07-15", subscription_id, software_id),
            )
            conn.commit()
        materialize_agent_subscription_charges(str(self.proxy_path), _at())
        with sqlite_connection(self.proxy_path) as conn:
            row = conn.execute(
                "SELECT software_id,recurring_charge,is_finalized,finalized_on "
                "FROM agent_subscription_period_charges "
                "WHERE subscription_id=? AND period_start=?",
                (subscription_id, "2026-07-15T00:00:00Z"),
            ).fetchone()
        self.assertEqual(row[0], software_id)
        self.assertEqual(row[1], 10.0)
        self.assertEqual(row[2], 1)
        self.assertIsNotNone(row[3])

        self.assertTrue(db.update_agent_software(
            software_id, {"subscription_ids": []}))
        with sqlite_connection(self.proxy_path) as conn:
            self.assertEqual(conn.execute(
                "SELECT count(*) FROM agent_subscription_bindings "
                "WHERE subscription_id=? AND software_id=? "
                "AND valid_from<=date('now') "
                "AND (ends_on IS NULL OR ends_on>date('now'))",
                (subscription_id, software_id),
            ).fetchone()[0], 0)
            self.assertEqual(conn.execute(
                "SELECT software_id FROM agent_subscription_period_charges "
                "WHERE subscription_id=? AND period_start=?",
                (subscription_id, "2026-07-15T00:00:00Z"),
            ).fetchone()[0], software_id)

    def test_agent_direct_charge_exports_as_an_immutable_dashboard_charge(self) -> None:
        db = self.proxy_database()
        subscription_id = db.create_agent_subscription({
            "name": "export-direct-sub", "valid_from": "2026-07-15",
            "monthly_price": 10, "currency": "CNY",
        })
        software_id = db.create_agent_software({
            "name": "export-direct-agent", "agent_kind": "codex",
            "subscription_ids": [subscription_id],
        })
        with sqlite_connection(self.proxy_path) as conn:
            conn.execute(
                "UPDATE agent_subscription_bindings SET valid_from=? "
                "WHERE subscription_id=? AND software_id=?",
                ("2026-07-15", subscription_id, software_id),
            )
            conn.commit()
        proxy = ProxyDatabase(str(self.proxy_path), schema_dir=str(self.root / "schema"))
        first_export = proxy.export_to_dashboard(str(self.dashboard_path), 0, 0)
        with sqlite_connection(self.dashboard_path) as conn:
            first = conn.execute(
                "SELECT actual_cost_micro_cny FROM users WHERE id=?",
                (software_id,)
            ).fetchone()
        self.assertEqual(first[0], 10_000_000)

        self.assertTrue(db.update_agent_software(
            software_id, {"subscription_ids": []}))
        proxy.export_to_dashboard(
            str(self.dashboard_path), 0, 0,
            billing_mark=first_export["billing_max_id"],
            billing_max_id=first_export["billing_max_id"],
        )
        with sqlite_connection(self.dashboard_path) as conn:
            self.assertEqual(conn.execute(
                "SELECT actual_cost_micro_cny FROM users WHERE id=?",
                (software_id,)
            ).fetchone()[0], 10_000_000)

    def test_today_subscription_binding_exports_from_utc_day_start(self) -> None:
        db = self.proxy_database()
        today = utc_now().date().isoformat()
        subscription_id = db.create_agent_subscription({
            "name": "today-date-subscription", "valid_from": today,
            "monthly_price": 10, "currency": "CNY",
        })
        software_id = db.create_agent_software({
            "name": "today-date-agent", "agent_kind": "codex",
            "subscription_ids": [subscription_id],
        })
        proxy = ProxyDatabase(str(self.proxy_path),
                             schema_dir=str(self.root / "schema"))
        result = proxy.export_to_dashboard(str(self.dashboard_path), 0, 0)
        self.assertEqual(result["billing_event_count"], 1)
        with sqlite_connection(self.proxy_path) as conn:
            self.assertEqual(conn.execute(
                "SELECT valid_from FROM agent_subscription_bindings "
                "WHERE subscription_id=? AND software_id=?",
                (subscription_id, software_id)).fetchone()[0], today)
            direct = conn.execute(
                "SELECT software_id,recurring_charge,is_finalized FROM "
                "agent_subscription_period_charges "
                "WHERE subscription_id=? AND period_start=date(?) || 'T00:00:00Z'",
                (subscription_id, today)).fetchone()
            self.assertEqual(direct, (software_id, 10.0, 1))
        with sqlite_connection(self.dashboard_path) as conn:
            self.assertEqual(conn.execute(
                "SELECT actual_cost_micro_cny FROM users WHERE id=?",
                (software_id,)).fetchone()[0], 10_000_000)

        # Repeating export with the acknowledged billing high-water mark does
        # not reapply the same direct source fact.
        result = proxy.export_to_dashboard(
            str(self.dashboard_path), 0, 0,
            billing_mark=result["billing_max_id"],
            billing_max_id=result["billing_max_id"],
        )
        self.assertEqual(result["billing_event_count"], 0)
        with sqlite_connection(self.dashboard_path) as conn:
            self.assertEqual(conn.execute(
                "SELECT actual_cost_micro_cny FROM users WHERE id=?",
                (software_id,)).fetchone()[0], 10_000_000)

    def test_ensure_rate_historical_fetch_and_guards(self) -> None:
        self.proxy_database()  # initialize the schema
        with sqlite_connection(self.proxy_path) as conn:
            conn.row_factory = sqlite3.Row  # get_rate reads row["rate"]
            payload = {"date": "2026-07-15", "rate": 7.1}
            with mock.patch("app.services.fx.requests.get",
                            return_value=_FakeResponse(payload)) as get:
                self.assertEqual(fx.ensure_rate(conn, date="2026-07-15"), 7.1)
                get.assert_called_once_with(
                    fx.FRANKFURTER_URL, timeout=3,
                    params={"date": "2026-07-15"})
                self.assertEqual(tuple(conn.execute(
                    "SELECT date,rate FROM fx_rates WHERE base_currency='USD' "
                    "AND quote_currency='CNY'").fetchone()), ("2026-07-15", 7.1))
                # Exact row present: no second fetch.
                self.assertEqual(fx.ensure_rate(conn, date="2026-07-15"), 7.1)
                get.assert_called_once()
            # Pre-1999 dates never hit the API.
            conn.execute(
                "INSERT INTO fx_rates(base_currency,quote_currency,date,rate) "
                "VALUES('USD','CNY','1999-01-01',6.5)")
            with mock.patch("app.services.fx.requests.get") as get:
                self.assertEqual(fx.ensure_rate(conn, date="1998-01-15"), 6.5)
                get.assert_not_called()

    def test_agent_binding_prewarms_fx_and_finalizes_immediately(self) -> None:
        db = self.proxy_database()
        today = utc_now().date().isoformat()
        sub_id = db.create_agent_subscription({
            "name": "Google AI Pro", "valid_from": today,
            "monthly_price": 20, "currency": "USD",
        })
        software_id = db.create_agent_software({
            "name": "AGY", "agent_kind": "antigravity",
        })
        payload = {"date": today, "rate": 6.7}
        with mock.patch("app.services.fx.requests.get",
                        return_value=_FakeResponse(payload)) as get:
            self.assertTrue(db.update_agent_software(
                software_id, {"subscription_ids": [sub_id]}))
        get.assert_called_once_with(
            fx.FRANKFURTER_URL, timeout=3, params={"date": today})
        with sqlite_connection(self.proxy_path) as conn:
            row = conn.execute(
                "SELECT recurring_charge,normalized_recurring_cost,"
                "fx_rate_date,is_finalized,software_id "
                "FROM agent_subscription_period_charges "
                "WHERE subscription_id=?", (sub_id,),
            ).fetchone()
            self.assertEqual(row, (20.0, 134.0, today, 1, software_id))
            event_count = conn.execute(
                "SELECT COUNT(*) FROM billing_export_events "
                "WHERE source_table='agent_subscription_period_charges' "
                "AND account_id=?", (software_id,),
            ).fetchone()[0]
            self.assertEqual(event_count, 1)
            costs = actual_cost(conn, now=utc_now())
            self.assertAlmostEqual(costs["recurring_cost"], 134.0)

    def test_plan_create_and_key_edit_prewarm_fx_and_materialize_immediately(self) -> None:
        db = self.proxy_database()
        today = utc_now().date().isoformat()
        payload = {"date": today, "rate": 7.0}
        with mock.patch("app.services.fx.requests.get",
                        return_value=_FakeResponse(payload)) as get:
            account_id = db.create_account({
                "name": "generic-usd-plan", "account_type": "plan",
                "currency": "USD", "monthly_price": 10, "valid_from": today,
                "base_url": "http://example.test",
                "upstream_keys": ["sk-plan-first"],
                "new_valid_froms": [today],
            })
        get.assert_called_once()
        with sqlite_connection(self.proxy_path) as conn:
            rows = conn.execute(
                "SELECT recurring_charge,normalized_recurring_cost,"
                "fx_rate_date,finalized_at FROM billing_period_charges "
                "WHERE account_identity_id=?", (account_id,),
            ).fetchall()
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0][:3], (10.0, 70.0, today))
            self.assertIsNotNone(rows[0][3])

        # Adding a second key via update_account materializes immediately, and
        # uses the cached today rate without hitting the network again.
        existing = next(a for a in db.get_accounts() if a["id"] == account_id)
        keep_id = existing["keys"][0]["id"]
        with mock.patch("app.services.fx.requests.get") as get_second:
            self.assertTrue(db.update_account(account_id, {
                "keys_edited": True,
                "keep_key_ids": [keep_id],
                "keep_valid_froms": {str(keep_id): today},
                "upstream_keys": ["sk-plan-second"],
                "new_valid_froms": [today],
            }))
        get_second.assert_not_called()
        with sqlite_connection(self.proxy_path) as conn:
            rows = conn.execute(
                "SELECT normalized_recurring_cost,finalized_at "
                "FROM billing_period_charges WHERE account_identity_id=?",
                (account_id,),
            ).fetchall()
            self.assertEqual(len(rows), 2)
            self.assertTrue(all(r[0] == 70.0 and r[1] is not None for r in rows))

        # Converting an API account to USD plan prewarms FX and bills immediately.
        api_id = db.create_account({
            "name": "api-to-plan", "account_type": "api",
            "base_url": "http://example.test", "upstream_keys": ["sk-convert"],
        })
        with sqlite_connection(self.proxy_path) as conn:
            conn.execute("DELETE FROM fx_rates")
            conn.commit()
        with mock.patch("app.services.fx.requests.get",
                        return_value=_FakeResponse(payload)) as get_convert:
            self.assertTrue(db.update_account(api_id, {
                "account_type": "plan", "currency": "USD",
                "monthly_price": 15, "valid_from": today,
            }))
        get_convert.assert_called_once()
        with sqlite_connection(self.proxy_path) as conn:
            row = conn.execute(
                "SELECT recurring_charge,normalized_recurring_cost,finalized_at "
                "FROM billing_period_charges WHERE account_identity_id=?",
                (api_id,),
            ).fetchone()
            self.assertIsNotNone(row)
            self.assertEqual(row[:2], (15.0, 105.0))
            self.assertIsNotNone(row[2])

    def test_delete_and_instance_edit_prewarm_fx_instead_of_spurious_409(self) -> None:
        db = self.proxy_database()
        db.update_plan_billing_config({"cancellation_mode": "immediate"})
        today = utc_now().date().isoformat()
        payload = {"date": today, "rate": 7.0}

        # Create pending USD Plan and pending USD Agent subscription offline.
        with mock.patch("app.services.fx.requests.get",
                        side_effect=RuntimeError("offline")):
            plan_id = db.create_account({
                "name": "offline-plan", "account_type": "plan",
                "currency": "USD", "monthly_price": 10, "valid_from": today,
                "base_url": "http://example.test",
                "upstream_keys": ["sk-offline-plan"],
                "new_valid_froms": [today],
            })
            sub_id = db.create_agent_subscription({
                "name": "offline-sub", "valid_from": today,
                "monthly_price": 20, "currency": "USD",
            })
            db.create_agent_software({
                "name": "offline-agent", "agent_kind": "codex",
                "subscription_ids": [sub_id],
            })

        # Once network is back, deleting/editing prewarms FX and succeeds.
        with mock.patch("app.services.fx.requests.get",
                        return_value=_FakeResponse(payload)):
            plan_del = db.delete_account(plan_id, mode="immediate")
            self.assertTrue(plan_del["ok"], plan_del)
            inst_id = db.get_agent_subscription_instances(sub_id)[0]["id"]
            self.assertTrue(db.update_agent_subscription(sub_id, {
                "instances": [{
                    "id": inst_id, "label": "updated",
                    "valid_from": today, "monthly_price": 25,
                }],
            }))
            sub_del = db.delete_agent_subscription(sub_id)
            self.assertTrue(sub_del["ok"], sub_del)

        with sqlite_connection(self.proxy_path) as conn:
            self.assertEqual(conn.execute(
                "SELECT COUNT(*) FROM billing_period_charges "
                "WHERE account_identity_id=? AND finalized_at IS NOT NULL",
                (plan_id,),
            ).fetchone()[0], 1)
            self.assertEqual(conn.execute(
                "SELECT COUNT(*) FROM agent_subscription_period_charges "
                "WHERE subscription_id=? AND is_finalized=1",
                (sub_id,),
            ).fetchone()[0], 1)

    def test_pending_charges_settle_after_period_rollover(self) -> None:
        db = self.proxy_database()
        plan_id = self._usd_plan(db, valid_from="2026-07-15", price=10.0)
        sub_id = db.create_agent_subscription({
            "name": "rollover-agent-sub", "valid_from": "2026-07-15",
            "monthly_price": 20.0, "currency": "USD",
        })
        with mock.patch("app.services.fx.requests.get",
                        side_effect=RuntimeError("offline")):
            software_id = db.create_agent_software({
                "name": "rollover-agent", "agent_kind": "codex",
                "subscription_ids": [sub_id],
            })
        with sqlite_connection(self.proxy_path) as conn:
            conn.execute(
                "UPDATE agent_subscription_bindings SET valid_from='2026-07-15' "
                "WHERE subscription_id=? AND software_id=?",
                (sub_id, software_id),
            )
            conn.execute("DELETE FROM billing_period_charges")
            conn.execute("DELETE FROM agent_subscription_period_charges")
            conn.commit()

        july = datetime(2026, 7, 20, tzinfo=timezone.utc)
        august = datetime(2026, 8, 20, tzinfo=timezone.utc)
        with mock.patch("app.services.fx.requests.get",
                        side_effect=RuntimeError("offline")):
            materialize_all_period_charges(str(self.proxy_path), july)

        def fake_fetch(_url, timeout=3, params=None):
            rates = {"2026-07-15": 7.0, "2026-08-15": 7.2}
            d = params["date"]
            return _FakeResponse({"date": d, "rate": rates[d]})

        with mock.patch("app.services.fx.requests.get", side_effect=fake_fetch):
            materialize_all_period_charges(str(self.proxy_path), august)

        with sqlite_connection(self.proxy_path) as conn:
            plan_rows = conn.execute(
                "SELECT period_start,normalized_recurring_cost,fx_rate_date,"
                "finalized_at FROM billing_period_charges "
                "WHERE account_identity_id=? ORDER BY period_start",
                (plan_id,),
            ).fetchall()
            self.assertEqual(len(plan_rows), 2)
            self.assertEqual(plan_rows[0][:3], ("2026-07-15T00:00:00Z", 70.0, "2026-07-15"))
            self.assertIsNotNone(plan_rows[0][3])
            self.assertEqual(plan_rows[1][:3], ("2026-08-15T00:00:00Z", 72.0, "2026-08-15"))
            self.assertIsNotNone(plan_rows[1][3])

            agent_rows = conn.execute(
                "SELECT period_start,normalized_recurring_cost,fx_rate_date,"
                "is_finalized FROM agent_subscription_period_charges "
                "WHERE subscription_id=? ORDER BY period_start",
                (sub_id,),
            ).fetchall()
            self.assertEqual(len(agent_rows), 2)
            self.assertEqual(agent_rows[0], ("2026-07-15T00:00:00Z", 140.0, "2026-07-15", 1))
            self.assertEqual(agent_rows[1], ("2026-08-15T00:00:00Z", 144.0, "2026-08-15", 1))
            self.assertEqual(conn.execute(
                "SELECT COUNT(*) FROM billing_export_events "
                "WHERE account_id IN (?,?)", (plan_id, software_id),
            ).fetchone()[0], 4)

    def test_pending_charges_settle_after_unbind_software_delete_and_key_removal(self) -> None:
        db = self.proxy_database()
        today = utc_now().date().isoformat()
        with mock.patch("app.services.fx.requests.get",
                        side_effect=RuntimeError("offline")):
            # 1) Agent subscription bound offline, then immediately unbound.
            sub_unbind = db.create_agent_subscription({
                "name": "unbind-sub", "valid_from": today,
                "monthly_price": 20, "currency": "USD",
            })
            sw_unbind = db.create_agent_software({
                "name": "unbind-agent", "agent_kind": "codex",
                "subscription_ids": [sub_unbind],
            })
            self.assertTrue(db.update_agent_software(
                sw_unbind, {"subscription_ids": []}))

            # 2) Agent subscription bound offline, then software deleted.
            sub_del_sw = db.create_agent_subscription({
                "name": "del-sw-sub", "valid_from": today,
                "monthly_price": 15, "currency": "USD",
            })
            sw_delete = db.create_agent_software({
                "name": "delete-me-agent", "agent_kind": "codex",
                "subscription_ids": [sub_del_sw],
            })
            self.assertTrue(db.delete_agent_software(sw_delete))

            # 3) Plan account created offline, then its key removed via edit.
            plan_id = db.create_account({
                "name": "key-removed-plan", "account_type": "plan",
                "currency": "USD", "monthly_price": 10, "valid_from": today,
                "base_url": "http://example.test",
                "upstream_keys": ["sk-removed-offline"],
                "new_valid_froms": [today],
            })
            self.assertTrue(db.update_account(plan_id, {
                "keys_edited": True, "keep_key_ids": [], "upstream_keys": [],
            }))

        stats_before = db.get_stats()
        self.assertEqual(stats_before["billing_incomplete_count"], 3)
        self.assertEqual(stats_before["billing_health"], "degraded")

        # Network recovers: materialization settles and exports all 3 charges.
        payload = {"date": today, "rate": 7.0}
        with mock.patch("app.services.fx.requests.get",
                        return_value=_FakeResponse(payload)):
            result = db.export_to_dashboard(str(self.dashboard_path), 0, 0)
        self.assertEqual(result["billing_event_count"], 3)
        stats_after = db.get_stats()
        self.assertEqual(stats_after["billing_incomplete_count"], 0)
        self.assertEqual(stats_after["billing_health"], "ok")
        with sqlite_connection(self.dashboard_path) as conn:
            costs = dict(conn.execute(
                "SELECT id,actual_cost_micro_cny FROM users WHERE id IN (?,?,?)",
                (sw_unbind, sw_delete, plan_id),
            ).fetchall())
        self.assertEqual(costs[sw_unbind], 140_000_000)
        self.assertEqual(costs[sw_delete], 105_000_000)
        self.assertEqual(costs[plan_id], 70_000_000)

    def test_fx_retry_backoff_skips_hammering_missing_date_in_background_worker(self) -> None:
        db = self.proxy_database()
        self._usd_plan(db, valid_from="2026-07-15", price=10.0)
        with sqlite_connection(self.proxy_path) as conn:
            conn.execute("DELETE FROM billing_period_charges")
            conn.commit()
        # Upstream returns 200 with an earlier date (not the requested date).
        mismatched = _FakeResponse({"date": "2026-07-14", "rate": 6.8})
        with mock.patch("app.services.fx.requests.get",
                        return_value=mismatched) as get:
            materialize_period_charges(
                str(self.proxy_path), _at(), respect_backoff=True)
            materialize_period_charges(
                str(self.proxy_path), _at(), respect_backoff=True)
            # Second periodic run within 60s must be skipped by backoff.
            get.assert_called_once()
        # Explicit (non-backoff) call still retries immediately and settles.
        exact = _FakeResponse({"date": "2026-07-15", "rate": 7.0})
        with mock.patch("app.services.fx.requests.get",
                        return_value=exact) as get_exact:
            materialize_period_charges(
                str(self.proxy_path), _at(), respect_backoff=False)
            get_exact.assert_called_once()
        with sqlite_connection(self.proxy_path) as conn:
            row = _rates(conn, "2026-07-15T00:00:00Z")
            self.assertEqual(row[:3], (10.0, "USD", 70.0))
            self.assertIsNotNone(row[4])

    def test_periodic_worker_uses_backoff_on_failure_and_resets_on_success(self) -> None:
        waits: list[float] = []
        stop = threading.Event()
        outcomes = [RuntimeError("dns"), RuntimeError("dns"), "ok"]

        def fake_wait(timeout: float) -> bool:
            waits.append(timeout)
            if len(waits) >= 3:
                stop.set()
            return stop.is_set()

        def action() -> None:
            result = outcomes.pop(0)
            if isinstance(result, Exception):
                raise result

        with mock.patch.object(stop, "wait", side_effect=fake_wait):
            _periodic(stop, 3600, "fx-prewarm", action,
                      retry_interval=60, max_retry_interval=300)
        self.assertEqual(waits, [60, 120, 3600])


if __name__ == "__main__":
    import unittest
    unittest.main()
