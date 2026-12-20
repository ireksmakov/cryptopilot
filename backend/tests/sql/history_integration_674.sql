-- CRYPTOPILOT 67.4.5.5: reconstructed/live history integration.
-- Run only against an isolated disposable clone. No exchange connections.
BEGIN ISOLATION LEVEL READ COMMITTED;
SET LOCAL statement_timeout = '30s';
SET LOCAL lock_timeout = '5s';
SET LOCAL timezone = 'UTC';

DO $guard$
BEGIN
    IF current_database() <> 'cryptopilot_gitcheck_674'
       OR current_user <> 'postgres'
       OR (SELECT datconnlimit FROM pg_database
           WHERE datname=current_database()) IS DISTINCT FROM 0
    THEN
        RAISE EXCEPTION 'Isolated integration clone required';
    END IF;
    IF (SELECT count(*) FROM cryptopilot_planning.topup_plans) <> 1
       OR (SELECT count(*) FROM cryptopilot_execution.plan_status_events) <> 1
       OR EXISTS (SELECT 1 FROM cryptopilot_execution.plan_fill_links)
       OR EXISTS (SELECT 1 FROM cryptopilot_execution.plan_cancellations)
       OR EXISTS (SELECT 1 FROM cryptopilot_execution.plan_completions)
       OR EXISTS (SELECT 1 FROM cryptopilot_execution.plan_archives)
    THEN
        RAISE EXCEPTION 'Unsupported historical baseline';
    END IF;
END;
$guard$;

CREATE TEMP TABLE cp_baseline AS
SELECT p.plan_id, to_jsonb(p) AS original_plan, to_jsonb(h) AS original_event
FROM cryptopilot_planning.topup_plans p
JOIN cryptopilot_execution.plan_status_events h USING (plan_id)
WHERE h.event_type='PLAN_CREATED'
  AND h.source='RECONSTRUCTED'
  AND h.previous_status IS NULL
  AND h.new_status='AWAITING_CONFIRMATION'
  AND h.occurred_at=p.created_at
  AND h.recorded_at>=h.occurred_at
  AND cryptopilot_planning.lifecycle_status(p.plan_id)->>'status'='AWAITING_CONFIRMATION';

DO $check$
BEGIN
    IF (SELECT count(*) FROM cp_baseline) <> 1 THEN
        RAISE EXCEPTION 'Reconstructed event mismatch';
    END IF;
    RAISE NOTICE '01 RECONSTRUCTED BASELINE: OK';
END;
$check$;

CREATE TEMP TABLE cp_purchases AS
SELECT item->>'asset' AS asset, (item->>'amount_usdt')::numeric AS amount, ord
FROM cryptopilot_planning.topup_plans p
CROSS JOIN LATERAL jsonb_array_elements(p.snapshot->'purchases')
    WITH ORDINALITY AS j(item,ord);

DO $check$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM cp_purchases WHERE amount>0)
       OR EXISTS (SELECT 1 FROM cp_purchases WHERE asset IS NULL
           OR amount IS NULL OR amount<0 OR amount::text IN ('NaN','Infinity','-Infinity'))
       OR EXISTS (SELECT asset FROM cp_purchases WHERE amount>0 GROUP BY asset HAVING count(*)>1)
    THEN
        RAISE EXCEPTION 'Unsupported purchase snapshot';
    END IF;
END;
$check$;

CREATE TEMP TABLE cp_fixtures AS
WITH p AS (
    SELECT asset,amount,row_number() OVER (ORDER BY ord) AS n
    FROM cp_purchases WHERE amount>0
), legs AS (
    SELECT asset,n,1 AS leg,CASE WHEN n=1 THEN amount/2 ELSE amount END AS amount FROM p
    UNION ALL
    SELECT asset,n,2,amount-amount/2 FROM p WHERE n=1
), numbered AS (
    SELECT asset,amount,row_number() OVER (ORDER BY n,leg) AS idx FROM legs
)
SELECT idx,asset,amount,'67455'||lpad(idx::text,5,'0')||repeat('0',20) AS execution_id
FROM numbered;

DO $check$
BEGIN
    IF (SELECT count(*) FROM cp_fixtures) NOT BETWEEN 2 AND 1000
       OR EXISTS (SELECT 1 FROM cp_fixtures WHERE amount<=0)
       OR EXISTS (SELECT 1 FROM cp_fixtures f JOIN cryptopilot_execution.fills x USING (execution_id))
    THEN
        RAISE EXCEPTION 'Unsafe synthetic fixtures';
    END IF;
END;
$check$;

INSERT INTO cryptopilot_execution.fills
(execution_id,order_id,asset,executed_at,gross_qty,price_usdt,quote_amount_usdt,fee_qty,fee_asset,source)
SELECT execution_id,execution_id,asset,clock_timestamp(),amount,1,amount,0,asset,'authenticated_htx_api'
FROM cp_fixtures ORDER BY idx;

-- Values are derived locally; no actual plan IDs or amounts are stored in Git.
SELECT set_config('cp674.plan',plan_id::text,true) AS plan_setting FROM cp_baseline \gset
SELECT set_config('cp674.count',count(*)::text,true) AS count_setting FROM cp_fixtures \gset
SAVEPOINT scenario;

SET LOCAL ROLE cryptopilot;
DO $test$
DECLARE
    p uuid := current_setting('cp674.plan')::uuid;
    n integer := current_setting('cp674.count')::integer;
    i integer;
    s text;
BEGIN
    FOR i IN 1..n LOOP
        IF cryptopilot_planning.owner_confirm_execution(
            p,'67455'||lpad(i::text,5,'0')||repeat('0',20),'Synthetic history integration'
        ) IS DISTINCT FROM 'OWNER_CONFIRMED' THEN
            RAISE EXCEPTION 'Execution confirmation failed';
        END IF;
        s := cryptopilot_planning.lifecycle_status(p)->>'status';
        IF s IS DISTINCT FROM (CASE WHEN i=n THEN 'AMOUNTS_COVERED' ELSE 'PARTIAL' END) THEN
            RAISE EXCEPTION 'Coverage state mismatch: %',s;
        END IF;
    END LOOP;
    IF cryptopilot_planning.owner_complete_plan(p,true)->>'result' IS DISTINCT FROM 'COMPLETED' THEN
        RAISE EXCEPTION 'Completion failed';
    END IF;
    IF cryptopilot_planning.owner_archive_plan(p,true)->>'result' IS DISTINCT FROM 'ARCHIVED' THEN
        RAISE EXCEPTION 'Archive failed';
    END IF;
    IF cryptopilot_planning.owner_archive_plan(p,true)->>'result' IS DISTINCT FROM 'ALREADY_ARCHIVED' THEN
        RAISE EXCEPTION 'Archive retry failed';
    END IF;
    IF cryptopilot_planning.lifecycle_status(p)->>'status' IS DISTINCT FROM 'ARCHIVED' THEN
        RAISE EXCEPTION 'Final lifecycle mismatch';
    END IF;
    RAISE NOTICE '02 COMPLETION AND ARCHIVE: OK';
END;
$test$;
RESET ROLE;

DO $verify$
DECLARE
    p uuid := current_setting('cp674.plan')::uuid;
    n integer := current_setting('cp674.count')::integer;
BEGIN
    IF (SELECT count(*) FROM cryptopilot_execution.plan_status_events WHERE plan_id=p) <> n+3
       OR (SELECT count(*) FROM cryptopilot_execution.plan_status_events WHERE plan_id=p AND source='RECONSTRUCTED') <> 1
       OR (SELECT count(*) FROM cryptopilot_execution.plan_status_events WHERE plan_id=p AND source='LIVE') <> n+2
       OR (SELECT count(*) FROM cryptopilot_execution.plan_status_events WHERE plan_id=p AND event_type='EXECUTION_CONFIRMED') <> n
       OR NOT EXISTS (SELECT 1 FROM cryptopilot_execution.plan_completions WHERE plan_id=p AND financial_snapshot IS NOT NULL)
       OR NOT EXISTS (SELECT 1 FROM cryptopilot_execution.plan_archives WHERE plan_id=p AND terminal_status='COMPLETED' AND archive_snapshot IS NOT NULL)
    THEN
        RAISE EXCEPTION 'Completed history mismatch';
    END IF;
    IF EXISTS (
        SELECT 1 FROM (
            SELECT previous_status,lag(new_status) OVER (ORDER BY event_id) AS prior,
                   occurred_at,lag(occurred_at) OVER (ORDER BY event_id) AS prior_time
            FROM cryptopilot_execution.plan_status_events WHERE plan_id=p
        ) x WHERE previous_status IS DISTINCT FROM prior OR occurred_at<prior_time
    ) THEN
        RAISE EXCEPTION 'Broken status history';
    END IF;
    IF (SELECT to_jsonb(h) FROM cryptopilot_execution.plan_status_events h WHERE plan_id=p AND source='RECONSTRUCTED')
       IS DISTINCT FROM (SELECT original_event FROM cp_baseline)
       OR (SELECT to_jsonb(t) FROM cryptopilot_planning.topup_plans t WHERE plan_id=p)
       IS DISTINCT FROM (SELECT original_plan FROM cp_baseline)
    THEN
        RAISE EXCEPTION 'Original history or plan modified';
    END IF;
    RAISE NOTICE '03 COMPLETED MIXED HISTORY: OK';
END;
$verify$;

ROLLBACK TO SAVEPOINT scenario;
SET LOCAL ROLE cryptopilot;
DO $test$
DECLARE p uuid := current_setting('cp674.plan')::uuid;
BEGIN
    IF cryptopilot_planning.owner_confirm_execution(
        p,'67455'||lpad('1',5,'0')||repeat('0',20),'Synthetic partial cancellation'
    ) IS DISTINCT FROM 'OWNER_CONFIRMED' THEN
        RAISE EXCEPTION 'Partial confirmation failed';
    END IF;
    IF cryptopilot_planning.lifecycle_status(p)->>'status' IS DISTINCT FROM 'PARTIAL' THEN
        RAISE EXCEPTION 'Partial status missing';
    END IF;
    IF cryptopilot_planning.owner_cancel_plan(p,'Synthetic cancellation')->>'result' IS DISTINCT FROM 'CANCELLED' THEN
        RAISE EXCEPTION 'Cancellation failed';
    END IF;
    IF cryptopilot_planning.owner_archive_plan(p,true)->>'result' IS DISTINCT FROM 'ARCHIVED' THEN
        RAISE EXCEPTION 'Cancelled plan archive failed';
    END IF;
    RAISE NOTICE '04 PARTIAL CANCELLATION AND ARCHIVE: OK';
END;
$test$;
RESET ROLE;

DO $verify$
DECLARE p uuid := current_setting('cp674.plan')::uuid;
BEGIN
    IF (SELECT array_agg(new_status ORDER BY event_id) FROM cryptopilot_execution.plan_status_events WHERE plan_id=p)
       IS DISTINCT FROM ARRAY['AWAITING_CONFIRMATION','PARTIAL','CANCELLED','ARCHIVED']::text[]
       OR (SELECT array_agg(previous_status ORDER BY event_id) FROM cryptopilot_execution.plan_status_events WHERE plan_id=p)
       IS DISTINCT FROM ARRAY[NULL,'AWAITING_CONFIRMATION','PARTIAL','CANCELLED']::text[]
       OR (SELECT array_agg(source ORDER BY event_id) FROM cryptopilot_execution.plan_status_events WHERE plan_id=p)
       IS DISTINCT FROM ARRAY['RECONSTRUCTED','LIVE','LIVE','LIVE']::text[]
       OR NOT EXISTS (SELECT 1 FROM cryptopilot_execution.plan_archives WHERE plan_id=p AND terminal_status='CANCELLED')
       OR EXISTS (SELECT 1 FROM cryptopilot_execution.plan_completions WHERE plan_id=p)
    THEN
        RAISE EXCEPTION 'Cancelled mixed history mismatch';
    END IF;
    IF (SELECT to_jsonb(h) FROM cryptopilot_execution.plan_status_events h WHERE plan_id=p AND source='RECONSTRUCTED')
       IS DISTINCT FROM (SELECT original_event FROM cp_baseline)
       OR (SELECT to_jsonb(t) FROM cryptopilot_planning.topup_plans t WHERE plan_id=p)
       IS DISTINCT FROM (SELECT original_plan FROM cp_baseline)
    THEN
        RAISE EXCEPTION 'Original plan or history modified';
    END IF;
    RAISE NOTICE '05 CANCELLED MIXED HISTORY: OK';
END;
$verify$;

ROLLBACK;
BEGIN READ ONLY;
DO $verify$
BEGIN
    IF (SELECT count(*) FROM cryptopilot_execution.plan_status_events)<>1
       OR NOT EXISTS (SELECT 1 FROM cryptopilot_execution.plan_status_events WHERE source='RECONSTRUCTED' AND new_status='AWAITING_CONFIRMATION')
       OR EXISTS (SELECT 1 FROM cryptopilot_execution.plan_fill_links)
       OR EXISTS (SELECT 1 FROM cryptopilot_execution.plan_cancellations)
       OR EXISTS (SELECT 1 FROM cryptopilot_execution.plan_completions)
       OR EXISTS (SELECT 1 FROM cryptopilot_execution.plan_archives)
    THEN
        RAISE EXCEPTION 'Rollback verification failed';
    END IF;
    RAISE NOTICE '06 SYNTHETIC LIFECYCLE ROLLBACK: OK';
END;
$verify$;
ROLLBACK;
\echo ===== 67.4.5.5 MIXED HISTORY INTEGRATION TESTS PASSED =====
