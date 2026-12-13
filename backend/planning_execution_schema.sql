-- CRYPTOPILOT step 66.1: isolated, private execution evidence storage.
-- Install as postgres with psql -X -1 -v ON_ERROR_STOP=1 -f this_file.
-- No API routes, exchange requests, portfolio postings or changes to saved plans.
-- Single owner HTX spot account only. Extend account identity before multi-account use.
SAVEPOINT execution_install_guard;
CREATE SCHEMA cryptopilot_execution AUTHORIZATION postgres;
REVOKE ALL ON SCHEMA cryptopilot_execution FROM PUBLIC, cryptopilot;

CREATE TABLE cryptopilot_execution.fills (
    execution_id text PRIMARY KEY CHECK (execution_id ~ '^[0-9]{1,40}$'),
    order_id text NOT NULL CHECK (order_id ~ '^[0-9]{1,40}$'),
    asset text NOT NULL CHECK (asset ~ '^[A-Z0-9]{1,32}$' AND asset NOT IN ('USDT','RUB')),
    exchange text NOT NULL DEFAULT 'HTX' CHECK (exchange = 'HTX'),
    account_kind text NOT NULL DEFAULT 'spot' CHECK (account_kind = 'spot'),
    side text NOT NULL DEFAULT 'buy' CHECK (side = 'buy'),
    quote_asset text NOT NULL DEFAULT 'USDT' CHECK (quote_asset = 'USDT'),
    executed_at timestamptz NOT NULL CHECK (isfinite(executed_at)),
    observed_at timestamptz NOT NULL DEFAULT clock_timestamp() CHECK (isfinite(observed_at)),
    gross_qty numeric NOT NULL CHECK (gross_qty > 0 AND gross_qty <= 1e30),
    price_usdt numeric NOT NULL CHECK (price_usdt > 0 AND price_usdt <= 1e30),
    quote_amount_usdt numeric NOT NULL CHECK (quote_amount_usdt > 0 AND quote_amount_usdt <= 1e30),
    fee_qty numeric NOT NULL CHECK (fee_qty >= 0 AND fee_qty <= 1e30),
    fee_asset text CHECK (fee_asset ~ '^[A-Z0-9]{1,32}$'),
    source text NOT NULL CHECK (source = 'authenticated_htx_api'),
    CHECK (executed_at <= observed_at),
    CHECK (fee_qty = 0 OR fee_asset IS NOT NULL),
    CHECK (fee_asset IS DISTINCT FROM asset OR fee_qty < gross_qty)
);
CREATE INDEX fills_order_idx ON cryptopilot_execution.fills(order_id);
CREATE INDEX fills_asset_time_idx ON cryptopilot_execution.fills(asset, executed_at);

-- A fill is attributed to at most one plan. Unassigned fills remain evidence only.
-- No heuristic or timestamp match alone is an approval. Future authenticated
-- service must explicitly confirm an association and supply the reason.
CREATE TABLE cryptopilot_execution.plan_fill_links (
    execution_id text PRIMARY KEY REFERENCES cryptopilot_execution.fills(execution_id),
    plan_id uuid NOT NULL REFERENCES cryptopilot_planning.topup_plans(plan_id),
    linked_at timestamptz NOT NULL DEFAULT clock_timestamp() CHECK (isfinite(linked_at)),
    confirmation text NOT NULL CHECK (confirmation = 'owner_confirmed'),
    reason text NOT NULL CHECK (length(btrim(reason)) BETWEEN 1 AND 1000)
);
CREATE INDEX plan_fill_links_plan_idx ON cryptopilot_execution.plan_fill_links(plan_id);

-- Cancellation is an independent owner decision; does not cancel exchange orders,
-- erase earlier fills or change the immutable calculation.
CREATE TABLE cryptopilot_execution.plan_cancellations (
    plan_id uuid PRIMARY KEY REFERENCES cryptopilot_planning.topup_plans(plan_id),
    cancelled_at timestamptz NOT NULL DEFAULT clock_timestamp() CHECK (isfinite(cancelled_at)),
    reason text NOT NULL CHECK (length(btrim(reason)) BETWEEN 1 AND 1000)
);

-- Serialize link/cancellation decisions for one plan, check asset membership and
-- chronology. No new links after cancellation (late evidence requires review).
CREATE FUNCTION cryptopilot_execution.validate_plan_decision() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog AS $fn$
DECLARE
    plan_time timestamptz;
    plan_snapshot jsonb;
    fill_row cryptopilot_execution.fills%ROWTYPE;
BEGIN
    SELECT created_at, snapshot INTO STRICT plan_time, plan_snapshot
      FROM cryptopilot_planning.topup_plans WHERE plan_id = NEW.plan_id FOR UPDATE;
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
CREATE TRIGGER validate_link BEFORE INSERT ON cryptopilot_execution.plan_fill_links
FOR EACH ROW EXECUTE FUNCTION cryptopilot_execution.validate_plan_decision();
CREATE TRIGGER validate_cancellation BEFORE INSERT ON cryptopilot_execution.plan_cancellations
FOR EACH ROW EXECUTE FUNCTION cryptopilot_execution.validate_plan_decision();

-- Explicitly private until the next reviewed API migration. No application role
-- privileges; postgres administrator remains able to perform maintenance.
REVOKE ALL ON ALL TABLES IN SCHEMA cryptopilot_execution FROM PUBLIC, cryptopilot;
REVOKE ALL ON FUNCTION cryptopilot_execution.validate_plan_decision() FROM PUBLIC, cryptopilot;
COMMENT ON TABLE cryptopilot_execution.fills IS 'Authenticated buy fills only; gross quantities and fees in original currency; no historical cost basis or trading writes.';
COMMENT ON TABLE cryptopilot_execution.plan_fill_links IS 'Explicit owner-confirmed whole-fill attribution; one execution cannot count for two plans. Corrections require a separately designed audited workflow.';
COMMENT ON TABLE cryptopilot_execution.plan_cancellations IS 'Planning cancellation only; does not send exchange requests. Existing attributions retained.';

-- Synthetic test fixture, rolled back before install can commit.
SAVEPOINT execution_self_test;
INSERT INTO cryptopilot_planning.topup_plans
(plan_id, created_at, source_revision, balance_observed_at, rules_observed_at, funding_currency,
 funding_amount, funding_rate_source, fee_percent, additional_minimum_usdt, budget_usdt,
 planned_spend_usdt, estimated_fee_usdt, remaining_usdt, snapshot)
VALUES ('00000000-0000-4000-8000-000000000066', clock_timestamp()-interval '2 minutes', 0,
 clock_timestamp()-interval '3 minutes', clock_timestamp()-interval '3 minutes', 'USDT',
 10, 'not_applicable', 0.2, 0, 10, 9, 0.018, 1,
 '{"format":"cryptopilot.htx.topup-plan.v1","targets":{"BTC":"100"},"purchases":[{"asset":"BTC","amount_usdt":"9"}]}'::jsonb);
INSERT INTO cryptopilot_execution.fills
(execution_id, order_id, asset, executed_at, gross_qty, price_usdt, quote_amount_usdt, fee_qty, fee_asset, source)
VALUES
('1','10','BTC',clock_timestamp()-interval '1 minute',0.000123456789123456,50000,6.1728394561728,0.000000123456789123,'BTC','authenticated_htx_api'),
('2','10','BTC',clock_timestamp()-interval '1 minute',0.00001,50000,0.5,0.001,'USDT','authenticated_htx_api'),
('3','11','ETH',clock_timestamp()-interval '1 minute',0.001,2000,2,0.001,'USDT','authenticated_htx_api'),
('4','12','BTC',clock_timestamp()-interval '4 minutes',0.00001,50000,0.5,0,NULL,'authenticated_htx_api');
INSERT INTO cryptopilot_execution.plan_fill_links(execution_id,plan_id,confirmation,reason)
VALUES ('1','00000000-0000-4000-8000-000000000066','owner_confirmed','synthetic');
DO $test$
BEGIN
    IF (SELECT gross_qty FROM cryptopilot_execution.fills WHERE execution_id='1') <> 0.000123456789123456
       OR (SELECT fee_qty FROM cryptopilot_execution.fills WHERE execution_id='1') <> 0.000000123456789123 THEN
        RAISE EXCEPTION 'Decimal precision lost';
    END IF;
    BEGIN
        INSERT INTO cryptopilot_execution.fills SELECT * FROM cryptopilot_execution.fills WHERE execution_id='1';
        RAISE EXCEPTION 'Duplicate fill allowed';
    EXCEPTION WHEN unique_violation THEN NULL; END;
    BEGIN
        INSERT INTO cryptopilot_execution.plan_fill_links SELECT * FROM cryptopilot_execution.plan_fill_links WHERE execution_id='1';
        RAISE EXCEPTION 'Duplicate attribution allowed';
    EXCEPTION WHEN unique_violation THEN NULL; END;
    BEGIN
        INSERT INTO cryptopilot_execution.plan_fill_links(execution_id,plan_id,confirmation,reason)
        VALUES ('3','00000000-0000-4000-8000-000000000066','owner_confirmed','synthetic');
        RAISE EXCEPTION 'Unplanned asset allowed';
    EXCEPTION WHEN check_violation THEN NULL; END;
    BEGIN
        INSERT INTO cryptopilot_execution.plan_fill_links(execution_id,plan_id,confirmation,reason)
        VALUES ('4','00000000-0000-4000-8000-000000000066','owner_confirmed','synthetic');
        RAISE EXCEPTION 'Pre-plan fill allowed';
    EXCEPTION WHEN check_violation THEN NULL; END;
    INSERT INTO cryptopilot_execution.plan_cancellations(plan_id,reason)
    VALUES ('00000000-0000-4000-8000-000000000066','synthetic');
    BEGIN
        INSERT INTO cryptopilot_execution.plan_fill_links(execution_id,plan_id,confirmation,reason)
        VALUES ('2','00000000-0000-4000-8000-000000000066','owner_confirmed','synthetic');
        RAISE EXCEPTION 'Post-cancellation link allowed';
    EXCEPTION WHEN check_violation THEN NULL; END;
    IF (SELECT count(*) FROM cryptopilot_execution.plan_fill_links) <> 1 THEN
        RAISE EXCEPTION 'Cancellation changed prior attribution';
    END IF;
    IF has_schema_privilege('cryptopilot','cryptopilot_execution','USAGE,CREATE') OR EXISTS (
        SELECT 1 FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
        WHERE n.nspname='cryptopilot_execution' AND c.relkind='r'
          AND has_table_privilege('cryptopilot',c.oid,'SELECT,INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER')
    ) OR has_function_privilege('cryptopilot','cryptopilot_execution.validate_plan_decision()','EXECUTE') THEN
        RAISE EXCEPTION 'Unexpected application privileges';
    END IF;
    RAISE NOTICE 'Execution schema: precision, duplicate protection, asset, chronology, cancellation, isolation OK';
END
$test$;
ROLLBACK TO SAVEPOINT execution_self_test;
RELEASE SAVEPOINT execution_self_test;
DO $test$
BEGIN
    IF EXISTS (SELECT 1 FROM cryptopilot_execution.fills)
       OR EXISTS (SELECT 1 FROM cryptopilot_execution.plan_fill_links)
       OR EXISTS (SELECT 1 FROM cryptopilot_execution.plan_cancellations)
       OR EXISTS (SELECT 1 FROM cryptopilot_planning.topup_plans WHERE plan_id='00000000-0000-4000-8000-000000000066')
    THEN RAISE EXCEPTION 'Synthetic test data was not removed'; END IF;
    RAISE NOTICE 'Execution schema: empty after self-test OK';
END
$test$;
RELEASE SAVEPOINT execution_install_guard;
