"""ProxyDatabase methods for ProxyBillingReadMixin."""

from app.core.time import format_utc, utc_now
from app.db.proxy.common import timedelta
from app.services.billing_report import (
    _agent_charge_sql,
    _proxy_charge_sql,
    attributed_request_sql,
)


def _filter_bound(value: str | None, *, end: bool = False) -> str | None:
    """Normalize a from/to filter to an ISO UTC timestamp.

    The UI sends ISO UTC timestamps; a bare "YYYY-MM-DD" (legacy callers) is
    expanded to the UTC day boundary so direct ``requested_at`` comparisons
    stay correct.
    """
    if not value:
        return None
    text = str(value).strip()
    if len(text) == 10 and text[4] == "-" and text[7] == "-":
        return text + ("T23:59:59.999Z" if end else "T00:00:00Z")
    return text


class ProxyBillingReadMixin:
    @staticmethod
    def _utc_window(days: int) -> tuple[str, str]:
        now = utc_now()
        return (format_utc(now - timedelta(days=int(days))),
                format_utc(now))

    def get_plan_billing_config(self) -> dict:
        conn = self._connect()
        try:
            row = self._billing_config_conn(conn)
            return {
                "cancellation_mode": row["cancellation_mode"],
                "timezone": "UTC",
            }
        finally:
            conn.close()

    def update_plan_billing_config(self, data: dict) -> bool:
        if "price_change_effective" in data:
            raise ValueError("价格修改统一从下一计费周期生效")
        cancellation = data.get("cancellation_mode")
        if cancellation not in ("immediate", "end_of_period"):
            raise ValueError("删除默认操作必须是 immediate 或 end_of_period")
        conn = self._connect()
        try:
            conn.executemany(
                "INSERT INTO sync_settings(key,value) VALUES(?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                [("billing.cancellation_mode", cancellation)],
            )
            conn.commit()
            return conn.total_changes > 0
        finally:
            conn.close()

    def get_billing_summary(
        self,
        account_id: int | None = None,
        date_from: str | None = None,
        date_to: str | None = None,
        days: int = 30,
    ) -> list[dict]:
        """Aggregated billing by historical identity + model + date.

        Attribution uses ``account_identities`` so rows detached by a
        deletion stay in the report; ``account_id`` is the identity id.
        """
        conn = self._connect()
        try:
            now = utc_now()
            start = (_filter_bound(date_from) or
                     format_utc(now - timedelta(days=int(days))))
            end = _filter_bound(date_to, end=True) or format_utc(now)
            sql = """
                SELECT
                    ai.name AS account_name,
                    ai.id AS account_id,
                    COALESCE(r.agent_software_id,
                             CASE WHEN ai.account_kind='agent'
                                  THEN ai.id END) AS agent_software_id,
                    r.model,
                    date(r.requested_at) AS date,
                    COUNT(*) AS requests,
                    COALESCE(SUM(r.prompt_tokens), 0) AS prompt_tokens,
                    COALESCE(SUM(r.completion_tokens), 0) AS completion_tokens,
                    COALESCE(SUM(r.total_tokens), 0) AS total_tokens,
                    COALESCE(SUM(r.billed_usage_cost), 0) AS cost,
                    COALESCE(SUM(r.equivalent_cost), 0) AS equivalent_cost
                FROM request_log r
            """ + attributed_request_sql("r")
            params = {"start": start, "end": end}
            if account_id:
                sql += " AND ai.id=:account_id"
                params["account_id"] = account_id

            sql += """
                GROUP BY ai.id, r.model, date(r.requested_at)
                ORDER BY date(r.requested_at) DESC, ai.id, r.model
            """
            rows = conn.execute(sql, params).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()

    def get_request_logs(
        self,
        page: int = 1,
        per_page: int = 50,
        account: str | None = None,
        model: str | None = None,
        status: str | None = None,
    ) -> dict:
        """Paginated request log with optional account, model, and status filters."""
        page = max(1, int(page))
        per_page = max(1, min(int(per_page), 200))
        where_clauses: list[str] = []
        params: list[object] = []

        account_text = str(account).strip() if account is not None else ""
        if account_text:
            where_clauses.append(
                "LOWER(COALESCE(ai.name, a.name, 'unknown')) LIKE ?"
            )
            params.append(f"%{account_text.lower()}%")

        model_text = str(model).strip() if model is not None else ""
        if model_text:
            where_clauses.append("LOWER(COALESCE(r.model, '')) LIKE ?")
            params.append(f"%{model_text.lower()}%")

        status_text = str(status).strip().lower() if status is not None else ""
        if status_text == "ok":
            where_clauses.append("r.status_code >= 200 AND r.status_code < 300")
        elif status_text == "error":
            where_clauses.append("(r.status_code < 200 OR r.status_code >= 300)")
        elif status_text.isdigit():
            where_clauses.append("r.status_code = ?")
            params.append(int(status_text))

        where_sql = f" WHERE {' AND '.join(where_clauses)}" if where_clauses else ""
        joins_sql = (
            " FROM request_log r"
            " LEFT JOIN accounts a ON a.id = r.account_id"
            " LEFT JOIN account_identities ai"
            "   ON ai.id=COALESCE(r.account_identity_id,r.account_id)"
        )

        conn = self._connect()
        try:
            conn.execute("BEGIN")
            total = conn.execute(
                f"SELECT COUNT(*){joins_sql}{where_sql}",
                params,
            ).fetchone()[0]
            offset = (page - 1) * per_page
            rows = conn.execute(
                """SELECT
                    r.id, COALESCE(r.account_identity_id,r.account_id) AS account_id, r.agent_software_id,
                    CASE WHEN COALESCE(ai.account_kind,a.account_kind)='agent' THEN 'agent'
                         ELSE r.source_kind END AS source_kind,
                    r.source_kind AS source_kind_raw,
                    COALESCE(ai.name, a.name, 'unknown') AS account_name,
                    r.model, r.prompt_tokens, r.cache_read_tokens,
                    r.completion_tokens,
                    r.total_tokens, r.equivalent_cost AS cost,
                    r.billed_usage_cost, r.pricing_status,
                    r.queue_ms, r.accounting_ms, r.is_streaming,
                    r.status_code, r.ttft_ms, r.generation_ms, r.output_tps,
                    r.upstream_ttft_ms, r.upstream_duration_ms,
                    r.attempt_count, r.fallback_count,
                    r.requested_at"""
                + joins_sql
                + where_sql
                + " ORDER BY r.requested_at DESC, r.id DESC LIMIT ? OFFSET ?",
                [*params, per_page, offset],
            ).fetchall()

            items = [dict(r) for r in rows]
            result = {
                "total": total,
                "page": page,
                "per_page": per_page,
                "total_pages": max(1, (total + per_page - 1) // per_page),
                "items": items,
            }
            conn.commit()
            return result
        finally:
            conn.close()

    def get_daily_billing(self, days: int = 30) -> list[dict]:
        """Daily metered and recurring cost, assigned to period-start dates."""
        conn = self._connect()
        try:
            start, end = self._utc_window(days)
            request_params = {"start": start, "end": end}
            rows = conn.execute("""
                SELECT
                    date(r.requested_at) AS date,
                    ai.id AS account_id,
                    ai.name AS account_name,
                    COALESCE(SUM(r.billed_usage_cost), 0) AS metered_cost,
                    COALESCE(SUM(r.equivalent_cost), 0) AS equivalent_cost,
                    CASE WHEN ai.account_kind='agent' THEN 'agent'
                         WHEN r.billing_unit_id IS NOT NULL THEN 'plan'
                         ELSE 'api' END AS account_type,
                    COUNT(*) AS requests,
                    COALESCE(SUM(r.total_tokens), 0) AS total_tokens
                FROM request_log r
            """ + attributed_request_sql("r") + """
                GROUP BY date(r.requested_at), ai.id
                ORDER BY date, ai.id
            """, request_params).fetchall()
            result = {}
            for row in rows:
                item = dict(row)
                item["recurring_cost"] = 0.0
                item["cost"] = float(item["metered_cost"] or 0)
                result[(item["date"], item["account_id"])] = item

            recurring_queries = (
                """SELECT date(c.period_start) date,ai.id account_id,
                          ai.name account_name,
                          COALESCE(SUM(c.normalized_recurring_cost),0) recurring_cost,
                          'plan' account_type
                """ + _proxy_charge_sql() + """
                   GROUP BY date(c.period_start),ai.id""",
                """SELECT date(charge.period_start) date,ai.id account_id,
                          ai.name account_name,
                          COALESCE(SUM(charge.normalized_recurring_cost),0) recurring_cost,
                          'agent' account_type
                """ + _agent_charge_sql() + """
                   GROUP BY date(charge.period_start),ai.id""",
            )
            for sql in recurring_queries:
                for row in conn.execute(sql, request_params):
                    key = (row["date"], row["account_id"])
                    item = result.setdefault(key, {
                        "date": row["date"], "account_id": row["account_id"],
                        "account_name": row["account_name"],
                        "metered_cost": 0.0, "equivalent_cost": 0.0,
                        "account_type": row["account_type"],
                        "requests": 0, "total_tokens": 0,
                        "recurring_cost": 0.0, "cost": 0.0,
                    })
                    item["recurring_cost"] += float(row["recurring_cost"] or 0)
                    item["cost"] = (float(item.get("metered_cost") or 0) +
                                    float(item["recurring_cost"] or 0))
            return sorted(result.values(), key=lambda row: (row["date"], row["account_id"] or 0))
        finally:
            conn.close()

    def get_daily_billing_by_model(self, days: int = 30) -> list[dict]:
        """Daily traffic with separate actual and API-equivalent cost fields."""
        conn = self._connect()
        try:
            start, end = self._utc_window(days)
            params = {"start": start, "end": end}
            rows = conn.execute("""
                SELECT
                    date(r.requested_at) AS date,
                    COALESCE(SUM(r.prompt_tokens), 0) AS input_tokens,
                    COALESCE(SUM(r.completion_tokens), 0) AS output_tokens,
                    COALESCE(SUM(r.cache_read_tokens), 0) AS cache_hit_tokens,
                    MAX(COALESCE(SUM(r.prompt_tokens), 0) - COALESCE(SUM(r.cache_read_tokens), 0), 0) AS cache_miss_tokens,
                    COUNT(*) AS requests,
                    COALESCE(SUM(r.billed_usage_cost), 0) AS metered_cost,
                    COALESCE(SUM(r.equivalent_cost), 0) AS equivalent_cost
                FROM request_log r
            """ + attributed_request_sql("r") + """
                GROUP BY date(r.requested_at)
                ORDER BY date
            """, params).fetchall()
            result = {row["date"]: dict(row) for row in rows}
            recurring_sql = (
                "SELECT date(c.period_start) date,"
                "COALESCE(SUM(c.normalized_recurring_cost),0) recurring_cost "
                + _proxy_charge_sql() + "GROUP BY date(c.period_start)",
                "SELECT date(charge.period_start) date,"
                "COALESCE(SUM(charge.normalized_recurring_cost),0) recurring_cost "
                + _agent_charge_sql() + "GROUP BY date(charge.period_start)",
            )
            for sql in recurring_sql:
                for row in conn.execute(sql, params):
                    item = result.setdefault(row["date"], {
                        "date": row["date"], "input_tokens": 0,
                        "output_tokens": 0, "cache_hit_tokens": 0,
                        "cache_miss_tokens": 0, "requests": 0,
                        "metered_cost": 0.0, "equivalent_cost": 0.0,
                    })
                    item["recurring_cost"] = (
                        float(item.get("recurring_cost") or 0) +
                        float(row["recurring_cost"] or 0))
            for item in result.values():
                item.setdefault("recurring_cost", 0.0)
                item["cost"] = (float(item.get("metered_cost") or 0) +
                                float(item["recurring_cost"] or 0))
            return [result[key] for key in sorted(result)]
        finally:
            conn.close()
