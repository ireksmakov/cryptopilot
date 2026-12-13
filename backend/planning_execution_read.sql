-- Step 66.5A: narrowly scoped read-only projection of confirmed executions.
-- Install as postgres with psql -X -1 -v ON_ERROR_STOP=1 -f this_file.
-- No direct execution schema grants; no attribution, cancellation or trading writes.
CREATE FUNCTION cryptopilot_planning.execution_summary(p_plan_id uuid)
RETURNS jsonb
LANGUAGE sql STABLE SECURITY DEFINER
SET search_path = pg_catalog
AS $fn$
WITH plan AS (
    SELECT plan_id, snapshot FROM cryptopilot_planning.topup_plans
    WHERE plan_id = p_plan_id
), confirmed AS (
    SELECT f.* FROM cryptopilot_execution.plan_fill_links l
    JOIN cryptopilot_execution.fills f USING (execution_id)
    JOIN plan p ON p.plan_id = l.plan_id
    WHERE l.confirmation = 'owner_confirmed'
), totals AS (
    SELECT asset, count(*) AS fills,
           sum(quote_amount_usdt) AS quote_amount,
           sum(gross_qty) AS gross_qty,
           sum(gross_qty - CASE WHEN fee_asset=asset THEN fee_qty ELSE 0 END) AS net_qty,
           sum(CASE WHEN fee_asset='USDT' THEN fee_qty ELSE 0 END) AS quote_fee
    FROM confirmed GROUP BY asset
), fee_totals AS (
    SELECT asset, fee_asset, sum(fee_qty) AS fee_qty
    FROM confirmed WHERE fee_qty > 0 GROUP BY asset, fee_asset
), fees AS (
    SELECT asset, jsonb_object_agg(fee_asset, fee_qty::text) AS breakdown
    FROM fee_totals GROUP BY asset
), lines AS (
    SELECT x.item->>'asset' AS asset,
           x.item->>'amount_usdt' AS planned_quote_usdt,
           coalesce(t.fills,0) AS confirmed_fills,
           coalesce(t.quote_amount,0)::text AS confirmed_quote_usdt,
           coalesce(t.gross_qty,0)::text AS gross_quantity,
           coalesce(t.net_qty,0)::text AS net_base_quantity,
           coalesce(t.quote_fee,0)::text AS quote_fee_usdt,
           coalesce(f.breakdown,'{}'::jsonb) AS fees_by_currency,
           (x.item->>'amount_usdt')::numeric - coalesce(t.quote_amount,0) AS delta
    FROM plan p CROSS JOIN LATERAL jsonb_array_elements(p.snapshot->'purchases') AS x(item)
    LEFT JOIN totals t ON t.asset=x.item->>'asset'
    LEFT JOIN fees f ON f.asset=x.item->>'asset'
)
SELECT jsonb_build_object(
    'format','cryptopilot.htx.execution-summary.v1',
    'plan_id',p.plan_id,
    'scope','owner_confirmed_links_only',
    'cancelled',EXISTS(SELECT 1 FROM cryptopilot_execution.plan_cancellations c WHERE c.plan_id=p.plan_id),
    'confirmed_fills',(SELECT count(*) FROM confirmed),
    'confirmed_quote_usdt',coalesce((SELECT sum(quote_amount_usdt) FROM confirmed),0)::text,
    'assets',coalesce((SELECT jsonb_agg(
        jsonb_build_object('asset',asset,'planned_quote_usdt',planned_quote_usdt,
          'confirmed_fills',confirmed_fills,'confirmed_quote_usdt',confirmed_quote_usdt,
          'gross_quantity',gross_quantity,'net_base_quantity',net_base_quantity,
          'quote_fee_usdt',quote_fee_usdt,'fees_by_currency',fees_by_currency,
          'planned_minus_confirmed_usdt',delta::text) ORDER BY asset) FROM lines),'[]'::jsonb)
) FROM plan p
$fn$;
ALTER FUNCTION cryptopilot_planning.execution_summary(uuid) OWNER TO postgres;
REVOKE ALL ON FUNCTION cryptopilot_planning.execution_summary(uuid) FROM PUBLIC, cryptopilot;
GRANT EXECUTE ON FUNCTION cryptopilot_planning.execution_summary(uuid) TO cryptopilot;

-- Synthetic test rows never persist.
SAVEPOINT execution_summary_test;
DO $test$
DECLARE
    p uuid := gen_random_uuid();
    f text := '9999999999999999999999999999999999999951';
    g text := '9999999999999999999999999999999999999952';
    h text := '9999999999999999999999999999999999999953';
    r jsonb;
BEGIN
    INSERT INTO cryptopilot_planning.topup_plans
    (plan_id,created_at,source_revision,balance_observed_at,rules_observed_at,
     funding_currency,funding_amount,funding_rate_source,fee_percent,
     additional_minimum_usdt,budget_usdt,planned_spend_usdt,estimated_fee_usdt,
     remaining_usdt,snapshot)
    VALUES(p,clock_timestamp()-interval '2 minutes',0,
     clock_timestamp()-interval '3 minutes',clock_timestamp()-interval '3 minutes',
     'USDT',10,'not_applicable',0.2,0,10,9,0.018,1,
     '{"format":"cryptopilot.htx.topup-plan.v1","targets":{"BTC":"100"},"purchases":[{"asset":"BTC","amount_usdt":"9"}]}'::jsonb);
    r := cryptopilot_planning.execution_summary(p);
    IF (r->>'confirmed_fills')::int IS DISTINCT FROM 0
       OR (r#>>'{assets,0,planned_minus_confirmed_usdt}')::numeric IS DISTINCT FROM 9::numeric
    THEN RAISE EXCEPTION 'Empty summary incorrect'; END IF;
    INSERT INTO cryptopilot_execution.fills
    (execution_id,order_id,asset,executed_at,gross_qty,price_usdt,quote_amount_usdt,fee_qty,fee_asset,source)
    VALUES
    (f,f,'BTC',clock_timestamp()-interval '1 minute',0.0001,50000,5,0.0000002,'BTC','authenticated_htx_api'),
    (g,g,'BTC',clock_timestamp()-interval '1 minute',0.00002,50000,1,0.002,'USDT','authenticated_htx_api'),
    (h,h,'BTC',clock_timestamp()-interval '1 minute',0.00004,50000,2,0,'BTC','authenticated_htx_api');
    PERFORM cryptopilot_execution.confirm_fill(f,p,'synthetic');
    PERFORM cryptopilot_execution.confirm_fill(g,p,'synthetic');
    r := cryptopilot_planning.execution_summary(p);
    IF (r->>'confirmed_fills')::int IS DISTINCT FROM 2
       OR (r->>'confirmed_quote_usdt')::numeric IS DISTINCT FROM 6::numeric
       OR (r#>>'{assets,0,net_base_quantity}')::numeric IS DISTINCT FROM 0.0001198
       OR (r#>>'{assets,0,fees_by_currency,BTC}')::numeric IS DISTINCT FROM 0.0000002
       OR (r#>>'{assets,0,quote_fee_usdt}')::numeric IS DISTINCT FROM 0.002
       OR (r#>>'{assets,0,planned_minus_confirmed_usdt}')::numeric IS DISTINCT FROM 3::numeric
    THEN RAISE EXCEPTION 'Confirmed summary incorrect'; END IF;
    INSERT INTO cryptopilot_execution.plan_cancellations(plan_id,reason) VALUES(p,'synthetic');
    r := cryptopilot_planning.execution_summary(p);
    IF (r->>'cancelled')::boolean IS DISTINCT FROM true
       OR (r->>'confirmed_fills')::int IS DISTINCT FROM 2
    THEN RAISE EXCEPTION 'Cancellation summary incorrect'; END IF;
    IF cryptopilot_planning.execution_summary(gen_random_uuid()) IS NOT NULL
       THEN RAISE EXCEPTION 'Unknown plan returned data'; END IF;
    IF has_schema_privilege('cryptopilot','cryptopilot_execution','USAGE,CREATE')
       OR has_function_privilege('cryptopilot','cryptopilot_execution.confirm_fill(text,uuid,text)','EXECUTE')
       OR NOT has_function_privilege('cryptopilot','cryptopilot_planning.execution_summary(uuid)','EXECUTE')
       OR EXISTS (
         SELECT 1 FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
         WHERE n.nspname='cryptopilot_execution' AND c.relkind='r'
           AND has_table_privilege('cryptopilot',c.oid,'SELECT,INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER'))
       THEN RAISE EXCEPTION 'Incorrect application permissions'; END IF;
    RAISE NOTICE 'EXECUTION SUMMARY SELF TEST: OK';
END
$test$;
ROLLBACK TO SAVEPOINT execution_summary_test;
RELEASE SAVEPOINT execution_summary_test;

-- Verify the actual application role can use the projection, not the private tables.
SET LOCAL ROLE cryptopilot;
DO $test$
DECLARE p uuid;
BEGIN
    SELECT plan_id INTO p FROM cryptopilot_planning.topup_plans LIMIT 1;
    IF FOUND AND cryptopilot_planning.execution_summary(p) IS NULL
       THEN RAISE EXCEPTION 'Application projection unavailable'; END IF;
    RAISE NOTICE 'APPLICATION READ PROJECTION: OK';
END
$test$;
RESET ROLE;
