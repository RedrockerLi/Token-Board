-- Token-Board V2.13: add pricing_rules.model_alias, request_log.original_model,
-- and missing-FX pending repricing support.
--
-- A pricing rule may now define an optional ``model_alias`` to unify equivalent
-- model variants (such as AGY reasoning tiers) into a single canonical
-- ``request_log.model`` at write time while keeping the pre-rename string in
-- ``request_log.original_model`` for later receipt-repair repricing.
--
-- Rule selection is decoupled from FX availability: the highest-priority rule
-- matching the model always wins (never falling through to a lower-priority
-- fallback rule such as '*' when FX is missing), applies its ``model_alias``
-- immediately, and leaves non-CNY rows without a usable ``fx_rates`` row in
-- ``pricing_status='pending'`` with zero cost until FX is fetched and repriced.
-- Existing rows in both tables remain untouched.

ALTER TABLE pricing_rules ADD COLUMN model_alias TEXT;
ALTER TABLE request_log ADD COLUMN original_model TEXT;

DROP TRIGGER IF EXISTS price_usage_event;
DROP TRIGGER IF EXISTS reprice_usage_event;

CREATE TRIGGER price_usage_event AFTER INSERT ON request_log
WHEN NEW.pricing_status='pending'
BEGIN
  UPDATE request_log SET
    model=COALESCE((
      SELECT NULLIF(TRIM(pr.model_alias),'')
      FROM pricing_rules pr
      WHERE LOWER(NEW.model) GLOB LOWER(pr.model_pattern)
      ORDER BY pr.priority,pr.id LIMIT 1
    ),NEW.model),
    original_model=CASE
      WHEN COALESCE((
        SELECT NULLIF(TRIM(pr.model_alias),'')
        FROM pricing_rules pr
        WHERE LOWER(NEW.model) GLOB LOWER(pr.model_pattern)
        ORDER BY pr.priority,pr.id LIMIT 1
      ),NEW.model)!=NEW.model
      THEN COALESCE(NEW.original_model,NEW.model)
      ELSE NEW.original_model
    END,
    pricing_status=CASE
      WHEN NOT EXISTS(
        SELECT 1 FROM pricing_rules pr
        WHERE LOWER(NEW.model) GLOB LOWER(pr.model_pattern)
      ) THEN 'unrated'
      WHEN (
        SELECT CASE WHEN pr.currency='CNY' OR EXISTS(
          SELECT 1 FROM fx_rates fx WHERE fx.base_currency=pr.currency
          AND fx.quote_currency='CNY' AND fx.date<=date(NEW.requested_at)
        ) THEN 1 ELSE 0 END
        FROM pricing_rules pr
        WHERE LOWER(NEW.model) GLOB LOWER(pr.model_pattern)
        ORDER BY pr.priority,pr.id LIMIT 1
      )=1 THEN 'rated'
      ELSE 'pending'
    END,
    equivalent_cost=COALESCE((
      SELECT ((max(NEW.prompt_tokens-NEW.cache_read_tokens,0)/1000000.0)
          *COALESCE(t.input_price,pr.input_price)
        +(NEW.cache_read_tokens/1000000.0)*COALESCE(t.cache_read_price,pr.cache_read_price)
        +(NEW.completion_tokens/1000000.0)*COALESCE(t.output_price,pr.output_price))
      *COALESCE((SELECT ps.multiplier FROM pricing_slots ps
        WHERE ps.pricing_rule_id=pr.id
          AND (
            (ps.start_minute<=ps.end_minute
             AND CAST(strftime('%s',NEW.requested_at) AS INTEGER)%86400/60>=ps.start_minute
             AND CAST(strftime('%s',NEW.requested_at) AS INTEGER)%86400/60<ps.end_minute)
            OR
            (ps.start_minute>ps.end_minute
             AND (CAST(strftime('%s',NEW.requested_at) AS INTEGER)%86400/60>=ps.start_minute
                  OR CAST(strftime('%s',NEW.requested_at) AS INTEGER)%86400/60<ps.end_minute))
          )
        ORDER BY ps.id LIMIT 1),1.0)
      *CASE WHEN pr.currency='CNY' THEN 1.0 ELSE (
        SELECT fx.rate FROM fx_rates fx WHERE fx.base_currency=pr.currency
        AND fx.quote_currency='CNY' AND fx.date<=date(NEW.requested_at)
        ORDER BY fx.date DESC LIMIT 1) END
      FROM pricing_rules pr
      LEFT JOIN pricing_length_tiers t ON t.pricing_rule_id=pr.id
       AND t.threshold_tokens=(SELECT max(t2.threshold_tokens)
          FROM pricing_length_tiers t2 WHERE t2.pricing_rule_id=pr.id
          AND NEW.prompt_tokens>=t2.threshold_tokens)
      WHERE LOWER(NEW.model) GLOB LOWER(pr.model_pattern)
      ORDER BY pr.priority,pr.id LIMIT 1
    ),0)
  WHERE id=NEW.id;
  UPDATE request_log SET billed_usage_cost=CASE WHEN pricing_status='rated' AND EXISTS(
    SELECT 1 FROM billing_contracts bc WHERE bc.account_id=NEW.account_id
      AND bc.charge_type='metered' AND bc.valid_from<=NEW.requested_at
      AND (bc.ends_at IS NULL OR bc.ends_at>NEW.requested_at)
  ) THEN equivalent_cost ELSE 0 END WHERE id=NEW.id;
END;

CREATE TRIGGER reprice_usage_event
AFTER UPDATE OF prompt_tokens,completion_tokens,cache_read_tokens,total_tokens
ON request_log
WHEN NEW.pricing_status='pending'
BEGIN
  UPDATE request_log SET
    pricing_status=CASE
      WHEN NOT EXISTS(
        SELECT 1 FROM pricing_rules pr
        WHERE LOWER(COALESCE(NEW.original_model,NEW.model)) GLOB LOWER(pr.model_pattern)
      ) THEN 'unrated'
      WHEN (
        SELECT CASE WHEN pr.currency='CNY' OR EXISTS(
          SELECT 1 FROM fx_rates fx WHERE fx.base_currency=pr.currency
          AND fx.quote_currency='CNY' AND fx.date<=date(NEW.requested_at)
        ) THEN 1 ELSE 0 END
        FROM pricing_rules pr
        WHERE LOWER(COALESCE(NEW.original_model,NEW.model)) GLOB LOWER(pr.model_pattern)
        ORDER BY pr.priority,pr.id LIMIT 1
      )=1 THEN 'rated'
      ELSE 'pending'
    END,
    equivalent_cost=COALESCE((
      SELECT ((max(NEW.prompt_tokens-NEW.cache_read_tokens,0)/1000000.0)
          *COALESCE(t.input_price,pr.input_price)
        +(NEW.cache_read_tokens/1000000.0)*COALESCE(t.cache_read_price,pr.cache_read_price)
        +(NEW.completion_tokens/1000000.0)*COALESCE(t.output_price,pr.output_price))
      *COALESCE((SELECT ps.multiplier FROM pricing_slots ps
        WHERE ps.pricing_rule_id=pr.id
          AND (
            (ps.start_minute<=ps.end_minute
             AND CAST(strftime('%s',NEW.requested_at) AS INTEGER)%86400/60>=ps.start_minute
             AND CAST(strftime('%s',NEW.requested_at) AS INTEGER)%86400/60<ps.end_minute)
            OR
            (ps.start_minute>ps.end_minute
             AND (CAST(strftime('%s',NEW.requested_at) AS INTEGER)%86400/60>=ps.start_minute
                  OR CAST(strftime('%s',NEW.requested_at) AS INTEGER)%86400/60<ps.end_minute))
          )
        ORDER BY ps.id LIMIT 1),1.0)
      *CASE WHEN pr.currency='CNY' THEN 1.0 ELSE (
        SELECT fx.rate FROM fx_rates fx WHERE fx.base_currency=pr.currency
        AND fx.quote_currency='CNY' AND fx.date<=date(NEW.requested_at)
        ORDER BY fx.date DESC LIMIT 1) END
      FROM pricing_rules pr
      LEFT JOIN pricing_length_tiers t ON t.pricing_rule_id=pr.id
       AND t.threshold_tokens=(SELECT max(t2.threshold_tokens)
          FROM pricing_length_tiers t2 WHERE t2.pricing_rule_id=pr.id
          AND NEW.prompt_tokens>=t2.threshold_tokens)
      WHERE LOWER(COALESCE(NEW.original_model,NEW.model)) GLOB LOWER(pr.model_pattern)
      ORDER BY pr.priority,pr.id LIMIT 1
    ),0)
  WHERE id=NEW.id;
  UPDATE request_log SET billed_usage_cost=CASE WHEN pricing_status='rated' AND EXISTS(
    SELECT 1 FROM billing_contracts bc WHERE bc.account_id=NEW.account_id
      AND bc.charge_type='metered' AND bc.valid_from<=NEW.requested_at
      AND (bc.ends_at IS NULL OR bc.ends_at>NEW.requested_at)
  ) THEN equivalent_cost ELSE 0 END WHERE id=NEW.id;
END;
