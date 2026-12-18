"""ProxyDatabase methods for ProxyPricingMixin."""

import math

from app.core import sqlite_runtime
from app.db.proxy.billing_pending import ensure_fx_with_backoff


def reprice_pending_fx_usage(db_path: str, *,
                             respect_backoff: bool = False) -> int:
    """Fetch missing FX rates for pending request_log rows and reprice them.

    FX HTTP fetches run outside any SQLite write transaction so the database
    write lock is never held across network I/O; the actual price computation
    always delegates to SQLite's ``reprice_usage_event`` trigger.
    """
    conn = sqlite_runtime.connect(db_path, "billing_write")
    try:
        if conn.execute(
            "SELECT 1 FROM request_log WHERE pricing_status='pending' LIMIT 1"
        ).fetchone() is None:
            return 0

        pending_rows = conn.execute(
            "SELECT date(r.requested_at) AS req_date,"
            " (SELECT pr.currency FROM pricing_rules pr"
            "  WHERE LOWER(COALESCE(r.original_model,r.model))"
            "        GLOB LOWER(pr.model_pattern)"
            "  ORDER BY pr.priority,pr.id LIMIT 1) AS rule_currency "
            "FROM request_log r "
            "WHERE r.pricing_status='pending'"
        ).fetchall()

        seen: set[tuple[str, str]] = set()
        for row in pending_rows:
            currency = row["rule_currency"]
            req_date = row["req_date"]
            if currency != "USD" or not req_date:
                continue
            key = (currency, str(req_date))
            if key in seen:
                continue
            seen.add(key)
            ensure_fx_with_backoff(
                conn, currency, str(req_date),
                respect_backoff=respect_backoff,
            )

        with sqlite_runtime.transaction(conn, "immediate"):
            cursor = conn.execute(
                "UPDATE request_log SET prompt_tokens=prompt_tokens "
                "WHERE pricing_status='pending' AND ("
                "  NOT EXISTS("
                "    SELECT 1 FROM pricing_rules pr "
                "    WHERE LOWER(COALESCE(request_log.original_model,request_log.model)) "
                "          GLOB LOWER(pr.model_pattern)"
                "  ) OR EXISTS("
                "    SELECT 1 FROM pricing_rules pr "
                "    WHERE pr.id=("
                "      SELECT p0.id FROM pricing_rules p0 "
                "      WHERE LOWER(COALESCE(request_log.original_model,request_log.model)) "
                "            GLOB LOWER(p0.model_pattern) "
                "      ORDER BY p0.priority,p0.id LIMIT 1"
                "    ) AND (pr.currency='CNY' OR EXISTS("
                "      SELECT 1 FROM fx_rates fx "
                "      WHERE fx.base_currency=pr.currency "
                "        AND fx.quote_currency='CNY' "
                "        AND fx.date<=date(request_log.requested_at)"
                "    ))"
                "  )"
                ")"
            )
            return max(cursor.rowcount, 0)
    finally:
        conn.close()



class ProxyPricingMixin:
    _TIMEOUT_GROUPS = ("anthropic", "openai_responses", "openai", "google")
    _TIMEOUT_FIELDS = ("streaming_first_byte_timeout",
                       "streaming_idle_timeout",
                       "non_streaming_timeout")
    _LENGTH_PRICE_FIELDS = ("input_price", "cache_read_price", "output_price")

    def get_pricing(self) -> list[dict]:
        conn = self._connect()
        try:
            rows = conn.execute(
                    "SELECT id,model_pattern,model_alias,input_price,output_price,"
                    "cache_read_price,currency FROM pricing_rules "
                    "ORDER BY priority,id"
                ).fetchall()
            result = []
            for row in rows:
                item = dict(row)
                item["slots"] = [dict(slot) for slot in conn.execute(
                    "SELECT id,start_minute,end_minute,multiplier FROM pricing_slots "
                    "WHERE pricing_rule_id=? ORDER BY id", (row["id"],))]
                item["length_tiers"] = [dict(tier) for tier in conn.execute(
                    "SELECT threshold_tokens,input_price,cache_read_price,output_price "
                    "FROM pricing_length_tiers WHERE pricing_rule_id=? "
                    "ORDER BY threshold_tokens", (row["id"],))]
                result.append(item)
            return result
        finally:
            conn.close()

    @staticmethod
    def _normalize_model_alias(model_pattern: str, raw_alias) -> str | None:
        """Trim and validate an optional canonical model alias."""
        if raw_alias is None:
            return None
        if not isinstance(raw_alias, str):
            raise TypeError("model_alias 必须是字符串")
        alias = raw_alias.strip()
        if not alias:
            return None
        if str(model_pattern or "").strip() == "*":
            raise ValueError("全局兜底规则 '*' 不能设置模型重命名")
        if alias.lower() == "unknown":
            raise ValueError("模型重命名不能为 'unknown'")
        return alias

    def reprice_pending_fx_usage(self, *, respect_backoff: bool = False) -> int:
        """Fetch missing FX rates for pending usage rows and reprice them."""
        return reprice_pending_fx_usage(
            self.db_path, respect_backoff=respect_backoff)

    @classmethod
    def _validate_length_tiers(cls, tiers) -> list[dict]:
        """Normalize and validate input-length price overrides.

        The API stores canonical token counts.  Each nullable price is an
        explicit inheritance marker; zero is a valid override and must not be
        confused with an omitted field.
        """
        if not isinstance(tiers, list):
            raise TypeError("length_tiers 必须是数组")

        normalized = []
        seen_thresholds = set()
        for index, tier in enumerate(tiers, start=1):
            if not isinstance(tier, dict):
                raise TypeError(f"第 {index} 个条件档必须是对象")
            threshold = tier.get("threshold_tokens")
            if (isinstance(threshold, bool) or not isinstance(threshold, int)
                    or threshold <= 0):
                raise ValueError(f"第 {index} 个条件档的门槛必须是大于 0 的整数 token")
            if threshold in seen_thresholds:
                raise ValueError(f"条件档门槛不能重复: {threshold} tokens")
            seen_thresholds.add(threshold)

            values = {"threshold_tokens": threshold}
            has_override = False
            for field in cls._LENGTH_PRICE_FIELDS:
                value = tier.get(field)
                if value is None:
                    values[field] = None
                    continue
                if isinstance(value, bool):
                    raise TypeError(f"第 {index} 个条件档的 {field} 必须是数字")
                try:
                    number = float(value)
                except (TypeError, ValueError):
                    raise ValueError(f"第 {index} 个条件档的 {field} 必须是数字")
                if not math.isfinite(number) or number < 0:
                    raise ValueError(f"第 {index} 个条件档的 {field} 必须是非负有限数字")
                values[field] = number
                has_override = True
            if not has_override:
                raise ValueError(f"第 {index} 个条件档至少要覆盖一个价格字段")
            normalized.append(values)

        return sorted(normalized, key=lambda tier: tier["threshold_tokens"])

    @staticmethod
    def _insert_pricing_slots_for_rule(conn, rule_id: int, slots) -> None:
        if not slots:
            return
        for s in slots:
            conn.execute(
                "INSERT INTO pricing_slots"
                "(pricing_rule_id,start_minute,end_minute,multiplier) VALUES(?,?,?,?)",
                (rule_id, int(s["start_minute"]), int(s["end_minute"]),
                 float(s.get("multiplier", 1.0))),
            )

    @staticmethod
    def _insert_pricing_length_tiers(conn, rule_id: int, tiers) -> None:
        if not tiers:
            return
        conn.executemany(
            "INSERT INTO pricing_length_tiers"
            "(pricing_rule_id,threshold_tokens,input_price,cache_read_price,output_price) "
            "VALUES(?,?,?,?,?)",
            [(rule_id, tier["threshold_tokens"], tier["input_price"],
              tier["cache_read_price"], tier["output_price"])
             for tier in tiers],
        )

    def create_pricing(self, data: dict) -> int:
        conn = self._connect()
        try:
            currency = data.get("currency", "CNY")
            if currency not in ("CNY", "USD"):
                raise ValueError("币种必须是 CNY / USD")
            model_alias = self._normalize_model_alias(
                data["model_pattern"], data.get("model_alias"))
            length_tiers = self._validate_length_tiers(
                data["length_tiers"]) if "length_tiers" in data else []
            input_price = data["input_price"]
            cache_read_price = data.get("cache_read_price")
            if cache_read_price is None:
                cache_read_price = input_price
            priority = conn.execute(
                "SELECT COALESCE(max(priority),-1)+1 FROM pricing_rules"
            ).fetchone()[0]
            pid = conn.execute(
                "INSERT INTO pricing_rules"
                "(model_pattern,model_alias,priority,input_price,cache_read_price,output_price,currency) "
                "VALUES(?,?,?,?,?,?,?)",
                (data["model_pattern"], model_alias, priority, input_price,
                 cache_read_price, data["output_price"], currency),
            ).lastrowid
            self._insert_pricing_slots_for_rule(conn, pid, data.get("slots"))
            self._insert_pricing_length_tiers(conn, pid, length_tiers)
            conn.commit()
            return pid
        finally:
            conn.close()

    def update_pricing(self, pricing_id: int, data: dict) -> bool:
        conn = self._connect()
        try:
            current = conn.execute(
                "SELECT * FROM pricing_rules WHERE id=?", (pricing_id,)
            ).fetchone()
            if current is None:
                return False
            currency = data.get("currency", current["currency"])
            if currency not in ("CNY", "USD"):
                raise ValueError("币种必须是 CNY / USD")
            length_tiers = None
            if "length_tiers" in data:
                length_tiers = self._validate_length_tiers(data["length_tiers"])
            fields = []
            values = []
            effective_pattern = (data["model_pattern"]
                                 if "model_pattern" in data
                                 else current["model_pattern"])
            if "model_pattern" in data:
                fields.append("model_pattern=?")
                values.append(data["model_pattern"])
            if "model_alias" in data:
                fields.append("model_alias=?")
                values.append(self._normalize_model_alias(
                    effective_pattern, data["model_alias"]))
            elif "model_pattern" in data:
                self._normalize_model_alias(
                    effective_pattern, current["model_alias"])
            for field in ("input_price", "cache_read_price", "output_price", "currency"):
                if field in data:
                    fields.append(f"{field}=?")
                    value = data[field]
                    if field == "cache_read_price" and value is None:
                        value = data.get("input_price", current["input_price"])
                    values.append(value)
            if fields:
                conn.execute(
                    f"UPDATE pricing_rules SET {','.join(fields)} WHERE id=?",
                    (*values, pricing_id),
                )
            if "slots" in data:
                conn.execute("DELETE FROM pricing_slots WHERE pricing_rule_id=?", (pricing_id,))
                self._insert_pricing_slots_for_rule(conn, pricing_id, data["slots"])
            if length_tiers is not None:
                conn.execute(
                    "DELETE FROM pricing_length_tiers WHERE pricing_rule_id=?",
                    (pricing_id,),
                )
                self._insert_pricing_length_tiers(conn, pricing_id, length_tiers)
            if not fields and "slots" not in data and "length_tiers" not in data:
                return False
            conn.commit()
            return True
        finally:
            conn.close()

    def delete_pricing(self, pricing_id: int) -> bool:
        conn = self._connect()
        try:
            conn.execute("DELETE FROM pricing_rules WHERE id=?", (pricing_id,))
            conn.commit()
            return conn.total_changes > 0
        finally:
            conn.close()

    def reorder_pricing_order(self, pricing_ids: list[int]) -> bool:
        """Persist the complete active pricing-rule order atomically."""
        if not isinstance(pricing_ids, list):
            raise TypeError("ids 必须是数组")
        if any(isinstance(pid, bool) or not isinstance(pid, int)
               for pid in pricing_ids):
            raise TypeError("ids 必须只包含整数")
        if len(set(pricing_ids)) != len(pricing_ids):
            raise ValueError("ids 不能包含重复条目")

        conn = self._connect()
        try:
            rows = conn.execute(
                "SELECT id,priority FROM pricing_rules ORDER BY priority,id"
            ).fetchall()
            current_ids = [row["id"] for row in rows]
            if set(pricing_ids) != set(current_ids):
                raise ValueError("排序列表已过期，请刷新后重试")
            if pricing_ids == current_ids:
                return True

            # Move every rule to a collision-free temporary range first.  The
            # table only guarantees uniqueness per pattern, so a two-phase
            # update is required even when the final order is a permutation.
            all_rows = conn.execute(
                "SELECT id FROM pricing_rules ORDER BY id"
            ).fetchall()
            minimum = conn.execute(
                "SELECT COALESCE(MIN(priority),0) FROM pricing_rules"
            ).fetchone()[0]
            temporary_base = minimum - len(all_rows) - 1
            for offset, row in enumerate(all_rows):
                conn.execute(
                    "UPDATE pricing_rules SET priority=? WHERE id=?",
                    (temporary_base - offset, row["id"]),
                )

            for priority, pricing_id in enumerate(pricing_ids):
                conn.execute(
                    "UPDATE pricing_rules SET priority=? WHERE id=?",
                    (priority, pricing_id),
                )
            conn.commit()
            return True
        finally:
            conn.close()

    def get_timeout_config(self) -> list[dict]:
        """All proxy_timeout_config rows (one per client wire format)."""
        conn = self._connect()
        try:
            rows = conn.execute(
                "SELECT CASE endpoint_kind WHEN 'messages' THEN 'anthropic' "
                "WHEN 'responses' THEN 'openai_responses' "
                "WHEN 'generate' THEN 'google' ELSE 'openai' END app_type,"
                "streaming_first_byte_timeout,streaming_idle_timeout,non_streaming_timeout "
                "FROM proxy_timeout_config WHERE endpoint_kind IN "
                "('messages','responses','chat','generate') "
                "ORDER BY endpoint_kind"
            ).fetchall()
            return [dict(row) for row in rows]
        finally:
            conn.close()

    def update_timeout_config(self, app_type: str, data: dict) -> bool:
        """Validate and upsert one timeout group (all three fields required).

        Ranges mirror cc-switch's UI: first-byte 1-120, idle 0-600 (0 = disabled),
        non-streaming 60-1200.  Raises ValueError on invalid input.
        """
        if app_type not in self._TIMEOUT_GROUPS:
            raise ValueError(f"未知的线格式分组: {app_type}")
        values = {}
        for key in self._TIMEOUT_FIELDS:
            if key not in data:
                raise ValueError(f"缺少字段: {key}")
            try:
                v = int(data[key])
            except (TypeError, ValueError):
                raise ValueError(f"{key} 必须是整数")
            if key == "streaming_first_byte_timeout":
                if not (1 <= v <= 120):
                    raise ValueError("流式首字节超时范围 1-120 秒")
            elif key == "streaming_idle_timeout":
                if not (0 <= v <= 600):
                    raise ValueError("流式静默超时范围 0-600 秒（0=禁用）")
            else:
                if not (60 <= v <= 1200):
                    raise ValueError("非流式超时范围 60-1200 秒")
            values[key] = v
        conn = self._connect()
        try:
            conn.execute(
                "INSERT INTO proxy_timeout_config"
                "(endpoint_kind,streaming_first_byte_timeout,streaming_idle_timeout,non_streaming_timeout) "
                "VALUES(?,?,?,?) ON CONFLICT(endpoint_kind) DO UPDATE SET "
                "streaming_first_byte_timeout=excluded.streaming_first_byte_timeout,"
                "streaming_idle_timeout=excluded.streaming_idle_timeout,"
                "non_streaming_timeout=excluded.non_streaming_timeout",
                ({"anthropic": "messages", "openai_responses": "responses",
                  "openai": "chat", "google": "generate"}[app_type], values["streaming_first_byte_timeout"],
                 values["streaming_idle_timeout"], values["non_streaming_timeout"]),
            )
            conn.commit()
            return conn.total_changes > 0
        finally:
            conn.close()
