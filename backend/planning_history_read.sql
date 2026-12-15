-- Controlled read interface for stored plan history.
-- Apply in a transaction after the history schema and backfill.
SET LOCAL lock_timeout = '5s';
SET LOCAL statement_timeout = '30s';

CREATE FUNCTION cryptopilot_planning.plan_history(
    p_plan_id uuid,
    p_limit integer,
    p_after_event_id bigint
)
RETURNS jsonb
LANGUAGE plpgsql
STABLE
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
SET timezone = 'UTC'
AS $fn$
DECLARE
    v_events jsonb;
    v_has_more boolean;
    v_last_id bigint;
BEGIN
    IF p_plan_id IS NULL OR p_limit IS NULL
       OR p_limit NOT BETWEEN 1 AND 100
       OR p_after_event_id IS NULL OR p_after_event_id < 0
    THEN
        RAISE EXCEPTION 'Invalid history pagination arguments'
            USING ERRCODE = '22023';
    END IF;

    IF NOT EXISTS (
        SELECT 1 FROM cryptopilot_planning.topup_plans
        WHERE plan_id = p_plan_id
    ) THEN
        RETURN NULL;
    END IF;

    IF NOT EXISTS (
        SELECT 1 FROM cryptopilot_execution.plan_status_events
        WHERE plan_id = p_plan_id AND event_type = 'PLAN_CREATED'
    ) THEN
        RAISE EXCEPTION 'Plan history baseline unavailable'
            USING ERRCODE = '23514';
    END IF;

    WITH candidates AS (
        SELECT event_id, event_type, previous_status, new_status,
               occurred_at, recorded_at, reason, execution_id, source
        FROM cryptopilot_execution.plan_status_events
        WHERE plan_id = p_plan_id AND event_id > p_after_event_id
        ORDER BY event_id
        LIMIT p_limit + 1
    ), page AS (
        SELECT * FROM candidates ORDER BY event_id LIMIT p_limit
    )
    SELECT coalesce(jsonb_agg(to_jsonb(page) ORDER BY event_id), '[]'::jsonb),
           max(event_id),
           (SELECT count(*) > p_limit FROM candidates)
    INTO v_events, v_last_id, v_has_more
    FROM page;

    RETURN jsonb_build_object(
        'scope', 'stored_plan_status_events_only',
        'plan_id', p_plan_id,
        'events', v_events,
        'has_more', v_has_more,
        'next_after_event_id', CASE WHEN v_has_more THEN v_last_id ELSE NULL END
    );
END;
$fn$;

ALTER FUNCTION cryptopilot_planning.plan_history(uuid,integer,bigint)
    OWNER TO postgres;
REVOKE ALL ON FUNCTION cryptopilot_planning.plan_history(uuid,integer,bigint)
    FROM PUBLIC, cryptopilot;
GRANT EXECUTE ON FUNCTION cryptopilot_planning.plan_history(uuid,integer,bigint)
    TO cryptopilot;

COMMENT ON FUNCTION cryptopilot_planning.plan_history(uuid,integer,bigint)
    IS 'Bounded cursor-based read of stored lifecycle events; internal metadata is not exposed.';
