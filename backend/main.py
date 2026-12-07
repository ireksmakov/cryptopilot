from fastapi import FastAPI, HTTPException, Request, Response
import psycopg
import re
from state_api import router as state_router, authorize, DSN

app = FastAPI(title="CRYPTOPILOT", docs_url=None, redoc_url=None, openapi_url=None)
app.include_router(state_router)

@app.get("/health")
def health():
    try:
        with psycopg.connect("dbname=cryptopilot_db user=cryptopilot host=/var/run/postgresql connect_timeout=3") as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT current_database(), current_user")
                database, user = cur.fetchone()
        return {"status": "ok", "database": database, "user": user}
    except psycopg.Error:
        raise HTTPException(status_code=503, detail="Database unavailable")


@app.get("/market")
def market_quotes(request: Request, response: Response,
                  history_asset: str | None = None, days: int = 30):
    authorize(request)
    response.headers["Cache-Control"] = "no-store"
    if history_asset is not None:
        if not re.fullmatch(r"[A-Z0-9]{1,40}", history_asset) or days not in (1, 7, 30):
            raise HTTPException(422, "Invalid history request")
        try:
            with psycopg.connect(DSN) as conn:
                with conn.cursor() as cur:
                    cur.execute("SET LOCAL statement_timeout = '5s'")
                    cur.execute("""
                        WITH candles AS (
                            SELECT closed_at AS observed_at, close_price AS price,
                                   interval_minutes
                            FROM market_candles
                            WHERE exchange='HTX' AND symbol=%s
                              AND closed_at >= now() - (%s * interval '1 day')
                              AND closed_at <= now()
                        ), preferred AS (
                            SELECT observed_at, price, interval_minutes
                            FROM candles
                            WHERE interval_minutes=15 OR (
                                interval_minutes=30 AND observed_at <
                                    COALESCE((SELECT min(observed_at) FROM candles
                                              WHERE interval_minutes=15), 'infinity'::timestamptz)
                            )
                        ), points AS (
                            SELECT observed_at, price, 'candle' AS kind FROM preferred
                            UNION ALL
                            SELECT h.observed_at, h.price, 'snapshot' AS kind
                            FROM market_history h
                            WHERE h.exchange='HTX' AND h.symbol=%s
                              AND h.bucket_at >= now() - (%s * interval '1 day') - interval '15 minutes'
                              AND h.observed_at >= now() - (%s * interval '1 day')
                              AND h.observed_at <= now()
                              AND h.observed_at > COALESCE(
                                  (SELECT max(observed_at) FROM preferred), '-infinity'::timestamptz)
                        )
                        SELECT p.observed_at, p.price, f.rate, p.kind
                        FROM points p
                        LEFT JOIN fx_rates f
                          ON f.source='CBR' AND f.pair='USD/RUB'
                         AND f.rate_date=(p.observed_at AT TIME ZONE 'Europe/Moscow')::date
                        ORDER BY p.observed_at
                        LIMIT 3000
                    """, (history_asset.lower() + "usdt", days,
                          history_asset.lower() + "usdt", days, days))
                    history = cur.fetchall()
            return {"exchange": "HTX", "asset": history_asset, "days": days,
                    "interval_minutes": 15, "candle_intervals": [15, 30], "points": [
                        {"date": dt.isoformat(), "price": str(price),
                         "fx": None if rate is None else str(rate), "kind": kind}
                        for dt, price, rate, kind in history
                    ]}
        except psycopg.Error:
            raise HTTPException(503, "Market history unavailable")
    try:
        with psycopg.connect(DSN) as conn:
            with conn.cursor() as cur:
                cur.execute("""
                    SELECT symbol, price, observed_at,
                           EXTRACT(EPOCH FROM (now() - observed_at))
                    FROM market_prices
                    WHERE exchange = 'HTX'
                      AND observed_at >= now() - interval '60 seconds'
                      AND observed_at <= now() + interval '5 seconds'
                    ORDER BY symbol
                """)
                rows = cur.fetchall()
                cur.execute("""
                    SELECT rate, rate_date, effective_date
                    FROM fx_rates
                    WHERE source='CBR' AND pair='USD/RUB'
                      AND rate_date=(now() AT TIME ZONE 'Europe/Moscow')::date
                      AND checked_at >= now() - interval '3 hours'
                    LIMIT 1
                """)
                fx = cur.fetchone()
        return {
            "fx": None if fx is None else {
                "source": "CBR",
                "pair": "USD/RUB",
                "rate": str(fx[0]),
                "rate_date": fx[1].isoformat(),
                "effective_date": fx[2].isoformat(),
            },
            "exchange": "HTX",
            "max_age_seconds": 60,
            "quotes": {
                symbol[:-4].upper(): {
                    "price": str(price),
                    "observed_at": observed.isoformat(),
                    "age_seconds": max(0, float(age)),
                }
                for symbol, price, observed, age in rows
            },
        }
    except psycopg.Error:
        raise HTTPException(503, "Market data unavailable")
