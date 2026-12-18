"""Tests for V2.13 pricing model_alias and missing-FX pending repricing."""

from __future__ import annotations

import shutil
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from app import create_app
from app.db.migrations import SchemaVersion, apply_sql_migrations
from app.db.proxy.billing_pending import reset_fx_retry_backoff
from app.db.proxy.pricing import reprice_pending_fx_usage
from app.services.sync.config_merge import merge_config_tables
from app.services.sync.dashboard_sync import get_sync_state, sync_dashboard
from app.tests.support import AppDatabaseTestCase, PROJECT_ROOT, sqlite_connection


class _FakeResponse:
    def __init__(self, payload: dict):
        self._payload = payload

    def raise_for_status(self) -> None:
        return None

    def json(self) -> dict:
        return self._payload


class PricingModelAliasTest(AppDatabaseTestCase):
    def setUp(self) -> None:
        super().setUp()
        reset_fx_retry_backoff()

    def tearDown(self) -> None:
        reset_fx_retry_backoff()
        super().tearDown()

    def test_model_alias_crud_and_validation_rules(self) -> None:
        app = create_app(str(self.proxy_path), testing=True,
                         start_background_tasks=False)
        client = app.test_client()

        resp = client.post("/api/proxy/pricing", json={
            "model_pattern": "Gemini 4 Neon*",
            "model_alias": "  Gemini 4 Neon  ",
            "input_price": 3.0,
            "cache_read_price": 0.15,
            "output_price": 15.0,
            "currency": "USD",
        })
        self.assertEqual(resp.status_code, 201, resp.get_data(as_text=True))
        rule_id = resp.get_json()["id"]

        blank_resp = client.post("/api/proxy/pricing", json={
            "model_pattern": "deepseek-*",
            "model_alias": "   ",
            "input_price": 1.0,
            "output_price": 4.0,
        })
        self.assertEqual(blank_resp.status_code, 201)

        rules = {r["id"]: r for r in client.get("/api/proxy/pricing").get_json()}
        self.assertEqual(rules[rule_id]["model_alias"], "Gemini 4 Neon")
        self.assertIsNone(rules[blank_resp.get_json()["id"]]["model_alias"])

        for bad_alias in ("unknown", "UNKNOWN", " Unknown "):
            bad = client.post("/api/proxy/pricing", json={
                "model_pattern": "bad-*",
                "model_alias": bad_alias,
                "input_price": 1.0,
                "output_price": 2.0,
            })
            self.assertEqual(bad.status_code, 400)

        bad_type = client.post("/api/proxy/pricing", json={
            "model_pattern": "bad-type-*",
            "model_alias": 123,
            "input_price": 1.0,
            "output_price": 2.0,
        })
        self.assertEqual(bad_type.status_code, 400)

        for star in ("*", " * "):
            bad_star = client.post("/api/proxy/pricing", json={
                "model_pattern": star,
                "model_alias": "other",
                "input_price": 0.5,
                "output_price": 1.0,
            })
            self.assertEqual(bad_star.status_code, 400)

        # Updating a rule with an existing alias to '*' without clearing alias fails.
        reject_star = client.put(f"/api/proxy/pricing/{rule_id}", json={
            "model_pattern": "*",
        })
        self.assertEqual(reject_star.status_code, 400)

        # Clearing alias at the same time (or clearing standalone) succeeds.
        clear_alias = client.put(f"/api/proxy/pricing/{rule_id}", json={
            "model_alias": "",
        })
        self.assertEqual(clear_alias.status_code, 200)
        rules = {r["id"]: r for r in client.get("/api/proxy/pricing").get_json()}
        self.assertIsNone(rules[rule_id]["model_alias"])

    def test_alias_write_time_rules_and_no_fallthrough(self) -> None:
        db = self.proxy_database()
        account_id = db.create_account({
            "name": "agy-proxy", "account_type": "api",
            "base_url": "http://example.test", "upstream_keys": ["sk-a"],
        })
        software_id = db.create_agent_software({
            "name": "AGY", "agent_kind": "antigravity", "config": {},
        })
        # Priority 0: exact match with NO alias -> keeps original name, must NOT
        # fall through to priority 1's alias.
        db.create_pricing({
            "model_pattern": "Gemini 4 Neon (Low)",
            "model_alias": None,
            "input_price": 2.0, "cache_read_price": 0.1, "output_price": 10.0,
        })
        # Priority 1: wildcard with alias.
        db.create_pricing({
            "model_pattern": "Gemini 4 Neon*",
            "model_alias": "Gemini 4 Neon",
            "input_price": 3.0, "cache_read_price": 0.15, "output_price": 15.0,
        })

        with sqlite_connection(self.proxy_path) as conn:
            # 1) Proxy row hits priority 1 -> renamed and original_model saved.
            conn.execute(
                "INSERT INTO request_log(event_id,source_kind,account_id,model,"
                "prompt_tokens,completion_tokens,total_tokens,status_code,"
                "requested_at,pricing_status) "
                "VALUES('p-neon-high','proxy',?,'Gemini 4 Neon (High)',"
                "1000000,0,1000000,200,'2026-12-16T08:00:00Z','pending')",
                (account_id,),
            )
            # 2) Import row already carrying canonical name -> original_model stays NULL.
            db._insert_agent_usage_row(
                conn, software_id, "Gemini 4 Neon", 1_000_000, 0, 0, 1_000_000,
                "2026-12-16T08:01:00Z", "antigravity:same-name",
            )
            # 3) Priority 0 has no alias -> stays 'Gemini 4 Neon (Low)', no fallthrough.
            db._insert_agent_usage_row(
                conn, software_id, "Gemini 4 Neon (Low)", 1_000_000, 0, 0, 1_000_000,
                "2026-12-16T08:02:00Z", "antigravity:no-alias",
            )
            # 4) Unmatched -> unrated, stays original name.
            conn.execute(
                "INSERT INTO request_log(event_id,source_kind,account_id,model,"
                "prompt_tokens,completion_tokens,total_tokens,status_code,"
                "requested_at,pricing_status) "
                "VALUES('p-unmatched','proxy',?,'other-model',"
                "1000000,0,1000000,200,'2026-12-16T08:03:00Z','pending')",
                (account_id,),
            )
            conn.commit()
            rows = {
                r[0]: r[1:] for r in conn.execute(
                    "SELECT event_id,model,original_model,pricing_status,equivalent_cost "
                    "FROM request_log"
                ).fetchall()
            }

        self.assertEqual(rows["p-neon-high"], ("Gemini 4 Neon", "Gemini 4 Neon (High)", "rated", 3.0))
        self.assertEqual(rows["antigravity:same-name"], ("Gemini 4 Neon", None, "rated", 3.0))
        self.assertEqual(rows["antigravity:no-alias"], ("Gemini 4 Neon (Low)", None, "rated", 2.0))
        self.assertEqual(rows["p-unmatched"], ("other-model", None, "unrated", 0.0))

        # Request logs API intentionally hides internal original_model.
        logs = db.get_request_logs()["items"]
        self.assertTrue(all("original_model" not in item for item in logs))

    def test_receipt_repair_reprices_via_original_model_and_preserves_model(self) -> None:
        db = self.proxy_database()
        software_id = db.create_agent_software({
            "name": "AGY", "agent_kind": "antigravity", "config": {},
        })
        # Pattern specifically requires " (...)" so renamed 'Gemini 4 Neon'
        # would NOT match the pattern if original_model were absent.
        rule_id = db.create_pricing({
            "model_pattern": "Gemini 4 Neon (*)",
            "model_alias": "Gemini 4 Neon",
            "input_price": 10.0, "cache_read_price": 0.0, "output_price": 20.0,
        })
        db.create_pricing({
            "model_pattern": "*",
            "input_price": 0.5, "cache_read_price": 0.01, "output_price": 1.0,
        })

        with sqlite_connection(self.proxy_path) as conn:
            db._insert_agent_usage_row(
                conn, software_id, "Gemini 4 Neon (High)", 1_000_000, 0, 0, 1_000_000,
                "2026-12-16T08:00:00Z", "antigravity:repair-1",
            )
            conn.commit()
            first = conn.execute(
                "SELECT model,original_model,pricing_status,equivalent_cost "
                "FROM request_log WHERE event_id='antigravity:repair-1'"
            ).fetchone()
        self.assertEqual(tuple(first), ("Gemini 4 Neon", "Gemini 4 Neon (High)", "rated", 10.0))

        # Even if the rule's alias is later edited, repairing tokens keeps the
        # already-frozen model & original_model while repricing via original_model.
        db.update_pricing(rule_id, {"model_alias": "Gemini 4 Neon V2"})
        with sqlite_connection(self.proxy_path) as conn:
            db._insert_agent_usage_row(
                conn, software_id, "Gemini 4 Neon (High)", 1_000_000, 500_000, 0, 1_500_000,
                "2026-12-16T08:00:00Z", "antigravity:repair-1",
            )
            conn.commit()
            repaired = conn.execute(
                "SELECT model,original_model,pricing_status,equivalent_cost "
                "FROM request_log WHERE event_id='antigravity:repair-1'"
            ).fetchone()
        self.assertEqual(tuple(repaired), ("Gemini 4 Neon", "Gemini 4 Neon (High)", "rated", 20.0))

    def test_missing_fx_renames_immediately_blocks_export_and_reprices_on_recovery(self) -> None:
        db = self.proxy_database()
        account_id = db.create_account({
            "name": "agy-usd", "account_type": "api",
            "base_url": "http://example.test", "upstream_keys": ["sk-u"],
        })
        # Priority 0: USD rule with alias, no FX stored yet.
        db.create_pricing({
            "model_pattern": "Gemini 4 Neon*",
            "model_alias": "Gemini 4 Neon",
            "input_price": 3.0, "cache_read_price": 0.15, "output_price": 15.0,
            "currency": "USD",
        })
        # Priority 1: CNY wildcard fallback — must NEVER steal the pending USD row.
        db.create_pricing({
            "model_pattern": "*",
            "input_price": 0.5, "cache_read_price": 0.01, "output_price": 1.0,
            "currency": "CNY",
        })

        now = datetime.now(timezone.utc)
        today = now.date().isoformat()
        ts1 = now.strftime("%Y-%m-%dT%H:%M:%SZ")
        ts2 = now.strftime("%Y-%m-%dT%H:%M:%SZ")
        ts3 = now.strftime("%Y-%m-%dT%H:%M:%SZ")

        with sqlite_connection(self.proxy_path) as conn:
            # Row 1: CNY fallback row (ready immediately)
            conn.execute(
                "INSERT INTO request_log(event_id,source_kind,account_id,model,"
                "prompt_tokens,completion_tokens,total_tokens,status_code,"
                "requested_at,pricing_status) "
                "VALUES('row-1-cny','proxy',?,'other-model',"
                "1000000,0,1000000,200,?,'pending')",
                (account_id, ts1),
            )
            # Row 2: USD row without FX -> renamed immediately, stays pending at 0.0
            conn.execute(
                "INSERT INTO request_log(event_id,source_kind,account_id,model,"
                "prompt_tokens,completion_tokens,total_tokens,status_code,"
                "requested_at,pricing_status) "
                "VALUES('row-2-usd','proxy',?,'Gemini 4 Neon (High)',"
                "1000000,0,1000000,200,?,'pending')",
                (account_id, ts2),
            )
            # Row 3: Later CNY row after row 2 -> held behind row 2's high-water gate
            conn.execute(
                "INSERT INTO request_log(event_id,source_kind,account_id,model,"
                "prompt_tokens,completion_tokens,total_tokens,status_code,"
                "requested_at,pricing_status) "
                "VALUES('row-3-cny','proxy',?,'other-model',"
                "1000000,0,1000000,200,?,'pending')",
                (account_id, ts3),
            )
            conn.commit()
            row2 = conn.execute(
                "SELECT id,model,original_model,pricing_status,equivalent_cost,billed_usage_cost "
                "FROM request_log WHERE event_id='row-2-usd'"
            ).fetchone()
            row1_id = conn.execute(
                "SELECT id FROM request_log WHERE event_id='row-1-cny'"
            ).fetchone()[0]
            row3_id = conn.execute(
                "SELECT id FROM request_log WHERE event_id='row-3-cny'"
            ).fetchone()[0]

        self.assertEqual(tuple(row2[1:]), ("Gemini 4 Neon", "Gemini 4 Neon (High)", "pending", 0.0, 0.0))
        self.assertEqual(db.get_stats()["billing_incomplete_count"], 1)
        self.assertEqual(db.get_stats()["billing_health"], "degraded")
        self.assertEqual(db.get_perf_realtime()["billing_incomplete"], 1)
        self.assertEqual(db.get_perf_realtime()["billing_health"], "degraded")

        # Offline sync: row 1 exports, watermark stops at row1_id (strictly before row 2).
        with patch("app.services.fx.requests.get", side_effect=RuntimeError("offline")):
            offline_sync = sync_dashboard(
                str(self.proxy_path), str(self.dashboard_path),
                schema_dir=str(self.root / "schema"),
            )
        self.assertEqual(offline_sync["status"], "ok", offline_sync)
        self.assertEqual(get_sync_state(str(self.proxy_path), "last_exported_log_id"), str(row1_id))
        with sqlite_connection(self.dashboard_path) as dash_conn:
            dash_models = dash_conn.execute(
                "SELECT model,request_count,api_equivalent_cost_micro_cny "
                "FROM daily_model_usage ORDER BY model"
            ).fetchall()
        self.assertEqual([tuple(r) for r in dash_models], [("other-model", 1, 500_000)])

        # Network recovers: verify backoff skips when respect_backoff=True right
        # after failure, and export settles row 2 and row 3 synchronously.
        with patch("app.services.fx.requests.get",
                   return_value=_FakeResponse({"date": today, "rate": 7.0})) as mock_get:
            # First test backoff skips when respect_backoff=True right after failure
            self.assertEqual(reprice_pending_fx_usage(str(self.proxy_path), respect_backoff=True), 0)
            mock_get.assert_not_called()

            # Export ignores backoff and fetches the missing FX synchronously.
            recovered_sync = sync_dashboard(
                str(self.proxy_path), str(self.dashboard_path),
                schema_dir=str(self.root / "schema"),
            )
        self.assertEqual(recovered_sync["status"], "ok", recovered_sync)
        self.assertEqual(get_sync_state(str(self.proxy_path), "last_exported_log_id"), str(row3_id))

        with sqlite_connection(self.proxy_path) as conn:
            settled = conn.execute(
                "SELECT model,original_model,pricing_status,equivalent_cost,billed_usage_cost "
                "FROM request_log WHERE event_id='row-2-usd'"
            ).fetchone()
        self.assertEqual(tuple(settled), ("Gemini 4 Neon", "Gemini 4 Neon (High)", "rated", 21.0, 21.0))
        self.assertEqual(db.get_stats()["billing_incomplete_count"], 0)
        self.assertEqual(db.get_stats()["billing_health"], "ok")
        self.assertEqual(db.get_perf_realtime()["billing_incomplete"], 0)

        with sqlite_connection(self.dashboard_path) as dash_conn:
            dash_models = dash_conn.execute(
                "SELECT model,request_count,api_equivalent_cost_micro_cny "
                "FROM daily_model_usage ORDER BY model"
            ).fetchall()
        self.assertEqual(
            [tuple(r) for r in dash_models],
            [("Gemini 4 Neon", 1, 21_000_000), ("other-model", 2, 1_000_000)],
        )

    def test_v212_to_v213_upgrade_preserves_existing_rows(self) -> None:
        temp = Path(tempfile.mkdtemp())
        try:
            shutil.copytree(PROJECT_ROOT / "schema", temp / "schema")
            db_path = temp / "token-board.db"
            apply_sql_migrations(str(db_path), str(temp / "schema"), "token-board")
            apply_sql_migrations(
                str(db_path), str(temp / "schema"), "token-board",
                SchemaVersion(2, 12),
            )
            with sqlite_connection(db_path) as conn:
                conn.execute(
                    "INSERT INTO accounts(id,uuid,name,account_kind,valid_from) "
                    "VALUES(1,'a1','acct','proxy','2026-01-01')"
                )
                conn.execute(
                    "INSERT INTO pricing_rules(id,model_pattern,priority,input_price,"
                    "cache_read_price,output_price,currency) "
                    "VALUES(1,'Gemini 4 Neon*',0,3.0,0.15,15.0,'CNY')"
                )
                conn.execute(
                    "INSERT INTO request_log(event_id,source_kind,account_id,model,"
                    "prompt_tokens,completion_tokens,total_tokens,status_code,"
                    "requested_at,pricing_status) "
                    "VALUES('hist-1','proxy',1,'Gemini 4 Neon (High)',"
                    "1000000,0,1000000,200,'2026-12-16T08:00:00Z','pending')"
                )
                conn.commit()
                before_rule = tuple(conn.execute(
                    "SELECT id,model_pattern,priority,input_price,cache_read_price,"
                    "output_price,currency FROM pricing_rules WHERE id=1"
                ).fetchone())
                before_log = tuple(conn.execute(
                    "SELECT event_id,model,equivalent_cost,pricing_status "
                    "FROM request_log WHERE event_id='hist-1'"
                ).fetchone())

            apply_sql_migrations(str(db_path), str(temp / "schema"), "token-board")

            with sqlite_connection(db_path) as conn:
                after_rule = tuple(conn.execute(
                    "SELECT id,model_pattern,priority,input_price,cache_read_price,"
                    "output_price,currency,model_alias FROM pricing_rules WHERE id=1"
                ).fetchone())
                after_log = tuple(conn.execute(
                    "SELECT event_id,model,equivalent_cost,pricing_status,original_model "
                    "FROM request_log WHERE event_id='hist-1'"
                ).fetchone())
            self.assertEqual(after_rule, before_rule + (None,))
            self.assertEqual(after_log, before_log + (None,))
        finally:
            shutil.rmtree(temp, ignore_errors=True)

    def test_cloud_config_merge_syncs_model_alias(self) -> None:
        temp = Path(tempfile.mkdtemp())
        try:
            shutil.copytree(PROJECT_ROOT / "schema", temp / "schema")
            local = str(temp / "local.db")
            remote = str(temp / "remote.db")
            from app.db.schema_upgrade import ensure_local_databases
            ensure_local_databases(local, str(temp / "local-dash.db"), temp / "schema")
            ensure_local_databases(remote, str(temp / "remote-dash.db"), temp / "schema")
            with sqlite_connection(remote) as conn:
                conn.execute(
                    "INSERT INTO pricing_rules(id,model_pattern,model_alias,priority,"
                    "input_price,cache_read_price,output_price,currency) "
                    "VALUES(1,'Gemini 4 Neon*','Gemini 4 Neon',0,3.0,0.15,15.0,'USD')"
                )
                conn.commit()
            merge_config_tables(remote, local)
            with sqlite_connection(local) as conn:
                row = conn.execute(
                    "SELECT model_pattern,model_alias FROM pricing_rules WHERE id=1"
                ).fetchone()
            self.assertEqual(tuple(row), ("Gemini 4 Neon*", "Gemini 4 Neon"))
        finally:
            shutil.rmtree(temp, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
