BEGIN;
CREATE TABLE IF NOT EXISTS fx_rates (
    source text NOT NULL CHECK (source = 'CBR'),
    pair text NOT NULL CHECK (pair = 'USD/RUB'),
    rate_date date NOT NULL,
    effective_date date NOT NULL CHECK (effective_date <= rate_date),
    rate numeric(24,8) NOT NULL CHECK (rate > 0),
    checked_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (source, pair, rate_date)
);
REVOKE ALL ON fx_rates FROM PUBLIC;
COMMIT;
