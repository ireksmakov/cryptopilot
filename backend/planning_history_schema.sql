
SET LOCAL lock_timeout = '5s';
SET LOCAL statement_timeout = '30s';
SET LOCAL timezone = 'UTC';

CREATE TABLE cryptopilot_execution.plan_status_events (

    event_id bigint
        GENERATED ALWAYS AS IDENTITY
        PRIMARY KEY,

    plan_id uuid NOT NULL
        REFERENCES cryptopilot_planning.topup_plans(plan_id),

    event_type text NOT NULL
        CHECK (event_type IN (
            'PLAN_CREATED',
            'EXECUTION_CONFIRMED',
            'PLAN_CANCELLED',
            'PLAN_COMPLETED',
            'PLAN_ARCHIVED'
        )),

    previous_status text
        CHECK (
            previous_status IS NULL
            OR previous_status ~ '^[A-Z_]{1,64}$'
        ),

    new_status text
        CHECK (
            new_status IS NULL
            OR new_status ~ '^[A-Z_]{1,64}$'
        ),

    occurred_at timestamptz NOT NULL
        CHECK (isfinite(occurred_at)),

    recorded_at timestamptz NOT NULL
        DEFAULT clock_timestamp()
        CHECK (isfinite(recorded_at)),

    reason text
        CHECK (
            reason IS NULL
            OR length(btrim(reason)) BETWEEN 1 AND 1000
        ),

    execution_id text
        REFERENCES cryptopilot_execution.plan_fill_links(
            execution_id
        ),

    source text NOT NULL
        CHECK (
            source IN ('LIVE','RECONSTRUCTED')
        ),

    metadata jsonb NOT NULL
        DEFAULT '{}'::jsonb
        CHECK (jsonb_typeof(metadata) = 'object'),

    CHECK (occurred_at <= recorded_at),

    CHECK (
        (event_type = 'EXECUTION_CONFIRMED')
        = (execution_id IS NOT NULL)
    ),

    CHECK (
        event_type <> 'PLAN_CREATED'
        OR previous_status IS NULL
    ),

    CHECK (
        source <> 'LIVE'
        OR (
            new_status IS NOT NULL
            AND (
                event_type = 'PLAN_CREATED'
                OR previous_status IS NOT NULL
            )
        )
    )
);

ALTER TABLE
    cryptopilot_execution.plan_status_events
OWNER TO postgres;

CREATE INDEX plan_status_events_history_idx
ON cryptopilot_execution.plan_status_events
    (plan_id, occurred_at, event_id);

CREATE UNIQUE INDEX plan_status_events_single_idx
ON cryptopilot_execution.plan_status_events
    (plan_id, event_type)
WHERE execution_id IS NULL;

CREATE UNIQUE INDEX plan_status_events_execution_idx
ON cryptopilot_execution.plan_status_events
    (execution_id)
WHERE execution_id IS NOT NULL;

CREATE FUNCTION
cryptopilot_execution.validate_history_event()
RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog
AS $fn$
BEGIN

    IF NEW.execution_id IS NOT NULL
       AND NOT EXISTS (
           SELECT 1
           FROM cryptopilot_execution.plan_fill_links l
           WHERE l.execution_id = NEW.execution_id
             AND l.plan_id = NEW.plan_id
       )
    THEN
        RAISE EXCEPTION
            'Execution does not belong to plan'
            USING ERRCODE = '23514';
    END IF;

    RETURN NEW;

END;
$fn$;

CREATE FUNCTION
cryptopilot_execution.protect_history_event()
RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog
AS $fn$
BEGIN

    RAISE EXCEPTION
        'Investment plan history is append-only'
        USING ERRCODE = '55000';

END;
$fn$;

CREATE TRIGGER validate_history_insert
BEFORE INSERT
ON cryptopilot_execution.plan_status_events
FOR EACH ROW
EXECUTE FUNCTION
    cryptopilot_execution.validate_history_event();

CREATE TRIGGER protect_history_row
BEFORE UPDATE OR DELETE
ON cryptopilot_execution.plan_status_events
FOR EACH ROW
EXECUTE FUNCTION
    cryptopilot_execution.protect_history_event();

CREATE TRIGGER protect_history_truncate
BEFORE TRUNCATE
ON cryptopilot_execution.plan_status_events
FOR EACH STATEMENT
EXECUTE FUNCTION
    cryptopilot_execution.protect_history_event();

REVOKE ALL ON TABLE
    cryptopilot_execution.plan_status_events
FROM PUBLIC, cryptopilot;

REVOKE ALL ON SEQUENCE
    cryptopilot_execution.plan_status_events_event_id_seq
FROM PUBLIC, cryptopilot;

REVOKE ALL ON FUNCTION
    cryptopilot_execution.validate_history_event()
FROM PUBLIC, cryptopilot;

REVOKE ALL ON FUNCTION
    cryptopilot_execution.protect_history_event()
FROM PUBLIC, cryptopilot;

COMMENT ON TABLE
    cryptopilot_execution.plan_status_events
IS 'CRYPTOPILOT 67.4 append-only investment plan history';

