from fastapi import FastAPI, HTTPException, Request, Response
import psycopg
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
def market_quotes(request: Request, response: Response):
    authorize(request)
    response.headers["Cache-Control"] = "no-store"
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
        return {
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
