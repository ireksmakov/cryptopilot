-- Step 66.5B: explicit owner attribution through the protected planning API.
-- Install as postgres: psql -X -1 -v ON_ERROR_STOP=1 -f this_file
-- Only previously verified, stored HTX buy fills are eligible. No trading,
-- evidence ingestion, cancellations, portfolio postings, or snapshot updates.
CREATE FUNCTION cryptopilot_planning.execution_candidates(p_plan_id uuid, p_limit integer, p_offset integer)
RETURNS jsonb LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path = pg_catalog AS $fn$
DECLARE result jsonb;
BEGIN
    IF p_plan_id IS NULL OR p_limit IS NULL OR p_limit NOT BETWEEN 1 AND 100
       OR p_offset IS NULL OR p_offset NOT BETWEEN 0 AND 100000 THEN
        RAISE EXCEPTION 'Invalid candidate page' USING ERRCODE='22023';
    END IF;
    WITH plan AS (
        SELECT p.plan_id,p.created_at,p.snapshot,
          EXISTS(SELECT 1 FROM cryptopilot_execution.plan_cancellations c WHERE c.plan_id=p.plan_id) AS cancelled
        FROM cryptopilot_planning.topup_plans p WHERE p.plan_id=p_plan_id
    ), page AS (
        SELECT f.* FROM cryptopilot_execution.fills f CROSS JOIN plan p
        WHERE NOT p.cancelled AND f.executed_at >= p.created_at
          AND EXISTS(SELECT 1 FROM jsonb_array_elements(p.snapshot->'purchases') x(item)
                     WHERE x.item->>'asset'=f.asset)
          AND NOT EXISTS(SELECT 1 FROM cryptopilot_execution.plan_fill_links l WHERE l.execution_id=f.execution_id)
        ORDER BY f.executed_at,f.execution_id LIMIT p_limit+1 OFFSET p_offset
    ), visible AS (
        SELECT * FROM page ORDER BY executed_at,execution_id LIMIT p_limit
    )
    SELECT jsonb_build_object(
        'scope','stored_verified_unlinked_fills_only','plan_id',p.plan_id,
        'cancelled',p.cancelled,'has_more',(SELECT count(*)>p_limit FROM page),
        'candidates',coalesce((SELECT jsonb_agg(jsonb_build_object(
            'execution_id',f.execution_id,'order_id',f.order_id,'asset',f.asset,
            'executed_at',f.executed_at,'gross_quantity',f.gross_qty::text,
            'price_usdt',f.price_usdt::text,'quote_amount_usdt',f.quote_amount_usdt::text,
            'fee_quantity',f.fee_qty::text,'fee_asset',f.fee_asset,
            'eligible_plan_count',(SELECT count(*) FROM cryptopilot_planning.topup_plans q
              WHERE q.created_at<=f.executed_at
                AND NOT EXISTS(SELECT 1 FROM cryptopilot_execution.plan_cancellations c WHERE c.plan_id=q.plan_id)
                AND EXISTS(SELECT 1 FROM jsonb_array_elements(q.snapshot->'purchases') x(item)
                           WHERE x.item->>'asset'=f.asset))
        ) ORDER BY f.executed_at,f.execution_id) FROM visible f),'[]'::jsonb)
    ) INTO result FROM plan p;
    RETURN result;
END
$fn$;
ALTER FUNCTION cryptopilot_planning.execution_candidates(uuid,integer,integer) OWNER TO postgres;
REVOKE ALL ON FUNCTION cryptopilot_planning.execution_candidates(uuid,integer,integer) FROM PUBLIC,cryptopilot;
GRANT EXECUTE ON FUNCTION cryptopilot_planning.execution_candidates(uuid,integer,integer) TO cryptopilot;

-- The single-owner application may only invoke this tightly scoped wrapper.
-- The underlying administrator-only function and private tables remain inaccessible.
CREATE FUNCTION cryptopilot_planning.owner_confirm_execution(p_plan_id uuid,p_execution_id text,p_reason text)
RETURNS text LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $fn$
BEGIN
    IF p_plan_id IS NULL OR NOT EXISTS(
        SELECT 1 FROM cryptopilot_planning.topup_plans WHERE plan_id=p_plan_id
    ) THEN
        RAISE EXCEPTION 'Plan not found' USING ERRCODE='P0002';
    END IF;
    RETURN cryptopilot_execution.confirm_fill(p_execution_id,p_plan_id,p_reason);
END
$fn$;
ALTER FUNCTION cryptopilot_planning.owner_confirm_execution(uuid,text,text) OWNER TO postgres;
REVOKE ALL ON FUNCTION cryptopilot_planning.owner_confirm_execution(uuid,text,text) FROM PUBLIC,cryptopilot;
GRANT EXECUTE ON FUNCTION cryptopilot_planning.owner_confirm_execution(uuid,text,text) TO cryptopilot;

SAVEPOINT owner_confirmation_test;
INSERT INTO cryptopilot_planning.topup_plans
(plan_id,created_at,source_revision,balance_observed_at,rules_observed_at,
 funding_currency,funding_amount,funding_rate_source,fee_percent,additional_minimum_usdt,
 budget_usdt,planned_spend_usdt,estimated_fee_usdt,remaining_usdt,snapshot)
SELECT p,clock_timestamp()-interval '2 minutes',0,clock_timestamp()-interval '3 minutes',
 clock_timestamp()-interval '3 minutes','USDT',10,'not_applicable',0.2,0,10,9,0.018,1,
 '{"format":"cryptopilot.htx.topup-plan.v1","targets":{"BTC":"100"},"purchases":[{"asset":"BTC","amount_usdt":"9"}]}'::jsonb
FROM unnest(ARRAY['eeeeeeee-0000-4000-8000-000000000661'::uuid,'eeeeeeee-0000-4000-8000-000000000662'::uuid]) p;
INSERT INTO cryptopilot_execution.fills
(execution_id,order_id,asset,executed_at,gross_qty,price_usdt,quote_amount_usdt,fee_qty,fee_asset,source)
VALUES
('9999999999999999999999999999999999999961','9999999999999999999999999999999999999961','BTC',clock_timestamp()-interval '1 minute',0.0001,50000,5,0.0000002,'BTC','authenticated_htx_api'),
('9999999999999999999999999999999999999962','9999999999999999999999999999999999999962','ETH',clock_timestamp()-interval '1 minute',0.001,2000,2,0,'ETH','authenticated_htx_api');
SET LOCAL ROLE cryptopilot;
DO $test$
DECLARE
    a uuid := 'eeeeeeee-0000-4000-8000-000000000661';
    b uuid := 'eeeeeeee-0000-4000-8000-000000000662';
    f text := '9999999999999999999999999999999999999961';
    g text := '9999999999999999999999999999999999999962';
    r jsonb;
BEGIN
    r := cryptopilot_planning.execution_candidates(a,100,0);
    IF NOT EXISTS(SELECT 1 FROM jsonb_array_elements(r->'candidates') x(item)
                  WHERE x.item->>'execution_id'=f AND (x.item->>'eligible_plan_count')::int>=2)
       OR EXISTS(SELECT 1 FROM jsonb_array_elements(r->'candidates') x(item) WHERE x.item->>'execution_id'=g)
    THEN RAISE EXCEPTION 'Candidate filtering failed'; END IF;
    IF cryptopilot_planning.owner_confirm_execution(a,f,'synthetic') <> 'OWNER_CONFIRMED'
    THEN RAISE EXCEPTION 'Confirmation failed'; END IF;
    IF cryptopilot_planning.owner_confirm_execution(a,f,'synthetic') <> 'ALREADY_CONFIRMED'
    THEN RAISE EXCEPTION 'Retry failed'; END IF;
    BEGIN
        PERFORM cryptopilot_planning.owner_confirm_execution(b,f,'synthetic');
        RAISE EXCEPTION 'Duplicate attribution accepted';
    EXCEPTION WHEN unique_violation THEN NULL; END;
    BEGIN
        PERFORM cryptopilot_planning.owner_confirm_execution(a,g,'synthetic');
        RAISE EXCEPTION 'Unplanned asset accepted';
    EXCEPTION WHEN check_violation THEN NULL; END;
    r := cryptopilot_planning.execution_summary(a);
    IF (r->>'confirmed_fills')::int IS DISTINCT FROM 1 THEN
        RAISE EXCEPTION 'Confirmed projection mismatch'; END IF;
    r := cryptopilot_planning.execution_candidates(a,100,0);
    IF EXISTS(SELECT 1 FROM jsonb_array_elements(r->'candidates') x(item) WHERE x.item->>'execution_id'=f)
    THEN RAISE EXCEPTION 'Linked fill still offered'; END IF;
    -- Exercise the real denial as the application role. Resolving a qualified
    -- function name in a schema without USAGE itself raises insufficient_privilege.
    BEGIN
        PERFORM cryptopilot_execution.confirm_fill(f,a,'synthetic');
        RAISE EXCEPTION 'Direct administrative confirmation unexpectedly allowed';
    EXCEPTION WHEN insufficient_privilege THEN NULL; END;
    BEGIN
        PERFORM 1 FROM cryptopilot_execution.fills LIMIT 1;
        RAISE EXCEPTION 'Direct private table read unexpectedly allowed';
    EXCEPTION WHEN insufficient_privilege THEN NULL; END;
    RAISE NOTICE 'OWNER CONFIRMATION API SQL SELF TEST: OK';
END
$test$;
RESET ROLE;
-- Resolve names as the administrator, while checking the application's ACLs.
DO $acl$
BEGIN
    IF has_schema_privilege('cryptopilot','cryptopilot_execution','USAGE,CREATE')
       OR has_function_privilege('cryptopilot','cryptopilot_execution.confirm_fill(text,uuid,text)','EXECUTE')
       OR EXISTS (
          SELECT 1 FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
          WHERE n.nspname='cryptopilot_execution' AND c.relkind='r'
          AND has_table_privilege('cryptopilot',c.oid,'SELECT,INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER')
       )
       OR NOT has_function_privilege('cryptopilot','cryptopilot_planning.owner_confirm_execution(uuid,text,text)','EXECUTE')
       OR NOT has_function_privilege('cryptopilot','cryptopilot_planning.execution_candidates(uuid,integer,integer)','EXECUTE')
    THEN RAISE EXCEPTION 'Unexpected application privileges'; END IF;
    RAISE NOTICE 'PRIVATE SCHEMA AND RESTRICTED FUNCTION ACL: OK';
END
$acl$;
ROLLBACK TO SAVEPOINT owner_confirmation_test;
RELEASE SAVEPOINT owner_confirmation_test;
DO $test$
BEGIN
    IF EXISTS(SELECT 1 FROM cryptopilot_execution.fills WHERE execution_id IN
       ('9999999999999999999999999999999999999961','9999999999999999999999999999999999999962'))
    OR EXISTS(SELECT 1 FROM cryptopilot_planning.topup_plans WHERE plan_id IN
       ('eeeeeeee-0000-4000-8000-000000000661','eeeeeeee-0000-4000-8000-000000000662'))
    THEN RAISE EXCEPTION 'Synthetic fixtures remain'; END IF;
    RAISE NOTICE 'OWNER CONFIRMATION FIXTURE ROLLBACK: OK';
END
$test$;
