-- Staged opening inventory: not a trade and not used by P&L or synchronization.
BEGIN;
CREATE TABLE IF NOT EXISTS opening_balances (
    exchange text NOT NULL CHECK (exchange IN ('HTX','Bybit','Другая')),
    asset text NOT NULL CHECK (asset ~ '^[A-Z0-9]{1,40}$' AND asset NOT IN ('RUB','USDT')),
    before_trade_at timestamptz NOT NULL,
    quantity numeric(38,18) NOT NULL CHECK (quantity > 0),
    historical_estimate numeric(38,18) NOT NULL CHECK (historical_estimate > 0),
    cost_usdt numeric(38,18) CHECK (cost_usdt >= 0),
    cost_rub numeric(38,18) CHECK (cost_rub >= 0),
    source_revision bigint NOT NULL CHECK (source_revision >= 0),
    status text NOT NULL DEFAULT 'review_required' CHECK (status = 'review_required'),
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (exchange, asset),
    CHECK (abs(quantity - historical_estimate) <= 0.000000000000001),
    CHECK (cost_usdt IS NULL AND cost_rub IS NULL)
);
REVOKE ALL ON opening_balances FROM PUBLIC;
COMMIT;
