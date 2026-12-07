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
                        SELECT h.observed_at, h.price, f.rate
                        FROM market_history h
                        LEFT JOIN fx_rates f
                          ON f.source='CBR' AND f.pair='USD/RUB'
                         AND f.rate_date=(h.observed_at AT TIME ZONE 'Europe/Moscow')::date
                        WHERE h.exchange='HTX' AND h.symbol=%s
                          AND h.bucket_at >= now() - (%s * interval '1 day') - interval '15 minutes'
                          AND h.observed_at >= now() - (%s * interval '1 day')
                          AND h.observed_at <= now()
                        ORDER BY h.bucket_at
                        LIMIT 3000
                    """, (history_asset.lower() + "usdt", days, days))
                    history = cur.fetchall()
            return {"exchange": "HTX", "asset": history_asset, "days": days,
                    "interval_minutes": 15, "points": [
                        {"date": dt.isoformat(), "price": str(price),
                         "fx": None if rate is None else str(rate)}
                        for dt, price, rate in history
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
