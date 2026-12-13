-- CRYPTOPILOT 67.3: explicit completion and archival, no exchange or ledger writes.
-- Atomic install as postgres: psql -X -1 -v ON_ERROR_STOP=1.
CREATE TABLE cryptopilot_execution.plan_terminal_events (
    plan_id uuid NOT NULL REFERENCES cryptopilot_planning.topup_plans(plan_id),
    action text NOT NULL CHECK(action IN ('complete','archive')),
    occurred_at timestamptz NOT NULL DEFAULT clock_timestamp() CHECK(isfinite(occurred_at)),
    reason text NOT NULL CHECK(length(btrim(reason)) BETWEEN 1 AND 1000),
    snapshot jsonb NOT NULL CHECK(jsonb_typeof(snapshot)='object'),
    PRIMARY KEY(plan_id,action)
);
REVOKE ALL ON TABLE cryptopilot_execution.plan_terminal_events FROM PUBLIC,cryptopilot;
CREATE OR REPLACE FUNCTION cryptopilot_execution.validate_plan_decision() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog AS $fn$
DECLARE
    plan_time timestamptz;
    plan_snapshot jsonb;
    fill_row cryptopilot_execution.fills%ROWTYPE;
BEGIN
    SELECT created_at, snapshot INTO STRICT plan_time, plan_snapshot
      FROM cryptopilot_planning.topup_plans WHERE plan_id = NEW.plan_id FOR UPDATE;
    IF current_setting('transaction_isolation') <> 'read committed' THEN
        RAISE EXCEPTION 'Read committed required' USING ERRCODE='22023';
    END IF;
    IF EXISTS (SELECT 1 FROM cryptopilot_execution.plan_terminal_events
               WHERE plan_id=NEW.plan_id AND action='complete') THEN
        RAISE EXCEPTION 'Completed plan is closed' USING ERRCODE='23514';
    END IF;
    IF TG_TABLE_NAME = 'plan_fill_links' THEN
        SELECT * INTO STRICT fill_row FROM cryptopilot_execution.fills
            WHERE execution_id = NEW.execution_id;
        IF fill_row.executed_at < plan_time OR NEW.linked_at < fill_row.observed_at
           OR NEW.linked_at > clock_timestamp()
           OR NOT EXISTS (SELECT 1 FROM jsonb_array_elements(plan_snapshot->'purchases') AS p(item)
                          WHERE p.item->>'asset' = fill_row.asset)
           OR EXISTS (SELECT 1 FROM cryptopilot_execution.plan_cancellations WHERE plan_id = NEW.plan_id)
        THEN RAISE EXCEPTION 'Invalid execution attribution' USING ERRCODE = '23514';
        END IF;
    ELSE
        IF NEW.cancelled_at < plan_time OR NEW.cancelled_at > clock_timestamp()
           OR EXISTS (SELECT 1 FROM cryptopilot_execution.plan_fill_links
                      WHERE plan_id=NEW.plan_id AND linked_at > NEW.cancelled_at)
        THEN RAISE EXCEPTION 'Invalid cancellation chronology' USING ERRCODE = '23514';
        END IF;
    END IF;
    RETURN NEW;
END
$fn$;
CREATE OR REPLACE FUNCTION cryptopilot_planning.lifecycle_status(p_plan_id uuid)
RETURNS jsonb LANGUAGE sql STABLE SECURITY DEFINER
SET search_path = pg_catalog AS $fn$
WITH plan AS (
    SELECT p.plan_id,p.snapshot,p.planned_spend_usdt,
           EXISTS(SELECT 1 FROM cryptopilot_execution.plan_cancellations c
                  WHERE c.plan_id=p.plan_id) AS cancelled,
           (SELECT occurred_at FROM cryptopilot_execution.plan_terminal_events t
            WHERE t.plan_id=p.plan_id AND t.action='complete') AS completed_at,
           (SELECT occurred_at FROM cryptopilot_execution.plan_terminal_events t
            WHERE t.plan_id=p.plan_id AND t.action='archive') AS archived_at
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
                  WHEN completed_at IS NOT NULL THEN 'COMPLETED'
                  WHEN NOT consistent THEN 'REVIEW_REQUIRED'
                  WHEN fill_count=0 THEN 'AWAITING_CONFIRMATION'
                  WHEN covered_assets=planned_assets THEN 'AMOUNTS_COVERED'
                  ELSE 'PARTIAL' END,
    'cancelled',cancelled,'consistent',consistent,
    'completed',completed_at IS NOT NULL,'completed_at',completed_at,
    'archived',archived_at IS NOT NULL,'archived_at',archived_at,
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
CREATE OR REPLACE FUNCTION cryptopilot_planning.execution_candidates(p_plan_id uuid, p_limit integer, p_offset integer)
RETURNS jsonb LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path = pg_catalog AS $fn$
DECLARE result jsonb;
BEGIN
    IF p_plan_id IS NULL OR p_limit IS NULL OR p_limit NOT BETWEEN 1 AND 100
       OR p_offset IS NULL OR p_offset NOT BETWEEN 0 AND 100000 THEN
        RAISE EXCEPTION 'Invalid candidate page' USING ERRCODE='22023';
    END IF;
    WITH plan AS (
        SELECT p.plan_id,p.created_at,p.snapshot,
          EXISTS(SELECT 1 FROM cryptopilot_execution.plan_cancellations c WHERE c.plan_id=p.plan_id) AS cancelled,
          EXISTS(SELECT 1 FROM cryptopilot_execution.plan_terminal_events t
            WHERE t.plan_id=p.plan_id AND t.action='complete') AS completed
        FROM cryptopilot_planning.topup_plans p WHERE p.plan_id=p_plan_id
    ), page AS (
        SELECT f.* FROM cryptopilot_execution.fills f CROSS JOIN plan p
        WHERE NOT p.cancelled AND NOT p.completed AND f.executed_at >= p.created_at
          AND EXISTS(SELECT 1 FROM jsonb_array_elements(p.snapshot->'purchases') x(item)
                     WHERE x.item->>'asset'=f.asset)
          AND NOT EXISTS(SELECT 1 FROM cryptopilot_execution.plan_fill_links l WHERE l.execution_id=f.execution_id)
        ORDER BY f.executed_at,f.execution_id LIMIT p_limit+1 OFFSET p_offset
    ), visible AS (
        SELECT * FROM page ORDER BY executed_at,execution_id LIMIT p_limit
    )
    SELECT jsonb_build_object(
        'scope','stored_verified_unlinked_fills_only','plan_id',p.plan_id,
        'cancelled',p.cancelled,'completed',p.completed,'has_more',(SELECT count(*)>p_limit FROM page),
        'candidates',coalesce((SELECT jsonb_agg(jsonb_build_object(
            'execution_id',f.execution_id,'order_id',f.order_id,'asset',f.asset,
            'executed_at',f.executed_at,'gross_quantity',f.gross_qty::text,
            'price_usdt',f.price_usdt::text,'quote_amount_usdt',f.quote_amount_usdt::text,
            'fee_quantity',f.fee_qty::text,'fee_asset',f.fee_asset,
            'eligible_plan_count',(SELECT count(*) FROM cryptopilot_planning.topup_plans q
              WHERE q.created_at<=f.executed_at
                AND NOT EXISTS(SELECT 1 FROM cryptopilot_execution.plan_cancellations c WHERE c.plan_id=q.plan_id)
                AND NOT EXISTS(SELECT 1 FROM cryptopilot_execution.plan_terminal_events t WHERE t.plan_id=q.plan_id AND t.action='complete')
                AND EXISTS(SELECT 1 FROM jsonb_array_elements(q.snapshot->'purchases') x(item)
                           WHERE x.item->>'asset'=f.asset))
        ) ORDER BY f.executed_at,f.execution_id) FROM visible f),'[]'::jsonb)
    ) INTO result FROM plan p;
    RETURN result;
END
$fn$;

CREATE FUNCTION cryptopilot_planning.terminal_summary(p_plan_id uuid)
RETURNS jsonb LANGUAGE sql STABLE SECURITY DEFINER SET search_path=pg_catalog AS $fn$
SELECT coalesce(jsonb_object_agg(t.action,jsonb_build_object(
    'occurred_at',t.occurred_at,'reason',t.reason,'snapshot',t.snapshot)), '{}'::jsonb)
FROM cryptopilot_execution.plan_terminal_events t WHERE t.plan_id=p_plan_id
$fn$;
ALTER FUNCTION cryptopilot_planning.terminal_summary(uuid) OWNER TO postgres;
REVOKE ALL ON FUNCTION cryptopilot_planning.terminal_summary(uuid) FROM PUBLIC,cryptopilot;
GRANT EXECUTE ON FUNCTION cryptopilot_planning.terminal_summary(uuid) TO cryptopilot;

CREATE FUNCTION cryptopilot_planning.owner_terminal_action(p_plan_id uuid,p_action text,p_reason text)
RETURNS jsonb LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path=pg_catalog AS $fn$
DECLARE
    clean_reason text := regexp_replace(p_reason,'^[[:space:]]+|[[:space:]]+$','','g');
    prior cryptopilot_execution.plan_terminal_events%ROWTYPE;
    state jsonb;
    facts jsonb;
    result text;
BEGIN
    IF p_plan_id IS NULL OR p_action IS NULL OR p_action NOT IN ('complete','archive')
       OR clean_reason IS NULL OR length(clean_reason) NOT BETWEEN 1 AND 1000
       OR current_setting('transaction_isolation') <> 'read committed' THEN
        RAISE EXCEPTION 'Invalid terminal action' USING ERRCODE='22023';
    END IF;
    -- Serialize with the existing confirmation/cancellation trigger.
    PERFORM 1 FROM cryptopilot_planning.topup_plans WHERE plan_id=p_plan_id FOR UPDATE;
    IF NOT FOUND THEN RAISE EXCEPTION 'Plan not found' USING ERRCODE='P0002'; END IF;
    SELECT * INTO prior FROM cryptopilot_execution.plan_terminal_events
       WHERE plan_id=p_plan_id AND action=p_action;
    IF FOUND THEN
        IF prior.reason IS DISTINCT FROM clean_reason THEN
            RAISE EXCEPTION 'Existing decision differs' USING ERRCODE='23505';
        END IF;
        result := CASE p_action WHEN 'complete' THEN 'ALREADY_COMPLETED' ELSE 'ALREADY_ARCHIVED' END;
    ELSE
        state := cryptopilot_planning.lifecycle_status(p_plan_id);
        IF (p_action='complete' AND state->>'status' IS DISTINCT FROM 'AMOUNTS_COVERED')
           OR (p_action='archive' AND coalesce(state->>'status','') NOT IN ('COMPLETED','CANCELLED')) THEN
            RAISE EXCEPTION 'Plan not eligible for action' USING ERRCODE='23514';
        END IF;
        facts := cryptopilot_planning.execution_summary(p_plan_id);
        IF facts->>'scope' IS DISTINCT FROM 'owner_confirmed_links_only' THEN
            RAISE EXCEPTION 'Execution summary unavailable' USING ERRCODE='23514';
        END IF;
        INSERT INTO cryptopilot_execution.plan_terminal_events(plan_id,action,reason,snapshot)
        VALUES(p_plan_id,p_action,clean_reason,jsonb_build_object(
            'format','cryptopilot.htx.terminal-snapshot.v1',
            'lifecycle_before',state,'execution',facts,
            'cancellation',cryptopilot_planning.cancellation_summary(p_plan_id)))
        RETURNING * INTO prior;
        result := CASE p_action WHEN 'complete' THEN 'COMPLETED' ELSE 'ARCHIVED' END;
    END IF;
    RETURN jsonb_build_object('plan_id',prior.plan_id,'action',prior.action,
        'result',result,'occurred_at',prior.occurred_at,'reason',prior.reason);
END
$fn$;
ALTER FUNCTION cryptopilot_planning.owner_terminal_action(uuid,text,text) OWNER TO postgres;
REVOKE ALL ON FUNCTION cryptopilot_planning.owner_terminal_action(uuid,text,text) FROM PUBLIC,cryptopilot;
GRANT EXECUTE ON FUNCTION cryptopilot_planning.owner_terminal_action(uuid,text,text) TO cryptopilot;

SAVEPOINT terminal_test;
INSERT INTO cryptopilot_planning.topup_plans
(plan_id,created_at,source_revision,balance_observed_at,rules_observed_at,
 funding_currency,funding_amount,funding_rate_source,fee_percent,additional_minimum_usdt,
 budget_usdt,planned_spend_usdt,estimated_fee_usdt,remaining_usdt,snapshot)
SELECT p,clock_timestamp()-interval '2 minutes',0,clock_timestamp()-interval '3 minutes',
 clock_timestamp()-interval '3 minutes','USDT',10,'not_applicable',0.2,0,10,10,0.02,0,
 '{"format":"cryptopilot.htx.topup-plan.v1","targets":{"BTC":"50","ETH":"50"},"purchases":[{"asset":"BTC","amount_usdt":"5"},{"asset":"ETH","amount_usdt":"5"}]}'::jsonb
FROM unnest(ARRAY['eeeeeeee-0000-4000-8000-000000000674'::uuid,'eeeeeeee-0000-4000-8000-000000000675'::uuid]) p;
INSERT INTO cryptopilot_execution.fills
(execution_id,order_id,asset,executed_at,gross_qty,price_usdt,quote_amount_usdt,fee_qty,fee_asset,source)
VALUES
('9999999999999999999999999999999999999675','9999999999999999999999999999999999999675','BTC',clock_timestamp()-interval '1 minute',0.0002,50000,10,0.0000004,'BTC','authenticated_htx_api'),
('9999999999999999999999999999999999999676','9999999999999999999999999999999999999676','ETH',clock_timestamp()-interval '1 minute',0.0025,2000,5,0.01,'USDT','authenticated_htx_api'),
('9999999999999999999999999999999999999677','9999999999999999999999999999999999999677','BTC',clock_timestamp()-interval '1 minute',0.0001,50000,5,0,'BTC','authenticated_htx_api');
SET LOCAL ROLE cryptopilot;
DO $test$
DECLARE
 a uuid := 'eeeeeeee-0000-4000-8000-000000000674';
 b uuid := 'eeeeeeee-0000-4000-8000-000000000675';
 f text := '9999999999999999999999999999999999999675';
 g text := '9999999999999999999999999999999999999676';
 h text := '9999999999999999999999999999999999999677';
 r jsonb; retry jsonb; snap jsonb;
BEGIN
 BEGIN
    PERFORM cryptopilot_planning.owner_terminal_action(a,'archive','synthetic');
    RAISE EXCEPTION 'Open archive allowed';
 EXCEPTION WHEN check_violation THEN NULL; END;
 BEGIN
    PERFORM cryptopilot_planning.owner_terminal_action(a,'complete',' ');
    RAISE EXCEPTION 'Blank reason allowed';
 EXCEPTION WHEN invalid_parameter_value THEN NULL; END;
 PERFORM cryptopilot_planning.owner_confirm_execution(a,f,'synthetic');
 BEGIN
    PERFORM cryptopilot_planning.owner_terminal_action(a,'complete','synthetic');
    RAISE EXCEPTION 'Cross-asset coverage allowed';
 EXCEPTION WHEN check_violation THEN NULL; END;
 PERFORM cryptopilot_planning.owner_confirm_execution(a,g,'synthetic');
 r := cryptopilot_planning.owner_terminal_action(a,'complete','synthetic');
 retry := cryptopilot_planning.owner_terminal_action(a,'complete','synthetic');
 IF r->>'result' IS DISTINCT FROM 'COMPLETED' OR retry->>'result' IS DISTINCT FROM 'ALREADY_COMPLETED'
    OR r->>'occurred_at' IS DISTINCT FROM retry->>'occurred_at'
 THEN RAISE EXCEPTION 'Completion retry failed'; END IF;
 snap := cryptopilot_planning.terminal_summary(a)->'complete'->'snapshot';
 IF snap#>>'{lifecycle_before,status}' IS DISTINCT FROM 'AMOUNTS_COVERED'
    OR (snap#>>'{execution,confirmed_quote_usdt}')::numeric IS DISTINCT FROM 15::numeric
    OR (snap#>>'{execution,assets,0,net_base_quantity}')::numeric IS DISTINCT FROM 0.0001996
    OR (snap#>>'{execution,assets,0,fees_by_currency,BTC}')::numeric IS DISTINCT FROM 0.0000004
    OR (snap#>>'{execution,assets,1,fees_by_currency,USDT}')::numeric IS DISTINCT FROM 0.01
 THEN RAISE EXCEPTION 'Exact snapshot incorrect'; END IF;
 BEGIN
    PERFORM cryptopilot_planning.owner_terminal_action(a,'complete','different');
    RAISE EXCEPTION 'Changed reason accepted';
 EXCEPTION WHEN unique_violation THEN NULL; END;
 BEGIN
    PERFORM cryptopilot_planning.owner_confirm_execution(a,h,'synthetic');
    RAISE EXCEPTION 'New link allowed after completion';
 EXCEPTION WHEN check_violation THEN NULL; END;
 BEGIN
    PERFORM cryptopilot_planning.owner_cancel_plan(a,'synthetic');
    RAISE EXCEPTION 'Cancellation allowed after completion';
 EXCEPTION WHEN check_violation THEN NULL; END;
 IF cryptopilot_planning.owner_confirm_execution(a,f,'synthetic') IS DISTINCT FROM 'ALREADY_CONFIRMED'
    OR jsonb_array_length(cryptopilot_planning.execution_candidates(a,100,0)->'candidates') IS DISTINCT FROM 0
 THEN RAISE EXCEPTION 'Closed plan candidate/retry mismatch'; END IF;
 r := cryptopilot_planning.owner_terminal_action(a,'archive','synthetic');
 retry := cryptopilot_planning.owner_terminal_action(a,'archive','synthetic');
 IF r->>'result' IS DISTINCT FROM 'ARCHIVED' OR retry->>'result' IS DISTINCT FROM 'ALREADY_ARCHIVED'
    OR r->>'occurred_at' IS DISTINCT FROM retry->>'occurred_at'
    OR cryptopilot_planning.lifecycle_status(a)->>'status' IS DISTINCT FROM 'COMPLETED'
    OR (cryptopilot_planning.lifecycle_status(a)->>'archived')::boolean IS DISTINCT FROM true
 THEN RAISE EXCEPTION 'Archive retry or status mismatch'; END IF;
 PERFORM cryptopilot_planning.owner_cancel_plan(b,'synthetic');
 BEGIN
    PERFORM cryptopilot_planning.owner_terminal_action(b,'complete','synthetic');
    RAISE EXCEPTION 'Cancelled plan completed';
 EXCEPTION WHEN check_violation THEN NULL; END;
 PERFORM cryptopilot_planning.owner_terminal_action(b,'archive','synthetic');
 IF cryptopilot_planning.lifecycle_status(b)->>'status' IS DISTINCT FROM 'CANCELLED'
    OR (cryptopilot_planning.lifecycle_status(b)->>'archived')::boolean IS DISTINCT FROM true
 THEN RAISE EXCEPTION 'Cancelled archive mismatch'; END IF;
 BEGIN
    PERFORM 1 FROM cryptopilot_execution.plan_terminal_events LIMIT 1;
    RAISE EXCEPTION 'Private read allowed';
 EXCEPTION WHEN insufficient_privilege THEN NULL; END;
 RAISE NOTICE 'TERMINAL SELF TEST: coverage, exact facts, retries, conflicts, archive, ACL OK';
END
$test$;
RESET ROLE;
ROLLBACK TO SAVEPOINT terminal_test;
RELEASE SAVEPOINT terminal_test;
DO $test$
BEGIN
 IF EXISTS(SELECT 1 FROM cryptopilot_execution.plan_terminal_events)
 OR EXISTS(SELECT 1 FROM cryptopilot_planning.topup_plans WHERE plan_id IN
 ('eeeeeeee-0000-4000-8000-000000000674','eeeeeeee-0000-4000-8000-000000000675'))
 OR EXISTS(SELECT 1 FROM cryptopilot_execution.fills WHERE execution_id IN
 ('9999999999999999999999999999999999999675','9999999999999999999999999999999999999676','9999999999999999999999999999999999999677'))
 OR has_schema_privilege('cryptopilot','cryptopilot_execution','USAGE,CREATE')
 OR has_table_privilege('cryptopilot','cryptopilot_execution.plan_terminal_events','SELECT,INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER')
 OR EXISTS(SELECT 1 FROM pg_proc p CROSS JOIN LATERAL aclexplode(coalesce(p.proacl,acldefault('f',p.proowner))) a
   WHERE p.oid IN ('cryptopilot_planning.owner_terminal_action(uuid,text,text)'::regprocedure,
                   'cryptopilot_planning.terminal_summary(uuid)'::regprocedure)
      AND a.grantee=0 AND a.privilege_type='EXECUTE')
 THEN RAISE EXCEPTION 'Terminal rollback or ACL failed'; END IF;
 RAISE NOTICE 'TERMINAL FIXTURE ROLLBACK AND ACL: OK';
END
$test$;
