BEGIN;
CREATE TABLE IF NOT EXISTS market_history (
    exchange text NOT NULL CHECK (exchange = 'HTX'),
    symbol text NOT NULL CHECK (symbol ~ '^[a-z0-9]{1,40}usdt$'),
    bucket_at timestamptz NOT NULL,
    observed_at timestamptz NOT NULL,
    price numeric(38,18) NOT NULL CHECK (price > 0),
    PRIMARY KEY (exchange, symbol, bucket_at),
    CHECK (observed_at >= bucket_at AND observed_at < bucket_at + interval '15 minutes')
);
CREATE INDEX IF NOT EXISTS market_history_bucket_idx ON market_history (bucket_at);
REVOKE ALL ON market_history FROM PUBLIC;
COMMIT;
