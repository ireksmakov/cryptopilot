
SET LOCAL lock_timeout='5s';
SET LOCAL statement_timeout='30s';
SET LOCAL timezone='UTC';

CREATE FUNCTION
cryptopilot_execution.backfill_plan_history(
    p_plan_id uuid
)
RETURNS text
LANGUAGE plpgsql
VOLATILE
SECURITY INVOKER
SET search_path=pg_catalog,pg_temp
AS $fn$
DECLARE

    v_created_at timestamptz;
    v_status text;
    v_count bigint;

BEGIN

    IF current_user<>'postgres' THEN
        RAISE EXCEPTION
            'Administrator required'
            USING ERRCODE='42501';
    END IF;

    IF current_setting(
        'transaction_isolation'
    ) <> 'read committed'
    THEN
        RAISE EXCEPTION
            'Read committed required'
            USING ERRCODE='22023';
    END IF;

    IF p_plan_id IS NULL THEN
        RAISE EXCEPTION
            'Plan identifier required'
            USING ERRCODE='22023';
    END IF;

    SELECT created_at
    INTO v_created_at
    FROM cryptopilot_planning.topup_plans
    WHERE plan_id=p_plan_id
    FOR UPDATE;

    IF NOT FOUND THEN
        RAISE EXCEPTION
            'Plan not found'
            USING ERRCODE='P0002';
    END IF;

    IF v_created_at IS NULL
       OR NOT isfinite(v_created_at)
       OR v_created_at>clock_timestamp()
    THEN
        RAISE EXCEPTION
            'Invalid historical creation time'
            USING ERRCODE='23514';
    END IF;

    v_status :=
        cryptopilot_planning.lifecycle_status(
            p_plan_id
        )->>'status';

    IF v_status
        IS DISTINCT FROM 'AWAITING_CONFIRMATION'

    OR EXISTS (
        SELECT 1
        FROM cryptopilot_execution.plan_fill_links
        WHERE plan_id=p_plan_id
    )

    OR EXISTS (
        SELECT 1
        FROM cryptopilot_execution.plan_cancellations
        WHERE plan_id=p_plan_id
    )

    OR EXISTS (
        SELECT 1
        FROM cryptopilot_execution.plan_completions
        WHERE plan_id=p_plan_id
    )

    OR EXISTS (
        SELECT 1
        FROM cryptopilot_execution.plan_archives
        WHERE plan_id=p_plan_id
    )

    THEN

        RAISE EXCEPTION
            'Complex historical reconstruction required'
            USING ERRCODE='23514';

    END IF;

    SELECT count(*)
    INTO v_count
    FROM cryptopilot_execution.plan_status_events
    WHERE plan_id=p_plan_id;

    IF v_count>0 THEN

        IF v_count=1 AND EXISTS (

            SELECT 1
            FROM cryptopilot_execution.plan_status_events

            WHERE plan_id=p_plan_id
              AND event_type='PLAN_CREATED'
              AND previous_status IS NULL
              AND new_status='AWAITING_CONFIRMATION'
              AND occurred_at=v_created_at
              AND reason IS NULL
              AND execution_id IS NULL
              AND source IN ('LIVE','RECONSTRUCTED')
              AND recorded_at>=occurred_at

        ) THEN

            RETURN 'ALREADY_PRESENT';

        END IF;

        RAISE EXCEPTION
            'Existing history requires review'
            USING ERRCODE='23514';

    END IF;

    INSERT INTO
        cryptopilot_execution.plan_status_events
    (
        plan_id,
        event_type,
        previous_status,
        new_status,
        occurred_at,
        reason,
        execution_id,
        source,
        metadata
    )
    VALUES
    (
        p_plan_id,
        'PLAN_CREATED',
        NULL,
        'AWAITING_CONFIRMATION',
        v_created_at,
        NULL,
        NULL,
        'RECONSTRUCTED',
        '{}'::jsonb
    );

    RETURN 'BACKFILLED';

END;
$fn$;

ALTER FUNCTION
cryptopilot_execution.backfill_plan_history(uuid)
OWNER TO postgres;

REVOKE ALL ON FUNCTION
cryptopilot_execution.backfill_plan_history(uuid)
FROM PUBLIC,cryptopilot;

