"""ProxyDatabase methods for ProxyExportMixin."""

import hashlib
import json


def _billing_event_payload_hash(event) -> str:
    payload = {
        key: event[key] for key in (
            "event_key", "event_kind", "source_table", "source_key",
            "account_id", "account_uuid",
            "account_kind",
            "month", "period_start", "billing_unit_id", "recurring_charge",
            "normalized_recurring_cost", "currency", "base_currency",
            "fx_rate_date", "frozen_on",
        )
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


class ProxyExportMixin:
    def export_to_dashboard(self, target_path: str, mark: int, max_id: int,
                            billing_mark: int | None = None,
                            billing_max_id: int | None = None,
                            *,
                            return_effective_max: bool = False) -> dict:
        """Export request_log rows (id in (mark, max_id]) into a dashboard archive.

        Writes into *target_path* (the shadow archive built by sync_dashboard —
        cloud base + this machine's data) with additive upserts, exactly once per
        row. The high-water mark is advanced by the caller ONLY after the whole
        pull-export-upload transaction succeeds, so nothing here marks rows.

        plan subscription fees are persisted per (account, period_start) only after
        the source period charge is frozen. Billing events have their own
        high-water mark and are acknowledged by the caller only after the
        dashboard candidate is committed.
        """
        from app.db.dashboard_db import DashboardDatabase
        from app.db.proxy.billing import (
            materialize_all_period_charges,
        )
        from app.db.proxy.pricing import reprice_pending_fx_usage

        # Export is also a billing read boundary. Run the idempotent
        # materializer and pending-FX repricer synchronously so a first sync
        # cannot omit current charges or freeze ¥0 for rows awaiting FX.
        materialize_all_period_charges(self.db_path)
        reprice_pending_fx_usage(self.db_path)
        if billing_mark is None:
            billing_mark = self.get_billing_export_mark()
        if billing_max_id is None:
            billing_max_id = self.get_max_billing_event_id()
        conn = self._connect()
        try:
            conn.execute("BEGIN")
            # Never advance the contiguous export high-water mark across a
            # request_log row still waiting for FX; export only up to the row
            # immediately preceding the earliest pending row.
            first_pending = conn.execute(
                "SELECT MIN(id) FROM request_log "
                "WHERE id > ? AND id <= ? AND pricing_status='pending'",
                (mark, max_id),
            ).fetchone()[0]
            effective_max_id = (
                max(mark, min(max_id, int(first_pending) - 1))
                if first_pending is not None
                else max_id
            )
            # The shadow may live outside data/ (e.g. data/tmp_dash/); use the
            # canonical schema root carried by this ProxyDatabase instance.
            dash_db = DashboardDatabase(
                target_path, schema_dir=self.schema_dir)

            # A) usage + actual cost: keyed by stable user_id.  The identity
            # name is carried in the same batch so usage and users are committed
            # together by the Dashboard writer.
            #
            # Plan/agent equivalent amounts are part of this stream, not a
            # separate virtual ledger: api_equivalent_cost_micro_cny below
            # already carries them, so the two-table Dashboard has no
            # plan-summary rows of its own.
            cost_columns = (
                "COALESCE(SUM(r.equivalent_cost),0) AS cost, "
                "COALESCE(SUM(r.billed_usage_cost),0) AS billed_usage_cost,"
            )
            rows = conn.execute(f"""
                SELECT
                    date(r.requested_at) AS date,
                    COALESCE(r.account_identity_id,r.account_id) AS account_id,
                    r.model,
                    COALESCE(SUM(r.prompt_tokens), 0) AS prompt_tokens,
                    COALESCE(SUM(r.completion_tokens), 0) AS completion_tokens,
                    COALESCE(SUM(r.cache_read_tokens), 0) AS cache_read_tokens,
                    {cost_columns}
                    COUNT(*) AS request_count
                FROM request_log r
                LEFT JOIN account_identities ai
                  ON ai.id=COALESCE(r.account_identity_id,r.account_id)
                LEFT JOIN accounts a ON a.id = r.account_id
                WHERE r.id > ? AND r.id <= ?
                  AND COALESCE(ai.account_kind,a.account_kind) IN ('proxy','agent')
                  AND LOWER(TRIM(r.model)) != 'unknown' AND TRIM(r.model) != ''
                  -- Only successful requests carry real usage; failed/aborted
                  -- requests (timeouts, auth/limit rejections, client
                  -- disconnect) record zero tokens and must not pollute the
                  -- usage archive (they stay in request_log for diagnostics).
                  AND r.status_code BETWEEN 200 AND 299
                GROUP BY date(r.requested_at), COALESCE(r.account_identity_id,r.account_id), r.model
                ORDER BY date(r.requested_at), COALESCE(r.account_identity_id,r.account_id), r.model
            """, (mark, effective_max_id)).fetchall()

            identity_names = {}
            identity_ids = sorted({int(row["account_id"]) for row in rows
                                   if row["account_id"] is not None})
            if identity_ids:
                placeholders = ",".join("?" for _ in identity_ids)
                identity_names = {
                    int(row["id"]): row["name"]
                    for row in conn.execute(
                        f"SELECT id,name FROM account_identities "
                        f"WHERE id IN ({placeholders})", identity_ids)
                }

            dash_count = dash_db.upsert_proxy_batch([
                {
                    "date": r["date"], "model": r["model"],
                    "account_id": r["account_id"],
                    "name": identity_names.get(int(r["account_id"]),
                                                f"用户 {int(r['account_id'])}"),
                    "prompt_tokens": r["prompt_tokens"],
                    "completion_tokens": r["completion_tokens"],
                    "cache_read_tokens": r["cache_read_tokens"],
                    "request_count": r["request_count"], "cost": r["cost"],
                    "billed_usage_cost": r["billed_usage_cost"],
                }
                for r in rows
            ])

            # B) Export each immutable billing event at most once per shared
            # dashboard archive. The source event stream is separate from the
            # request-log stream and its mark is acknowledged by the caller.
            events = conn.execute(
                "SELECT * FROM billing_export_events "
                "WHERE id>? AND id<=? ORDER BY id",
                (billing_mark, billing_max_id),
            ).fetchall()
            frozen_charge_count = 0
            for event in events:
                event_dict = dict(event)
                frozen_charge_count += dash_db.record_billing_export_event(
                    event_dict, _billing_event_payload_hash(event_dict))

            conn.commit()
            result = {
                "record_count": len(rows),
                "dashboard_records": dash_count + frozen_charge_count,
                "billing_event_count": len(events),
                "billing_max_id": billing_max_id,
            }
            if return_effective_max:
                result["max_id"] = effective_max_id
            return result
        finally:
            if conn.in_transaction:
                conn.rollback()
            conn.close()

    def cleanup_exported_logs(self, mark: int, max_age_days: int = 30) -> int:
        """Delete archived request_log rows older than *max_age_days*.

        Only rows with id <= mark are deleted — those are the rows already
        counted into the archive (the high-water mark advances only after a
        successful upload). Rows with id > mark (never exported) are kept
        forever: a failed transaction never advances the mark, so nothing is
        ever lost.
        """
        conn = self._connect()
        try:
            cursor = conn.execute(
                "DELETE FROM request_log "
                "WHERE id <= ? AND requested_at < datetime('now', '-' || ? || ' days')",
                (mark, str(max_age_days)),
            )
            conn.commit()
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            if version // 10000 >= 1:
                conn.execute("PRAGMA incremental_vacuum(256)")
            return cursor.rowcount
        finally:
            conn.close()

    def get_export_mark(self) -> int:
        """Read the sync high-water mark (last successfully exported log id)."""
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT value FROM sync_state WHERE key = 'last_exported_log_id'"
            ).fetchone()
            return int(row["value"]) if row else 0
        finally:
            conn.close()

    def get_billing_export_mark(self) -> int:
        """Read the independent immutable-billing export high-water mark."""
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT value FROM sync_state "
                "WHERE key='last_exported_billing_event_id'"
            ).fetchone()
            return int(row["value"]) if row else 0
        finally:
            conn.close()

    def get_max_billing_event_id(self) -> int:
        """Return the export upper bound after materialization."""
        conn = self._connect()
        try:
            return int(conn.execute(
                "SELECT COALESCE(MAX(id),0) FROM billing_export_events"
            ).fetchone()[0])
        finally:
            conn.close()

    def set_export_marks(self, max_log_id: int,
                         max_billing_event_id: int | None = None) -> None:
        """Atomically acknowledge request and billing export streams."""
        conn = self._connect()
        try:
            values = [("last_exported_log_id", str(max_log_id))]
            if max_billing_event_id is not None:
                values.append(("last_exported_billing_event_id",
                               str(max_billing_event_id)))
            conn.executemany(
                "INSERT OR REPLACE INTO sync_state(key,value) VALUES(?,?)",
                values,
            )
            conn.commit()
        finally:
            conn.close()

    def get_max_log_id(self) -> int:
        """Current max request_log id (upper bound for the next export batch)."""
        conn = self._connect()
        try:
            return conn.execute("SELECT COALESCE(MAX(id), 0) FROM request_log").fetchone()[0]
        finally:
            conn.close()
