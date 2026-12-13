-- CRYPTOPILOT 67.2. Install as postgres with psql -X -1 -v ON_ERROR_STOP=1.
-- Cancel an immutable planning record only, never an exchange order.
CREATE FUNCTION cryptopilot_planning.owner_cancel_plan(p_plan_id uuid,p_reason text)
RETURNS jsonb LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = pg_catalog AS $fn$
DECLARE
    clean_reason text := regexp_replace(p_reason,'^[[:space:]]+|[[:space:]]+$','','g');
    prior cryptopilot_execution.plan_cancellations%ROWTYPE;
    result text;
BEGIN
    IF p_plan_id IS NULL OR clean_reason IS NULL OR length(clean_reason) NOT BETWEEN 1 AND 1000 THEN
        RAISE EXCEPTION 'Invalid cancellation reason' USING ERRCODE='22023';
    END IF;
    -- The existing validate_plan_decision trigger locks this same plan for links.
    -- READ COMMITTED permits fresh snapshots after waiting for the row lock.
    IF current_setting('transaction_isolation') <> 'read committed' THEN
        RAISE EXCEPTION 'Read committed required' USING ERRCODE='22023';
    END IF;
    PERFORM 1 FROM cryptopilot_planning.topup_plans WHERE plan_id=p_plan_id FOR UPDATE;
    IF NOT FOUND THEN RAISE EXCEPTION 'Plan not found' USING ERRCODE='P0002'; END IF;
    SELECT * INTO prior FROM cryptopilot_execution.plan_cancellations WHERE plan_id=p_plan_id;
    IF FOUND THEN
        IF prior.reason IS DISTINCT FROM clean_reason THEN
            RAISE EXCEPTION 'Plan already cancelled with a different reason' USING ERRCODE='23505';
        END IF;
        result := 'ALREADY_CANCELLED';
    ELSE
        INSERT INTO cryptopilot_execution.plan_cancellations(plan_id,reason)
        VALUES(p_plan_id,clean_reason) RETURNING * INTO prior;
        result := 'CANCELLED';
    END IF;
    RETURN jsonb_build_object('plan_id',prior.plan_id,'result',result,
        'cancelled_at',prior.cancelled_at,'reason',prior.reason);
END
$fn$;
ALTER FUNCTION cryptopilot_planning.owner_cancel_plan(uuid,text) OWNER TO postgres;
REVOKE ALL ON FUNCTION cryptopilot_planning.owner_cancel_plan(uuid,text) FROM PUBLIC,cryptopilot;
GRANT EXECUTE ON FUNCTION cryptopilot_planning.owner_cancel_plan(uuid,text) TO cryptopilot;

CREATE FUNCTION cryptopilot_planning.cancellation_summary(p_plan_id uuid)
RETURNS jsonb LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog AS $fn$
SELECT jsonb_build_object('cancelled_at',c.cancelled_at,'reason',c.reason)
FROM cryptopilot_execution.plan_cancellations c WHERE c.plan_id=p_plan_id
$fn$;
ALTER FUNCTION cryptopilot_planning.cancellation_summary(uuid) OWNER TO postgres;
REVOKE ALL ON FUNCTION cryptopilot_planning.cancellation_summary(uuid) FROM PUBLIC,cryptopilot;
GRANT EXECUTE ON FUNCTION cryptopilot_planning.cancellation_summary(uuid) TO cryptopilot;

SAVEPOINT cancellation_test;
INSERT INTO cryptopilot_planning.topup_plans
(plan_id,created_at,source_revision,balance_observed_at,rules_observed_at,
 funding_currency,funding_amount,funding_rate_source,fee_percent,additional_minimum_usdt,
 budget_usdt,planned_spend_usdt,estimated_fee_usdt,remaining_usdt,snapshot)
SELECT p,clock_timestamp()-interval '2 minutes',0,clock_timestamp()-interval '3 minutes',
 clock_timestamp()-interval '3 minutes','USDT',10,'not_applicable',0.2,0,10,9,0.018,1,
 '{"format":"cryptopilot.htx.topup-plan.v1","targets":{"BTC":"100"},"purchases":[{"asset":"BTC","amount_usdt":"9"}]}'::jsonb
FROM unnest(ARRAY['eeeeeeee-0000-4000-8000-000000000672'::uuid,'eeeeeeee-0000-4000-8000-000000000673'::uuid]) p;
INSERT INTO cryptopilot_execution.fills
(execution_id,order_id,asset,executed_at,gross_qty,price_usdt,quote_amount_usdt,fee_qty,fee_asset,source)
VALUES
('9999999999999999999999999999999999999673','9999999999999999999999999999999999999673','BTC',clock_timestamp()-interval '1 minute',0.0001,50000,5,0,'BTC','authenticated_htx_api'),
('9999999999999999999999999999999999999674','9999999999999999999999999999999999999674','BTC',clock_timestamp()-interval '1 minute',0.0001,50000,5,0,'BTC','authenticated_htx_api');
SET LOCAL ROLE cryptopilot;
DO $test$
DECLARE
 a uuid := 'eeeeeeee-0000-4000-8000-000000000672';
 b uuid := 'eeeeeeee-0000-4000-8000-000000000673';
 f text := '9999999999999999999999999999999999999673';
 g text := '9999999999999999999999999999999999999674';
 r jsonb; retry jsonb;
BEGIN
 IF cryptopilot_planning.owner_confirm_execution(a,f,'synthetic') IS DISTINCT FROM 'OWNER_CONFIRMED' THEN
    RAISE EXCEPTION 'Fixture confirmation failed'; END IF;
 IF cryptopilot_planning.cancellation_summary(a) IS NOT NULL THEN
    RAISE EXCEPTION 'Unexpected cancellation'; END IF;
 BEGIN
    PERFORM cryptopilot_planning.owner_cancel_plan(a,E' \t\n ');
    RAISE EXCEPTION 'Blank reason accepted';
 EXCEPTION WHEN invalid_parameter_value THEN NULL; END;
 BEGIN
    PERFORM cryptopilot_planning.owner_cancel_plan(gen_random_uuid(),'synthetic');
    RAISE EXCEPTION 'Unknown plan accepted';
 EXCEPTION WHEN no_data_found THEN NULL; END;
 r := cryptopilot_planning.owner_cancel_plan(a,'  synthetic cancellation  ');
 retry := cryptopilot_planning.owner_cancel_plan(a,'synthetic cancellation');
 IF r->>'result' IS DISTINCT FROM 'CANCELLED'
    OR retry->>'result' IS DISTINCT FROM 'ALREADY_CANCELLED'
    OR r->>'cancelled_at' IS DISTINCT FROM retry->>'cancelled_at'
    OR cryptopilot_planning.cancellation_summary(a) IS DISTINCT FROM (r-'result'-'plan_id')
 THEN RAISE EXCEPTION 'Cancellation or retry mismatch'; END IF;
 BEGIN
    PERFORM cryptopilot_planning.owner_cancel_plan(a,'different reason');
    RAISE EXCEPTION 'Cancellation reason overwritten';
 EXCEPTION WHEN unique_violation THEN NULL; END;
 BEGIN
    PERFORM cryptopilot_planning.owner_confirm_execution(a,g,'synthetic');
    RAISE EXCEPTION 'New link accepted after cancellation';
 EXCEPTION WHEN check_violation THEN NULL; END;
 IF (cryptopilot_planning.lifecycle_status(a)->>'confirmed_fills')::int IS DISTINCT FROM 1
    OR cryptopilot_planning.lifecycle_status(a)->>'status' IS DISTINCT FROM 'CANCELLED'
    OR jsonb_array_length(cryptopilot_planning.execution_candidates(a,100,0)->'candidates') IS DISTINCT FROM 0
 THEN RAISE EXCEPTION 'Cancelled plan projection incorrect'; END IF;
 IF cryptopilot_planning.owner_cancel_plan(b,'synthetic')->>'result' IS DISTINCT FROM 'CANCELLED'
 THEN RAISE EXCEPTION 'Empty plan cancellation failed'; END IF;
 BEGIN
    PERFORM 1 FROM cryptopilot_execution.plan_cancellations LIMIT 1;
    RAISE EXCEPTION 'Direct private read allowed';
 EXCEPTION WHEN insufficient_privilege THEN NULL; END;
 RAISE NOTICE 'CANCELLATION SELF TEST: reason, retry, conflict, preservation, blocked links, empty plan, private access OK';
END
$test$;
RESET ROLE;
ROLLBACK TO SAVEPOINT cancellation_test;
RELEASE SAVEPOINT cancellation_test;
DO $test$
BEGIN
 IF EXISTS(SELECT 1 FROM cryptopilot_planning.topup_plans WHERE plan_id IN
 ('eeeeeeee-0000-4000-8000-000000000672','eeeeeeee-0000-4000-8000-000000000673'))
 OR EXISTS(SELECT 1 FROM cryptopilot_execution.fills WHERE execution_id IN
 ('9999999999999999999999999999999999999673','9999999999999999999999999999999999999674'))
 OR has_schema_privilege('cryptopilot','cryptopilot_execution','USAGE,CREATE')
 OR EXISTS(SELECT 1 FROM pg_proc p CROSS JOIN LATERAL aclexplode(coalesce(p.proacl,acldefault('f',p.proowner))) a
   WHERE p.oid IN ('cryptopilot_planning.owner_cancel_plan(uuid,text)'::regprocedure,
                   'cryptopilot_planning.cancellation_summary(uuid)'::regprocedure)
      AND a.grantee=0 AND a.privilege_type='EXECUTE')
 THEN RAISE EXCEPTION 'Cancellation fixture rollback or ACL failed'; END IF;
 RAISE NOTICE 'CANCELLATION FIXTURE ROLLBACK AND ACL: OK';
END
$test$;
