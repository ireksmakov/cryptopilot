-- Execute in the same transaction as the reader migration, in a disposable clone only.
DO $guard$
BEGIN
    IF current_database() <> 'cryptopilot_readcheck_674'
       OR current_user <> 'postgres'
       OR (SELECT datconnlimit FROM pg_database WHERE datname=current_database()) IS DISTINCT FROM 0
    THEN RAISE EXCEPTION 'Isolated reader test database required'; END IF;
    IF (SELECT count(*) FROM cryptopilot_planning.topup_plans) <> 1
       OR (SELECT count(*) FROM cryptopilot_execution.plan_status_events) <> 1
       OR NOT EXISTS (SELECT 1 FROM cryptopilot_execution.plan_status_events
           WHERE event_type='PLAN_CREATED' AND source='RECONSTRUCTED' AND new_status='AWAITING_CONFIRMATION')
    THEN RAISE EXCEPTION 'Unexpected baseline'; END IF;
    IF NOT has_function_privilege('cryptopilot','cryptopilot_planning.plan_history(uuid,integer,bigint)','EXECUTE')
       OR has_schema_privilege('cryptopilot','cryptopilot_execution','USAGE')
       OR has_table_privilege('cryptopilot','cryptopilot_execution.plan_status_events','SELECT,INSERT,UPDATE,DELETE,TRUNCATE')
       OR EXISTS (
           SELECT 1 FROM pg_proc p
           CROSS JOIN LATERAL aclexplode(coalesce(p.proacl,acldefault('f',p.proowner))) a
           WHERE p.oid='cryptopilot_planning.plan_history(uuid,integer,bigint)'::regprocedure
           AND a.grantee=0 AND a.privilege_type='EXECUTE'
       )
    THEN RAISE EXCEPTION 'Reader permissions mismatch'; END IF;
    RAISE NOTICE '01 READER PRIVILEGES: OK';
END;
$guard$;
SELECT set_config('cp674.read_plan',plan_id::text,true) AS plan_setting FROM cryptopilot_planning.topup_plans \gset
SAVEPOINT reader_test;
SET LOCAL ROLE cryptopilot;
DO $test$
DECLARE
    p uuid := current_setting('cp674.read_plan')::uuid;
    missing uuid := 'ffffffff-0000-4000-8000-000000067461';
    j jsonb;
    cursor_id bigint;
BEGIN
    j := cryptopilot_planning.plan_history(p,1,0);
    IF j->>'scope' IS DISTINCT FROM 'stored_plan_status_events_only'
       OR j->>'plan_id' IS DISTINCT FROM p::text
       OR jsonb_array_length(j->'events') IS DISTINCT FROM 1
       OR j#>>'{events,0,source}' IS DISTINCT FROM 'RECONSTRUCTED'
       OR j#>>'{events,0,event_type}' IS DISTINCT FROM 'PLAN_CREATED'
       OR j->'has_more' IS DISTINCT FROM 'false'::jsonb
       OR j->'next_after_event_id' IS DISTINCT FROM 'null'::jsonb
       OR (j->'events'->0) ? 'metadata'
    THEN RAISE EXCEPTION 'Initial history response invalid'; END IF;
    cursor_id := (j#>>'{events,0,event_id}')::bigint;
    IF cursor_id IS NULL THEN RAISE EXCEPTION 'Missing event identifier'; END IF;
    RAISE NOTICE '02 RECONSTRUCTED HISTORY READ: OK';

    j := cryptopilot_planning.plan_history(p,10,cursor_id);
    IF j->'events' IS DISTINCT FROM '[]'::jsonb OR j->'has_more' IS DISTINCT FROM 'false'::jsonb
    THEN RAISE EXCEPTION 'Empty page invalid'; END IF;
    IF cryptopilot_planning.plan_history(missing,10,0) IS NOT NULL
    THEN RAISE EXCEPTION 'Missing plan not handled'; END IF;
    RAISE NOTICE '03 EMPTY PAGE AND MISSING PLAN: OK';

    BEGIN
        PERFORM cryptopilot_planning.plan_history(p,101,0);
        RAISE EXCEPTION 'Invalid limit accepted';
    EXCEPTION WHEN SQLSTATE '22023' THEN NULL;
    END;
    BEGIN
        PERFORM cryptopilot_planning.plan_history(p,1,-1);
        RAISE EXCEPTION 'Invalid cursor accepted';
    EXCEPTION WHEN SQLSTATE '22023' THEN NULL;
    END;
    BEGIN
        PERFORM cryptopilot_planning.plan_history(NULL::uuid,1,0);
        RAISE EXCEPTION 'Null plan accepted';
    EXCEPTION WHEN SQLSTATE '22023' THEN NULL;
    END;
    RAISE NOTICE '04 INVALID ARGUMENTS BLOCKED: OK';

    BEGIN
        PERFORM event_id FROM cryptopilot_execution.plan_status_events;
        RAISE EXCEPTION 'Direct journal access accepted';
    EXCEPTION WHEN insufficient_privilege THEN NULL;
    END;
    RAISE NOTICE '05 DIRECT JOURNAL READ BLOCKED: OK';

    IF cryptopilot_planning.owner_cancel_plan(p,'Synthetic reader pagination test')->>'result'
        IS DISTINCT FROM 'CANCELLED'
    THEN RAISE EXCEPTION 'Synthetic cancellation failed'; END IF;
    IF cryptopilot_planning.owner_archive_plan(p,true)->>'result' IS DISTINCT FROM 'ARCHIVED'
    THEN RAISE EXCEPTION 'Synthetic archive failed'; END IF;

    j := cryptopilot_planning.plan_history(p,1,0);
    IF j->'has_more' IS DISTINCT FROM 'true'::jsonb
       OR (j->>'next_after_event_id')::bigint IS DISTINCT FROM cursor_id
       OR j#>>'{events,0,source}' IS DISTINCT FROM 'RECONSTRUCTED'
    THEN RAISE EXCEPTION 'First page invalid'; END IF;

    j := cryptopilot_planning.plan_history(p,1,cursor_id);
    IF j->'has_more' IS DISTINCT FROM 'true'::jsonb
       OR j#>>'{events,0,new_status}' IS DISTINCT FROM 'CANCELLED'
       OR j#>>'{events,0,source}' IS DISTINCT FROM 'LIVE'
       OR (j->>'next_after_event_id')::bigint IS NULL
       OR (j->>'next_after_event_id')::bigint <= cursor_id
       OR (j->>'next_after_event_id')::bigint IS DISTINCT FROM (j#>>'{events,0,event_id}')::bigint
    THEN RAISE EXCEPTION 'Second page invalid'; END IF;

    cursor_id := (j->>'next_after_event_id')::bigint;
    j := cryptopilot_planning.plan_history(p,1,cursor_id);
    IF j->'has_more' IS DISTINCT FROM 'false'::jsonb
       OR j->'next_after_event_id' IS DISTINCT FROM 'null'::jsonb
       OR j#>>'{events,0,new_status}' IS DISTINCT FROM 'ARCHIVED'
       OR j#>>'{events,0,source}' IS DISTINCT FROM 'LIVE'
    THEN RAISE EXCEPTION 'Last page invalid'; END IF;
    RAISE NOTICE '06 MIXED HISTORY CURSOR PAGINATION: OK';
END;
$test$;
RESET ROLE;
ROLLBACK TO SAVEPOINT reader_test;
RELEASE SAVEPOINT reader_test;
SET LOCAL ROLE cryptopilot;
DO $test$
DECLARE j jsonb;
BEGIN
    j := cryptopilot_planning.plan_history(current_setting('cp674.read_plan')::uuid,100,0);
    IF jsonb_array_length(j->'events') IS DISTINCT FROM 1
       OR j#>>'{events,0,source}' IS DISTINCT FROM 'RECONSTRUCTED'
    THEN RAISE EXCEPTION 'Rollback verification failed'; END IF;
    RAISE NOTICE '07 ORIGINAL HISTORY AFTER ROLLBACK: OK';
END;
$test$;
RESET ROLE;
\echo ===== ALL SQL HISTORY READER TESTS PASSED =====
