
SET LOCAL lock_timeout = '5s';
SET LOCAL statement_timeout = '30s';
SET LOCAL timezone = 'UTC';

CREATE FUNCTION
cryptopilot_execution.record_plan_history_event(
    p_plan_id uuid,
    p_event_type text,
    p_previous_status text,
    p_execution_id text
)
RETURNS bigint
LANGUAGE plpgsql
VOLATILE
SECURITY INVOKER
SET search_path = pg_catalog, pg_temp
AS $fn$
DECLARE

    v_time timestamptz;
    v_reason text;
    v_terminal text;
    v_status text;
    v_state jsonb;
    v_metadata jsonb := '{}'::jsonb;
    v_event_id bigint;

BEGIN

    IF current_user <> 'postgres' THEN
        RAISE EXCEPTION
            'Internal history function'
            USING ERRCODE='42501';
    END IF;

    IF current_setting(
        'transaction_isolation'
    ) <> 'read committed' THEN
        RAISE EXCEPTION
            'Read committed required'
            USING ERRCODE='22023';
    END IF;

    IF p_plan_id IS NULL THEN
        RAISE EXCEPTION
            'Plan identifier required'
            USING ERRCODE='22023';
    END IF;

    IF p_event_type IS NULL
       OR p_event_type NOT IN (
           'PLAN_CREATED',
           'EXECUTION_CONFIRMED',
           'PLAN_CANCELLED',
           'PLAN_COMPLETED',
           'PLAN_ARCHIVED'
       )
    THEN
        RAISE EXCEPTION
            'Unknown history event'
            USING ERRCODE='22023';
    END IF;

    IF (
        p_event_type='EXECUTION_CONFIRMED'
    ) <> (
        p_execution_id IS NOT NULL
    ) THEN
        RAISE EXCEPTION
            'Invalid execution reference'
            USING ERRCODE='22023';
    END IF;

    IF (
        p_event_type='PLAN_CREATED'
        AND p_previous_status IS NOT NULL
    ) OR (
        p_event_type<>'PLAN_CREATED'
        AND p_previous_status IS NULL
    ) THEN
        RAISE EXCEPTION
            'Invalid previous status'
            USING ERRCODE='22023';
    END IF;

    PERFORM 1
    FROM cryptopilot_planning.topup_plans
    WHERE plan_id=p_plan_id
    FOR UPDATE;

    IF NOT FOUND THEN
        RAISE EXCEPTION
            'Plan not found'
            USING ERRCODE='P0002';
    END IF;

    CASE p_event_type

        WHEN 'PLAN_CREATED' THEN

            SELECT created_at
            INTO STRICT v_time
            FROM cryptopilot_planning.topup_plans
            WHERE plan_id=p_plan_id;

        WHEN 'EXECUTION_CONFIRMED' THEN

            SELECT linked_at,reason
            INTO STRICT v_time,v_reason
            FROM cryptopilot_execution.plan_fill_links
            WHERE plan_id=p_plan_id
              AND execution_id=p_execution_id
              AND confirmation='owner_confirmed';

        WHEN 'PLAN_CANCELLED' THEN

            SELECT cancelled_at,reason
            INTO STRICT v_time,v_reason
            FROM cryptopilot_execution.plan_cancellations
            WHERE plan_id=p_plan_id;

        WHEN 'PLAN_COMPLETED' THEN

            SELECT completed_at
            INTO STRICT v_time
            FROM cryptopilot_execution.plan_completions
            WHERE plan_id=p_plan_id;

        WHEN 'PLAN_ARCHIVED' THEN

            SELECT archived_at,terminal_status
            INTO STRICT v_time,v_terminal
            FROM cryptopilot_execution.plan_archives
            WHERE plan_id=p_plan_id;

            v_metadata := jsonb_build_object(
                'terminal_status',v_terminal
            );

    END CASE;

    v_state :=
        cryptopilot_planning.lifecycle_status(
            p_plan_id
        );

    v_status := v_state->>'status';

    IF v_status IS NULL THEN
        RAISE EXCEPTION
            'Lifecycle status unavailable'
            USING ERRCODE='23514';
    END IF;

    IF p_event_type='PLAN_CANCELLED'
       AND v_status<>'CANCELLED'
    THEN
        RAISE EXCEPTION
            'Cancellation status mismatch'
            USING ERRCODE='23514';
    END IF;

    IF p_event_type='PLAN_COMPLETED'
       AND v_status<>'COMPLETED'
    THEN
        RAISE EXCEPTION
            'Completion status mismatch'
            USING ERRCODE='23514';
    END IF;

    IF p_event_type='PLAN_ARCHIVED'
       AND (
           v_state->>'archived'
               IS DISTINCT FROM 'true'
           OR v_terminal
               IS DISTINCT FROM p_previous_status
           OR v_terminal NOT IN (
               'COMPLETED','CANCELLED'
           )
       )
    THEN
        RAISE EXCEPTION
            'Archive status mismatch'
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
    VALUES (
        p_plan_id,
        p_event_type,
        p_previous_status,
        v_status,
        v_time,
        v_reason,
        p_execution_id,
        'LIVE',
        v_metadata
    )
    RETURNING event_id INTO v_event_id;

    RETURN v_event_id;

END;
$fn$;

ALTER FUNCTION
    cryptopilot_execution.record_plan_history_event(
        uuid,text,text,text
    )
OWNER TO postgres;

REVOKE ALL ON FUNCTION
    cryptopilot_execution.record_plan_history_event(
        uuid,text,text,text
    )
FROM PUBLIC,cryptopilot;

COMMENT ON FUNCTION
    cryptopilot_execution.record_plan_history_event(
        uuid,text,text,text
    )
IS 'Internal transactional history event recorder, CRYPTOPILOT 67.4';

