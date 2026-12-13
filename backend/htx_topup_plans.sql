-- Step 65.1. Independent, immutable HTX top-up planning snapshots.
-- Run as postgres with psql -X -v ON_ERROR_STOP=1 inside a transaction.
-- No owner_state, exchange, historical journal or service changes.
CREATE SCHEMA cryptopilot_planning AUTHORIZATION postgres;
REVOKE ALL ON SCHEMA cryptopilot_planning FROM PUBLIC;
CREATE TABLE cryptopilot_planning.topup_plans (
    plan_id uuid PRIMARY KEY,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    exchange text NOT NULL DEFAULT 'HTX' CHECK (exchange = 'HTX'),
    account_kind text NOT NULL DEFAULT 'spot' CHECK (account_kind = 'spot'),
    source_revision bigint NOT NULL CHECK (source_revision >= 0),
    balance_observed_at timestamptz NOT NULL,
    rules_observed_at timestamptz NOT NULL,
    funding_currency text NOT NULL CHECK (funding_currency IN ('RUB','USDT')),
    funding_amount numeric NOT NULL CHECK (funding_amount > 0 AND funding_amount <= 1000000000),
    funding_rate numeric,
    funding_rate_source text NOT NULL CHECK (funding_rate_source IN ('manual_p2p','cbr_reference','not_applicable')),
    fee_percent numeric NOT NULL CHECK (fee_percent >= 0 AND fee_percent < 100),
    additional_minimum_usdt numeric NOT NULL CHECK (additional_minimum_usdt >= 0 AND additional_minimum_usdt <= 1000000000),
    budget_usdt numeric NOT NULL CHECK (budget_usdt > 0 AND budget_usdt <= 1000000000),
    planned_spend_usdt numeric NOT NULL CHECK (planned_spend_usdt > 0 AND planned_spend_usdt <= budget_usdt),
    estimated_fee_usdt numeric NOT NULL CHECK (estimated_fee_usdt >= 0 AND estimated_fee_usdt < planned_spend_usdt),
    remaining_usdt numeric NOT NULL CHECK (remaining_usdt >= 0),
    snapshot jsonb NOT NULL,
    CHECK (planned_spend_usdt + remaining_usdt = budget_usdt),
    CHECK (
        (funding_currency = 'USDT' AND funding_rate IS NULL AND funding_rate_source = 'not_applicable'
         AND funding_amount = budget_usdt)
        OR
        (funding_currency = 'RUB' AND funding_rate IS NOT NULL AND funding_rate > 0 AND funding_rate < 1000000000
         AND funding_rate_source IN ('manual_p2p','cbr_reference'))
    ),
    CHECK (balance_observed_at <= created_at AND rules_observed_at <= created_at),
    CHECK (octet_length(snapshot::text) <= 262144),
    CHECK ((jsonb_typeof(snapshot) = 'object'
        AND snapshot->>'format' = 'cryptopilot.htx.topup-plan.v1'
        AND jsonb_typeof(snapshot->'targets') = 'object'
        AND jsonb_typeof(snapshot->'purchases') = 'array') IS TRUE),
    CHECK (CASE WHEN jsonb_typeof(snapshot->'purchases') = 'array'
           THEN jsonb_array_length(snapshot->'purchases') BETWEEN 1 AND 1000 ELSE false END)
);
CREATE INDEX topup_plans_created_idx ON cryptopilot_planning.topup_plans (created_at DESC, plan_id);
REVOKE ALL ON cryptopilot_planning.topup_plans FROM PUBLIC, cryptopilot;
GRANT USAGE ON SCHEMA cryptopilot_planning TO cryptopilot;
GRANT SELECT, INSERT ON cryptopilot_planning.topup_plans TO cryptopilot;
COMMENT ON TABLE cryptopilot_planning.topup_plans IS 'Calculated plans only, immutable; never actual trades, balances, P&L or order instructions. Future execution evidence is separate.';
COMMENT ON COLUMN cryptopilot_planning.topup_plans.snapshot IS 'Versioned calculation snapshot: targets, proposed purchases, prices, precision and expected quantities. API must validate details and reconcile totals before insert.';

-- Installation self-test; synthetic row is always rolled back.
SAVEPOINT planning_self_test;
SET LOCAL ROLE cryptopilot;
INSERT INTO cryptopilot_planning.topup_plans
(plan_id, source_revision, balance_observed_at, rules_observed_at, funding_currency,
 funding_amount, funding_rate_source, fee_percent, additional_minimum_usdt, budget_usdt,
 planned_spend_usdt, estimated_fee_usdt, remaining_usdt, snapshot)
VALUES ('00000000-0000-4000-8000-000000000001', 0, now(), now(), 'USDT',
 10, 'not_applicable', 0.2, 0, 10, 9.12345678, 0.01824691356, 0.87654322,
 '{"format":"cryptopilot.htx.topup-plan.v1","targets":{"BTC":"100"},"purchases":[{"asset":"BTC","amount_usdt":"9.12345678"}]}'::jsonb);
DO $test$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM cryptopilot_planning.topup_plans
        WHERE plan_id='00000000-0000-4000-8000-000000000001' AND planned_spend_usdt=9.12345678) THEN
        RAISE EXCEPTION 'Plan read or decimal precision test failed';
    END IF;
    BEGIN
        UPDATE cryptopilot_planning.topup_plans SET fee_percent=1 WHERE plan_id='00000000-0000-4000-8000-000000000001';
        RAISE EXCEPTION 'Unexpected update privilege';
    EXCEPTION WHEN insufficient_privilege THEN NULL;
    END;
    BEGIN
        DELETE FROM cryptopilot_planning.topup_plans WHERE plan_id='00000000-0000-4000-8000-000000000001';
        RAISE EXCEPTION 'Unexpected delete privilege';
    EXCEPTION WHEN insufficient_privilege THEN NULL;
    END;
    BEGIN
        INSERT INTO cryptopilot_planning.topup_plans SELECT * FROM cryptopilot_planning.topup_plans
            WHERE plan_id='00000000-0000-4000-8000-000000000001';
        RAISE EXCEPTION 'Duplicate plan was allowed';
    EXCEPTION WHEN unique_violation THEN NULL;
    END;
    IF has_table_privilege(current_user,'cryptopilot_planning.topup_plans','TRUNCATE')
        OR has_table_privilege(current_user,'cryptopilot_planning.topup_plans','TRIGGER')
        OR has_schema_privilege(current_user,'cryptopilot_planning','CREATE') THEN
        RAISE EXCEPTION 'Excess application privileges';
    END IF;
    RAISE NOTICE 'Planning schema: read, insert, precision, duplicate protection, immutability OK';
END
$test$;
RESET ROLE;
ROLLBACK TO SAVEPOINT planning_self_test;
RELEASE SAVEPOINT planning_self_test;
DO $test$
BEGIN
    IF EXISTS (SELECT 1 FROM cryptopilot_planning.topup_plans) THEN
        RAISE EXCEPTION 'Synthetic plan was not removed';
    END IF;
    RAISE NOTICE 'Planning schema: empty after self-test OK';
END
$test$;
