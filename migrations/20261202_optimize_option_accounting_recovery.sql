-- TASK-20261202: eliminate statement timeouts (57014) in option accounting recovery.
--
-- Root cause:
--   `list_incomplete_option_accounting` and `sync_option_reference_ml_label`
--   compared `m.trade_id::text = t.id::text` (and `m.trade_id::text = p_trade_id::text`),
--   which prevented PostgreSQL from using any btree index on `ml_collection(trade_id)`.
--   Because `ml_collection` records a wide (~50+ column) snapshot every minute and
--   the subquery runs `to_jsonb(m)` inside `NOT EXISTS`, every closed trade forced a
--   full sequential scan of `ml_collection`.
--
-- Fix (idempotent, zero data changes; apply outside 09:15-15:40 IST market hours
-- since plain CREATE INDEX takes a brief SHARE lock on ml_collection/trade_analytics):
--   1. Create a narrow partial index on `public.ml_collection (trade_id)` where
--      `trade_id IS NOT NULL` (only trade-linked snapshots are indexed).
--   2. Create a partial index on `public.trade_analytics (exit_timestamp, id)` for
--      closed `one_lot_reference_v1` option-trailing rows.
--   3. Replace `m.trade_id::text = ...::text` with native `uuid` equality
--      (`m.trade_id = t.id` and `m.trade_id = p_trade_id`) in both RPCs so
--      PostgreSQL performs an index lookup per trade instead of scanning `ml_collection`.

CREATE INDEX IF NOT EXISTS idx_ml_collection_trade_id_not_null
    ON public.ml_collection (trade_id)
    WHERE trade_id IS NOT NULL;

CREATE INDEX IF NOT EXISTS idx_trade_analytics_closed_option_trailing
    ON public.trade_analytics (exit_timestamp, id)
    WHERE result_state IS NOT NULL
      AND result_state <> 'OPEN'
      AND market_context->'option_trailing'->>'phase' = 'CLOSED'
      AND market_context->'option_trailing'->>'accounting_formula_version' = 'one_lot_reference_v1';

CREATE OR REPLACE FUNCTION public.sync_option_reference_ml_label(p_trade_id uuid)
RETURNS jsonb LANGUAGE plpgsql SECURITY INVOKER SET search_path = '' AS $$
DECLARE
    v_active public.active_trades%ROWTYPE;
    v_analytics public.trade_analytics%ROWTYPE;
    v_option jsonb;
    v_signal_uuid text;
    v_signal_id text;
    v_count integer;
BEGIN
    SELECT * INTO STRICT v_active FROM public.active_trades WHERE id = p_trade_id FOR UPDATE;
    SELECT * INTO STRICT v_analytics FROM public.trade_analytics WHERE id = p_trade_id FOR UPDATE;
    v_option := v_analytics.market_context->'option_trailing';
    IF v_active.state NOT IN ('CLOSED', 'STOPPED_OUT')
       OR v_analytics.result_state IS NULL OR v_analytics.result_state = 'OPEN'
       OR v_option->>'phase' IS DISTINCT FROM 'CLOSED'
       OR COALESCE(v_option->>'policy_version', '') NOT IN ('option_atr_v1', 'option_premium_protection_v2')
       OR v_option->>'accounting_formula_version' IS DISTINCT FROM 'one_lot_reference_v1' THEN
        RAISE EXCEPTION 'ML label sync requires a closed one-lot reference trade';
    END IF;
    v_signal_uuid := COALESCE(pg_catalog.to_jsonb(v_analytics)->>'signal_uuid',
                              pg_catalog.to_jsonb(v_active)->>'signal_uuid');
    v_signal_id := COALESCE(pg_catalog.to_jsonb(v_analytics)->>'signal_id',
                            pg_catalog.to_jsonb(v_active)->>'signal_id');
    UPDATE public.ml_collection AS m SET
        trade_outcome = COALESCE(m.trade_outcome, v_analytics.result_state),
        trade_score = COALESCE(m.trade_score, v_analytics.score),
        trade_pnl = COALESCE(m.trade_pnl, v_analytics.pnl_points)
    WHERE m.trade_id = p_trade_id
      AND CASE WHEN v_signal_uuid IS NOT NULL THEN pg_catalog.to_jsonb(m)->>'signal_uuid' = v_signal_uuid
               WHEN v_signal_id IS NOT NULL THEN pg_catalog.to_jsonb(m)->>'signal_id' = v_signal_id
               ELSE true END
      AND (m.trade_outcome IS NULL OR m.trade_outcome = v_analytics.result_state)
      AND (m.trade_score IS NULL OR m.trade_score = v_analytics.score)
      AND (m.trade_pnl IS NULL OR (v_analytics.pnl_points IS NOT NULL AND m.trade_pnl = v_analytics.pnl_points))
      AND (m.trade_outcome IS NULL OR m.trade_score IS NULL
           OR (m.trade_pnl IS NULL AND v_analytics.pnl_points IS NOT NULL));
    GET DIAGNOSTICS v_count = ROW_COUNT;
    RETURN pg_catalog.jsonb_build_object('success', true, 'matched', v_count);
END;
$$;
REVOKE ALL ON FUNCTION public.sync_option_reference_ml_label(uuid) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.sync_option_reference_ml_label(uuid) TO service_role;

CREATE OR REPLACE FUNCTION public.list_incomplete_option_accounting(
    p_limit integer DEFAULT 100, p_offset integer DEFAULT 0
) RETURNS jsonb LANGUAGE plpgsql SECURITY INVOKER SET search_path = '' AS $$
DECLARE
    v_rows jsonb;
BEGIN
    IF p_limit IS NULL OR p_limit < 1 OR p_limit > 500 OR p_offset IS NULL OR p_offset < 0 THEN
        RAISE EXCEPTION 'Recovery page requires limit 1..500 and non-negative offset';
    END IF;
    SELECT COALESCE(pg_catalog.jsonb_agg(page.record ORDER BY page.exit_timestamp NULLS LAST, page.id), '[]'::jsonb)
    INTO v_rows FROM (
        SELECT a.id, t.exit_timestamp, pg_catalog.jsonb_build_object(
            'active_trade', pg_catalog.to_jsonb(a), 'option_trailing', t.market_context->'option_trailing',
            'score', t.score, 'result_state', t.result_state, 'exit_timestamp', t.exit_timestamp,
            'pnl_points', t.pnl_points, 'option_pnl_points', t.option_pnl_points) AS record
        FROM public.trade_analytics t JOIN public.active_trades a ON a.id = t.id
        WHERE a.state IN ('CLOSED', 'STOPPED_OUT') AND t.result_state IS NOT NULL AND t.result_state <> 'OPEN'
          AND t.market_context->'option_trailing'->>'phase' = 'CLOSED'
          AND t.market_context->'option_trailing'->>'policy_version' IN
              ('option_atr_v1', 'option_premium_protection_v2')
          AND t.market_context->'option_trailing'->>'accounting_formula_version' = 'one_lot_reference_v1'
          AND pg_catalog.jsonb_typeof(t.market_context->'option_trailing'->'accounting') = 'object'
          AND (
              t.pnl_points IS NULL OR t.option_pnl_points IS NULL
              OR t.market_context #>> '{option_trailing,accounting,legs,EXIT,spot_price}' IS NULL
              OR t.market_context #>> '{option_trailing,accounting,legs,EXIT,option_price}' IS NULL
              OR t.market_context #>> '{option_trailing,original_option_entry}' IS NULL
              OR (COALESCE((t.market_context #>> '{option_trailing,highest_milestone}')::integer, 0) >= 1 AND (
                  t.market_context #>> '{option_trailing,accounting,legs,T1,spot_price}' IS NULL OR
                  t.market_context #>> '{option_trailing,accounting,legs,T1,option_price}' IS NULL))
              OR (COALESCE((t.market_context #>> '{option_trailing,highest_milestone}')::integer, 0) >= 2 AND (
                  t.market_context #>> '{option_trailing,accounting,legs,T2,spot_price}' IS NULL OR
                  t.market_context #>> '{option_trailing,accounting,legs,T2,option_price}' IS NULL))
              OR NOT EXISTS (
                  SELECT 1 FROM public.ml_collection m
                  WHERE m.trade_id = t.id
                    AND CASE
                        WHEN COALESCE(pg_catalog.to_jsonb(t)->>'signal_uuid', pg_catalog.to_jsonb(a)->>'signal_uuid') IS NOT NULL
                        THEN pg_catalog.to_jsonb(m)->>'signal_uuid' = COALESCE(pg_catalog.to_jsonb(t)->>'signal_uuid', pg_catalog.to_jsonb(a)->>'signal_uuid')
                        WHEN COALESCE(pg_catalog.to_jsonb(t)->>'signal_id', pg_catalog.to_jsonb(a)->>'signal_id') IS NOT NULL
                        THEN pg_catalog.to_jsonb(m)->>'signal_id' = COALESCE(pg_catalog.to_jsonb(t)->>'signal_id', pg_catalog.to_jsonb(a)->>'signal_id')
                        ELSE true END
                    AND m.trade_outcome = t.result_state
                    AND m.trade_score IS NOT DISTINCT FROM t.score
                    AND m.trade_pnl IS NOT DISTINCT FROM t.pnl_points
              )
          )
        ORDER BY t.exit_timestamp NULLS LAST, a.id LIMIT p_limit OFFSET p_offset
    ) page;
    RETURN v_rows;
END;
$$;
REVOKE ALL ON FUNCTION public.list_incomplete_option_accounting(integer, integer) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.list_incomplete_option_accounting(integer, integer) TO service_role;
