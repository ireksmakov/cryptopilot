BEGIN;
SET LOCAL statement_timeout = '30s';

WITH inserted AS (
    INSERT INTO market_history(exchange,symbol,bucket_at,observed_at,price)
    SELECT exchange,symbol,
           date_bin(interval '15 minutes',observed_at,timestamptz '2000-01-01 00:00:00+00'),
           observed_at,price
    FROM market_prices
    WHERE exchange='HTX'
      AND symbol ~ '^[a-z0-9]{1,40}usdt$'
      AND price > 0
      AND observed_at >= now() - interval '60 seconds'
      AND observed_at <= now() + interval '5 seconds'
    ON CONFLICT (exchange,symbol,bucket_at) DO NOTHING
    RETURNING 1
)
SELECT count(*) AS inserted_points FROM inserted;

DELETE FROM market_history WHERE bucket_at < now() - interval '30 days';
COMMIT;
