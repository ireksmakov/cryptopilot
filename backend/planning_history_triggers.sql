
SET LOCAL lock_timeout='5s';
SET LOCAL statement_timeout='30s';
SET LOCAL timezone='UTC';

CREATE FUNCTION
cryptopilot_execution.check_plan_history_before()
RETURNS trigger
LANGUAGE plpgsql
VOLATILE
SECURITY DEFINER
SET search_path=pg_catalog,pg_temp
AS $fn$
DECLARE

    v_previous text;
    v_actual text;

BEGIN

    IF TG_OP<>'INSERT'
       OR TG_WHEN<>'BEFORE'
       OR TG_TABLE_SCHEMA<>'cryptopilot_execution'
       OR TG_TABLE_NAME NOT IN (
           'plan_fill_links',
           'plan_cancellations',
           'plan_completions',
           'plan_archives'
       )
    THEN
        RAISE EXCEPTION
            'Invalid history trigger context'
            USING ERRCODE='23514';
    END IF;

    IF current_setting(
        'transaction_isolation'
    ) <> 'read committed'
    THEN
        RAISE EXCEPTION
            'Read committed required'
            USING ERRCODE='22023';
    END IF;

    PERFORM 1
    FROM cryptopilot_planning.topup_plans
    WHERE plan_id=NEW.plan_id
    FOR UPDATE;

    IF NOT FOUND THEN
        RAISE EXCEPTION
            'Plan not found'
            USING ERRCODE='P0002';
    END IF;

    SELECT new_status
    INTO v_previous
    FROM cryptopilot_execution.plan_status_events
    WHERE plan_id=NEW.plan_id
    ORDER BY event_id DESC
    LIMIT 1;

    IF v_previous IS NULL THEN
        RAISE EXCEPTION
            'History baseline required'
            USING ERRCODE='23514';
    END IF;

    v_actual :=
        cryptopilot_planning.lifecycle_status(
            NEW.plan_id
        )->>'status';

    IF v_previous IS DISTINCT FROM v_actual THEN
        RAISE EXCEPTION
            'History baseline status mismatch'
            USING ERRCODE='23514';
    END IF;

    RETURN NEW;

END;
$fn$;


CREATE FUNCTION
cryptopilot_execution.register_plan_history_after()
RETURNS trigger
LANGUAGE plpgsql
VOLATILE
SECURITY DEFINER
SET search_path=pg_catalog,pg_temp
AS $fn$
DECLARE

    v_type text;
    v_previous text;
    v_execution text;
    v_links bigint;
    v_events bigint;

BEGIN

    IF TG_OP<>'INSERT'
       OR TG_WHEN<>'AFTER'
    THEN
        RAISE EXCEPTION
            'Invalid history trigger operation'
            USING ERRCODE='23514';
    END IF;

    IF current_setting(
        'transaction_isolation'
    ) <> 'read committed'
    THEN
        RAISE EXCEPTION
            'Read committed required'
            USING ERRCODE='22023';
    END IF;

    IF TG_TABLE_SCHEMA='cryptopilot_planning'
       AND TG_TABLE_NAME='topup_plans'
    THEN

        v_type := 'PLAN_CREATED';

    ELSIF TG_TABLE_SCHEMA='cryptopilot_execution'
    THEN

        CASE TG_TABLE_NAME

            WHEN 'plan_fill_links' THEN

                v_type := 'EXECUTION_CONFIRMED';
                v_execution := NEW.execution_id;

            WHEN 'plan_cancellations' THEN

                v_type := 'PLAN_CANCELLED';

            WHEN 'plan_completions' THEN

                v_type := 'PLAN_COMPLETED';

            WHEN 'plan_archives' THEN

                v_type := 'PLAN_ARCHIVED';

            ELSE

                RAISE EXCEPTION
                    'Unknown history source'
                    USING ERRCODE='23514';

        END CASE;

    ELSE

        RAISE EXCEPTION
            'Invalid history source schema'
            USING ERRCODE='23514';

    END IF;

    PERFORM 1
    FROM cryptopilot_planning.topup_plans
    WHERE plan_id=NEW.plan_id
    FOR UPDATE;

    IF NOT FOUND THEN
        RAISE EXCEPTION
            'Plan not found'
            USING ERRCODE='P0002';
    END IF;

    IF v_type<>'PLAN_CREATED' THEN

        SELECT new_status
        INTO v_previous
        FROM cryptopilot_execution.plan_status_events
        WHERE plan_id=NEW.plan_id
        ORDER BY event_id DESC
        LIMIT 1;

        IF v_previous IS NULL THEN
            RAISE EXCEPTION
                'History baseline required'
                USING ERRCODE='23514';
        END IF;

    END IF;

    IF v_type='EXECUTION_CONFIRMED' THEN

        SELECT count(*)
        INTO v_links
        FROM cryptopilot_execution.plan_fill_links
        WHERE plan_id=NEW.plan_id
          AND confirmation='owner_confirmed';

        SELECT count(*)
        INTO v_events
        FROM cryptopilot_execution.plan_status_events
        WHERE plan_id=NEW.plan_id
          AND event_type='EXECUTION_CONFIRMED';

        IF v_links<>v_events+1 THEN
            RAISE EXCEPTION
                'Execution history sequence mismatch'
                USING ERRCODE='23514';
        END IF;

    END IF;

    PERFORM
        cryptopilot_execution.record_plan_history_event(
            NEW.plan_id,
            v_type,
            v_previous,
            v_execution
        );

    RETURN NEW;

END;
$fn$;


ALTER FUNCTION
cryptopilot_execution.check_plan_history_before()
OWNER TO postgres;

ALTER FUNCTION
cryptopilot_execution.register_plan_history_after()
OWNER TO postgres;

REVOKE ALL ON FUNCTION
cryptopilot_execution.check_plan_history_before()
FROM PUBLIC,cryptopilot;

REVOKE ALL ON FUNCTION
cryptopilot_execution.register_plan_history_after()
FROM PUBLIC,cryptopilot;


CREATE TRIGGER zz_history_before
BEFORE INSERT
ON cryptopilot_execution.plan_fill_links
FOR EACH ROW
EXECUTE FUNCTION
cryptopilot_execution.check_plan_history_before();

CREATE TRIGGER zz_history_before
BEFORE INSERT
ON cryptopilot_execution.plan_cancellations
FOR EACH ROW
EXECUTE FUNCTION
cryptopilot_execution.check_plan_history_before();

CREATE TRIGGER zz_history_before
BEFORE INSERT
ON cryptopilot_execution.plan_completions
FOR EACH ROW
EXECUTE FUNCTION
cryptopilot_execution.check_plan_history_before();

CREATE TRIGGER zz_history_before
BEFORE INSERT
ON cryptopilot_execution.plan_archives
FOR EACH ROW
EXECUTE FUNCTION
cryptopilot_execution.check_plan_history_before();


CREATE TRIGGER zz_history_after
AFTER INSERT
ON cryptopilot_planning.topup_plans
FOR EACH ROW
EXECUTE FUNCTION
cryptopilot_execution.register_plan_history_after();

CREATE TRIGGER zz_history_after
AFTER INSERT
ON cryptopilot_execution.plan_fill_links
FOR EACH ROW
EXECUTE FUNCTION
cryptopilot_execution.register_plan_history_after();

CREATE TRIGGER zz_history_after
AFTER INSERT
ON cryptopilot_execution.plan_cancellations
FOR EACH ROW
EXECUTE FUNCTION
cryptopilot_execution.register_plan_history_after();

CREATE TRIGGER zz_history_after
AFTER INSERT
ON cryptopilot_execution.plan_completions
FOR EACH ROW
EXECUTE FUNCTION
cryptopilot_execution.register_plan_history_after();

CREATE TRIGGER zz_history_after
AFTER INSERT
ON cryptopilot_execution.plan_archives
FOR EACH ROW
EXECUTE FUNCTION
cryptopilot_execution.register_plan_history_after();

