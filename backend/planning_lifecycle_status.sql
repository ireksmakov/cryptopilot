-- CRYPTOPILOT 67.1: derived, read-only plan status.
-- Install as postgres with psql -X -1 -v ON_ERROR_STOP=1 -f this_file.
-- No new tables, no lifecycle mutations, no trading or owner_state writes.
-- Coverage is based on owner-confirmed quote amounts, not on net quantities,
-- funding transfers, fees, unlinked fills, or the complete exchange history.
CREATE FUNCTION cryptopilot_planning.lifecycle_status(p_plan_id uuid)
RETURNS jsonb LANGUAGE sql STABLE SECURITY DEFINER
SET search_path = pg_catalog AS $fn$
WITH plan AS (
    SELECT p.plan_id,p.snapshot,p.planned_spend_usdt,
           EXISTS(SELECT 1 FROM cryptopilot_execution.plan_cancellations c
                  WHERE c.plan_id=p.plan_id) AS cancelled
    FROM cryptopilot_planning.topup_plans p
    WHERE p.plan_id=p_plan_id
), expected AS (
    SELECT x.item->>'asset' AS asset,
           (x.item->>'amount_usdt')::numeric AS planned
    FROM plan p CROSS JOIN LATERAL
        jsonb_array_elements(p.snapshot->'purchases') x(item)
), confirmed AS (
    SELECT f.asset,sum(f.quote_amount_usdt) AS actual,count(*) AS fills
    FROM cryptopilot_execution.plan_fill_links l
    JOIN cryptopilot_execution.fills f ON f.execution_id=l.execution_id
    WHERE l.plan_id=p_plan_id AND l.confirmation='owner_confirmed'
    GROUP BY f.asset
), metrics AS (
    SELECT count(*) AS planned_assets,
           count(*) FILTER (WHERE coalesce(c.actual,0)>=e.planned) AS covered_assets,
           coalesce(sum(e.planned),0) AS expected_sum,
           coalesce(sum(greatest(e.planned-coalesce(c.actual,0),0)),0) AS missing,
           coalesce(sum(greatest(coalesce(c.actual,0)-e.planned,0)),0) AS excess
    FROM expected e LEFT JOIN confirmed c USING(asset)
), facts AS (
    SELECT coalesce(sum(actual),0) AS actual_sum,coalesce(sum(fills),0) AS fill_count,
           EXISTS(SELECT 1 FROM confirmed c WHERE NOT EXISTS
                  (SELECT 1 FROM expected e WHERE e.asset=c.asset)) AS unexpected_asset
    FROM confirmed
), checks AS (
    SELECT p.*,m.*,f.*,
           (m.planned_assets>0 AND m.expected_sum=p.planned_spend_usdt
            AND NOT f.unexpected_asset
            AND NOT EXISTS(SELECT 1 FROM expected WHERE asset IS NULL OR planned IS NULL OR planned<=0)
            AND m.planned_assets=(SELECT count(DISTINCT asset) FROM expected)) AS consistent
    FROM plan p CROSS JOIN metrics m CROSS JOIN facts f
)
SELECT jsonb_build_object(
    'scope','owner_confirmed_links_only',
    'plan_id',plan_id,
    'status',CASE WHEN cancelled THEN 'CANCELLED'
                  WHEN NOT consistent THEN 'REVIEW_REQUIRED'
                  WHEN fill_count=0 THEN 'AWAITING_CONFIRMATION'
                  WHEN covered_assets=planned_assets THEN 'AMOUNTS_COVERED'
                  ELSE 'PARTIAL' END,
    'cancelled',cancelled,'consistent',consistent,
    'planned_assets',planned_assets,'covered_assets',covered_assets,
    'confirmed_fills',fill_count,
    'planned_usdt',planned_spend_usdt::text,
    'confirmed_usdt',actual_sum::text,
    'asset_shortfall_usdt',missing::text,
    'asset_excess_usdt',excess::text,
    'has_asset_excess',excess>0,
    'all_amounts_covered',consistent AND covered_assets=planned_assets
) FROM checks
$fn$;
ALTER FUNCTION cryptopilot_planning.lifecycle_status(uuid) OWNER TO postgres;
REVOKE ALL ON FUNCTION cryptopilot_planning.lifecycle_status(uuid) FROM PUBLIC,cryptopilot;
GRANT EXECUTE ON FUNCTION cryptopilot_planning.lifecycle_status(uuid) TO cryptopilot;

-- Synthetic fixtures are rolled back before the migration can commit.
SAVEPOINT lifecycle_test;
INSERT INTO cryptopilot_planning.topup_plans
(plan_id,created_at,source_revision,balance_observed_at,rules_observed_at,
 funding_currency,funding_amount,funding_rate_source,fee_percent,additional_minimum_usdt,
 budget_usdt,planned_spend_usdt,estimated_fee_usdt,remaining_usdt,snapshot)
VALUES ('eeeeeeee-0000-4000-8000-000000000671',clock_timestamp()-interval '2 minutes',0,
 clock_timestamp()-interval '3 minutes',clock_timestamp()-interval '3 minutes',
 'USDT',10,'not_applicable',0.2,0,10,10,0.02,0,
 '{"format":"cryptopilot.htx.topup-plan.v1","targets":{"BTC":"50","ETH":"50"},"purchases":[{"asset":"BTC","amount_usdt":"5"},{"asset":"ETH","amount_usdt":"5"}]}'::jsonb);
INSERT INTO cryptopilot_execution.fills
(execution_id,order_id,asset,executed_at,gross_qty,price_usdt,quote_amount_usdt,fee_qty,fee_asset,source)
VALUES
('9999999999999999999999999999999999999671','9999999999999999999999999999999999999671','BTC',clock_timestamp()-interval '1 minute',0.0002,50000,10,0.0000004,'BTC','authenticated_htx_api'),
('9999999999999999999999999999999999999672','9999999999999999999999999999999999999672','ETH',clock_timestamp()-interval '1 minute',0.0025,2000,5,0.000005,'ETH','authenticated_htx_api');
DO $test$
DECLARE p uuid := 'eeeeeeee-0000-4000-8000-000000000671'; r jsonb;
BEGIN
    r := cryptopilot_planning.lifecycle_status(p);
    IF r->>'status' IS DISTINCT FROM 'AWAITING_CONFIRMATION'
       OR (r->>'confirmed_fills')::int IS DISTINCT FROM 0
       OR (r->>'asset_shortfall_usdt')::numeric IS DISTINCT FROM 10::numeric
    THEN RAISE EXCEPTION 'Awaiting or unlinked evidence test failed'; END IF;
    INSERT INTO cryptopilot_execution.plan_fill_links(execution_id,plan_id,confirmation,reason)
    VALUES ('9999999999999999999999999999999999999671',p,'owner_confirmed','synthetic');
    r := cryptopilot_planning.lifecycle_status(p);
    IF r->>'status' IS DISTINCT FROM 'PARTIAL'
       OR (r->>'confirmed_usdt')::numeric IS DISTINCT FROM 10::numeric
       OR (r->>'asset_shortfall_usdt')::numeric IS DISTINCT FROM 5::numeric
       OR (r->>'asset_excess_usdt')::numeric IS DISTINCT FROM 5::numeric
    THEN RAISE EXCEPTION 'Cross-asset overrun cannot cover a shortfall'; END IF;
    INSERT INTO cryptopilot_execution.plan_fill_links(execution_id,plan_id,confirmation,reason)
    VALUES ('9999999999999999999999999999999999999672',p,'owner_confirmed','synthetic');
    r := cryptopilot_planning.lifecycle_status(p);
    IF r->>'status' IS DISTINCT FROM 'AMOUNTS_COVERED'
       OR (r->>'covered_assets')::int IS DISTINCT FROM 2
       OR (r->>'has_asset_excess')::boolean IS DISTINCT FROM true
    THEN RAISE EXCEPTION 'Coverage test failed'; END IF;
    INSERT INTO cryptopilot_execution.plan_cancellations(plan_id,reason) VALUES(p,'synthetic');
    r := cryptopilot_planning.lifecycle_status(p);
    IF r->>'status' IS DISTINCT FROM 'CANCELLED'
       OR (r->>'confirmed_fills')::int IS DISTINCT FROM 2
    THEN RAISE EXCEPTION 'Cancellation precedence test failed'; END IF;
    RAISE NOTICE 'LIFECYCLE STATUS: waiting, partial, covered, excess, cancelled OK';
END
$test$;
SET LOCAL ROLE cryptopilot;
DO $test$
BEGIN
    IF cryptopilot_planning.lifecycle_status('eeeeeeee-0000-4000-8000-000000000671')->>'status'
       IS DISTINCT FROM 'CANCELLED'
    THEN RAISE EXCEPTION 'Application read failed'; END IF;
    BEGIN
        PERFORM 1 FROM cryptopilot_execution.fills LIMIT 1;
        RAISE EXCEPTION 'Private access unexpectedly allowed';
    EXCEPTION WHEN insufficient_privilege THEN NULL; END;
    RAISE NOTICE 'LIFECYCLE APPLICATION READ AND PRIVATE ACCESS: OK';
END
$test$;
RESET ROLE;
ROLLBACK TO SAVEPOINT lifecycle_test;
RELEASE SAVEPOINT lifecycle_test;
DO $test$
BEGIN
    IF EXISTS(SELECT 1 FROM cryptopilot_planning.topup_plans WHERE plan_id='eeeeeeee-0000-4000-8000-000000000671')
       OR EXISTS(SELECT 1 FROM cryptopilot_execution.fills WHERE execution_id IN
           ('9999999999999999999999999999999999999671','9999999999999999999999999999999999999672'))
       OR has_schema_privilege('cryptopilot','cryptopilot_execution','USAGE,CREATE')
       OR EXISTS(SELECT 1 FROM pg_proc p CROSS JOIN LATERAL aclexplode(coalesce(p.proacl,acldefault('f',p.proowner))) a
          WHERE p.oid='cryptopilot_planning.lifecycle_status(uuid)'::regprocedure
            AND a.grantee=0 AND a.privilege_type='EXECUTE')
    THEN RAISE EXCEPTION 'Lifecycle rollback or access check failed'; END IF;
    RAISE NOTICE 'LIFECYCLE FIXTURE ROLLBACK AND ACL: OK';
END
$test$;
