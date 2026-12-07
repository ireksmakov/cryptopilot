BEGIN;
CREATE TABLE IF NOT EXISTS market_candles (
    exchange text NOT NULL CHECK (exchange='HTX'),
    symbol text NOT NULL CHECK (symbol ~ '^[a-z0-9]{1,40}usdt$'),
    interval_minutes integer NOT NULL CHECK (interval_minutes IN (15,30)),
    opened_at timestamptz NOT NULL,
    closed_at timestamptz NOT NULL,
    close_price numeric(38,18) NOT NULL CHECK (close_price > 0),
    PRIMARY KEY (exchange,symbol,interval_minutes,opened_at),
    CHECK (closed_at = opened_at + interval_minutes * interval '1 minute')
);
CREATE INDEX IF NOT EXISTS market_candles_closed_idx ON market_candles(closed_at);
REVOKE ALL ON market_candles FROM PUBLIC;
COMMIT;
