-- Step 66.4B: administrator-only, explicit whole-fill attribution.
-- Install atomically using psql -X -1 -v ON_ERROR_STOP=1 -f this_file.
-- Never sends exchange requests or modifies working portfolio/plan snapshots.
CREATE FUNCTION cryptopilot_execution.confirm_fill(
    p_execution_id text, p_plan_id uuid, p_reason text
) RETURNS text
LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog AS $fn$
DECLARE
    prior cryptopilot_execution.plan_fill_links%ROWTYPE;
    clean_reason text := btrim(p_reason);
BEGIN
    IF current_user <> 'postgres' THEN
        RAISE EXCEPTION 'Administrator required' USING ERRCODE='42501';
    END IF;
    IF p_execution_id IS NULL OR p_execution_id !~ '^[0-9]{1,40}$'
       OR p_plan_id IS NULL OR clean_reason IS NULL
       OR length(clean_reason) NOT BETWEEN 1 AND 1000 THEN
        RAISE EXCEPTION 'Invalid explicit confirmation' USING ERRCODE='22023';
    END IF;
    -- Serialize confirmations of the same fill; cancellation is serialized
    -- with the plan by the pre-existing validate_link trigger.
    PERFORM 1 FROM cryptopilot_execution.fills
        WHERE execution_id=p_execution_id FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'Verified fill not found' USING ERRCODE='22023';
    END IF;
    SELECT * INTO prior FROM cryptopilot_execution.plan_fill_links
        WHERE execution_id=p_execution_id;
    IF FOUND THEN
        IF prior.plan_id=p_plan_id AND prior.reason=clean_reason
           AND prior.confirmation='owner_confirmed' THEN
            RETURN 'ALREADY_CONFIRMED';
        END IF;
        RAISE EXCEPTION 'Existing attribution differs; correction workflow required'
            USING ERRCODE='23505';
    END IF;
    INSERT INTO cryptopilot_execution.plan_fill_links
        (execution_id,plan_id,confirmation,reason)
    VALUES (p_execution_id,p_plan_id,'owner_confirmed',clean_reason);
    RETURN 'OWNER_CONFIRMED';
END
$fn$;
REVOKE ALL ON FUNCTION cryptopilot_execution.confirm_fill(text,uuid,text)
    FROM PUBLIC, cryptopilot;

-- Synthetic fixtures exist only inside this savepoint.
SAVEPOINT confirmation_self_test;
DO $test$
DECLARE
    a uuid := gen_random_uuid();
    b uuid := gen_random_uuid();
    f text := '9999999999999999999999999999999999999901';
    g text := '9999999999999999999999999999999999999902';
    h text := '9999999999999999999999999999999999999903';
    j text := '9999999999999999999999999999999999999904';
    pid uuid;
BEGIN
    FOREACH pid IN ARRAY ARRAY[a,b] LOOP
        INSERT INTO cryptopilot_planning.topup_plans
        (plan_id,created_at,source_revision,balance_observed_at,rules_observed_at,
         funding_currency,funding_amount,funding_rate_source,fee_percent,
         additional_minimum_usdt,budget_usdt,planned_spend_usdt,estimated_fee_usdt,
         remaining_usdt,snapshot)
        VALUES(pid,clock_timestamp()-interval '2 minutes',0,
         clock_timestamp()-interval '3 minutes',clock_timestamp()-interval '3 minutes',
         'USDT',10,'not_applicable',0.2,0,10,9,0.018,1,
         '{"format":"cryptopilot.htx.topup-plan.v1","targets":{"BTC":"100"},"purchases":[{"asset":"BTC","amount_usdt":"9"}]}'::jsonb);
    END LOOP;
    INSERT INTO cryptopilot_execution.fills
    (execution_id,order_id,asset,executed_at,gross_qty,price_usdt,quote_amount_usdt,fee_qty,fee_asset,source)
    VALUES
    (f,f,'BTC',clock_timestamp()-interval '1 minute',0.0001,50000,5,0.0000002,'BTC','authenticated_htx_api'),
    (g,g,'ETH',clock_timestamp()-interval '1 minute',0.001,2000,2,0,'ETH','authenticated_htx_api'),
    (h,h,'BTC',clock_timestamp()-interval '4 minutes',0.0001,50000,5,0,'BTC','authenticated_htx_api'),
    (j,j,'BTC',clock_timestamp()-interval '1 minute',0.0001,50000,5,0,'BTC','authenticated_htx_api');
    IF cryptopilot_execution.confirm_fill(f,a,'synthetic') <> 'OWNER_CONFIRMED'
       THEN RAISE EXCEPTION 'Confirmation failed'; END IF;
    IF cryptopilot_execution.confirm_fill(f,a,'synthetic') <> 'ALREADY_CONFIRMED'
       THEN RAISE EXCEPTION 'Idempotency failed'; END IF;
    BEGIN
        PERFORM cryptopilot_execution.confirm_fill(f,b,'synthetic');
        RAISE EXCEPTION 'Conflicting plan accepted';
    EXCEPTION WHEN unique_violation THEN NULL; END;
    BEGIN
        PERFORM cryptopilot_execution.confirm_fill(f,a,'changed reason');
        RAISE EXCEPTION 'Conflicting reason accepted';
    EXCEPTION WHEN unique_violation THEN NULL; END;
    BEGIN
        PERFORM cryptopilot_execution.confirm_fill(g,a,'synthetic');
        RAISE EXCEPTION 'Unplanned asset accepted';
    EXCEPTION WHEN check_violation THEN NULL; END;
    BEGIN
        PERFORM cryptopilot_execution.confirm_fill(h,a,'synthetic');
        RAISE EXCEPTION 'Pre-plan fill accepted';
    EXCEPTION WHEN check_violation THEN NULL; END;
    BEGIN
        PERFORM cryptopilot_execution.confirm_fill(j,a,' ');
        RAISE EXCEPTION 'Empty reason accepted';
    EXCEPTION WHEN invalid_parameter_value THEN NULL; END;
    INSERT INTO cryptopilot_execution.plan_cancellations(plan_id,reason)
        VALUES(a,'synthetic cancellation');
    BEGIN
        PERFORM cryptopilot_execution.confirm_fill(j,a,'synthetic');
        RAISE EXCEPTION 'Cancelled plan accepted';
    EXCEPTION WHEN check_violation THEN NULL; END;
    IF cryptopilot_execution.confirm_fill(f,a,'synthetic') <> 'ALREADY_CONFIRMED'
       THEN RAISE EXCEPTION 'Existing confirmed link lost'; END IF;
    IF (SELECT count(*) FROM cryptopilot_execution.plan_fill_links WHERE plan_id IN (a,b))<>1
       THEN RAISE EXCEPTION 'Unexpected synthetic links'; END IF;
    IF has_schema_privilege('cryptopilot','cryptopilot_execution','USAGE,CREATE')
       OR has_function_privilege('cryptopilot','cryptopilot_execution.confirm_fill(text,uuid,text)','EXECUTE')
       OR EXISTS (
         SELECT 1 FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
         WHERE n.nspname='cryptopilot_execution' AND c.relkind='r'
           AND has_table_privilege('cryptopilot',c.oid,'SELECT,INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER'))
       THEN RAISE EXCEPTION 'Unexpected application privileges'; END IF;
    RAISE NOTICE 'CONFIRMATION SELF TEST: OK';
END
$test$;
ROLLBACK TO SAVEPOINT confirmation_self_test;
RELEASE SAVEPOINT confirmation_self_test;
DO $test$
BEGIN
    IF EXISTS (SELECT 1 FROM cryptopilot_execution.fills
        WHERE execution_id IN ('9999999999999999999999999999999999999901',
        '9999999999999999999999999999999999999902',
        '9999999999999999999999999999999999999903',
        '9999999999999999999999999999999999999904'))
       THEN RAISE EXCEPTION 'Synthetic fixtures remain'; END IF;
    RAISE NOTICE 'CONFIRMATION FIXTURE ROLLBACK: OK';
END
$test$;
