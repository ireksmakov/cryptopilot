from fastapi import FastAPI, HTTPException, Request, Response
import psycopg
import json
from pathlib import Path
import re
import time
from threading import Lock
from datetime import datetime, timezone
from decimal import Decimal, localcontext
from htx_private import spot_balances
from htx_valuation import snapshot as official_htx_valuation, ValuationError
from htx_candles import snapshot as htx_candle_snapshot, PERIODS
from state_api import router as state_router, authorize, DSN
from p2p_api import read_snapshot as p2p_purchase_snapshot

app = FastAPI(title="CRYPTOPILOT", docs_url=None, redoc_url=None, openapi_url=None)
app.include_router(state_router)
from planning_api import router as planning_router
app.include_router(planning_router)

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


# Private balance snapshots are cached per API process, not in portfolio state.
_balance_lock = Lock()
_balance_cache = None
_balance_retry_at = 0.0
_BALANCE_TTL = 60


def htx_balance_snapshot():
    global _balance_cache, _balance_retry_at
    if not _balance_lock.acquire(blocking=False):
        raise HTTPException(503, "Balance refresh in progress")
    try:
        now = time.monotonic()
        if _balance_cache is not None:
            checked, snapshot = _balance_cache
            if now - checked < _BALANCE_TTL:
                return {**snapshot, "age_seconds": now - checked}
        if now < _balance_retry_at:
            raise HTTPException(503, "HTX balance temporarily unavailable")
        try:
            balances = spot_balances()
            rows = {}
            with localcontext() as ctx:
                ctx.prec = 70
                for asset, parts in sorted(balances.items()):
                    available = parts.get("trade", Decimal(0))
                    frozen = parts.get("frozen", Decimal(0))
                    rows[asset] = {"available": format(available, "f"),
                                   "frozen": format(frozen, "f"),
                                   "total": format(available + frozen, "f")}
            snapshot = {"exchange": "HTX", "account": "spot",
                        "observed_at": datetime.now(timezone.utc).isoformat(),
                        "max_age_seconds": _BALANCE_TTL, "balances": rows}
            _balance_cache = (time.monotonic(), snapshot)
            return {**snapshot, "age_seconds": 0}
        except Exception:
            _balance_cache = None
            _balance_retry_at = time.monotonic() + 30
            raise HTTPException(503, "HTX balance temporarily unavailable") from None
    finally:
        _balance_lock.release()


# A private, dated review snapshot, generated separately from the API.
# Never expose archive rows or read the postgres-only archive schema here.
_REVIEW_PATH = Path("/var/lib/cryptopilot-review/htx-portfolio.json")

def historical_review_snapshot():
    try:
        with _REVIEW_PATH.open("rb") as stream:
            raw = stream.read(1024 * 1024 + 1)
        if len(raw) > 1024 * 1024:
            raise ValueError("Snapshot too large")
        data = json.loads(raw)
        if (not isinstance(data, dict)
                or data.get("format") != "cryptopilot.htx.portfolio-review.v1"
                or data.get("status") != "review_required"
                or not isinstance(data.get("assets"), list)
                or not isinstance(data.get("funding_totals"), dict)
                or data.get("quantity_mismatches") != 0):
            raise ValueError("Invalid snapshot")
        return data
    except (OSError, ValueError, UnicodeError):
        raise HTTPException(503, "Historical review snapshot unavailable") from None


@app.get("/market")
def market_quotes(request: Request, response: Response,
                  history_asset: str | None = None, days: int = 30, balances: bool = False,
                  openings: bool = False, review: bool = False, valuation: bool = False,
                  candle_asset: str | None = None, p2p: bool = False):
    authorize(request)
    response.headers["Cache-Control"] = "no-store"
    if p2p:
        if valuation or review or openings or balances or history_asset is not None or candle_asset is not None:
            raise HTTPException(422, "Choose one market operation", headers={"Cache-Control":"no-store"})
        try:
            return p2p_purchase_snapshot(expected_sha="e23bd3df19a44906824ebc069dabeda705fa69e2806685d445cf309bd0907a79")
        except (OSError, ValueError, TypeError, KeyError, ArithmeticError):
            raise HTTPException(503, "P2P purchase journal unavailable", headers={"Cache-Control":"no-store"}) from None
    if candle_asset is not None:
        if valuation or review or openings or balances or history_asset is not None:
            raise HTTPException(422, "Choose one market operation")
        if not re.fullmatch(r"[A-Z0-9]{1,40}", candle_asset) or candle_asset == "USDT" or days not in PERIODS:
            raise HTTPException(422, "Invalid candle request")
        try:
            data = htx_candle_snapshot(candle_asset, days)
            # Convert each complete OHLC bar at the CBR rate for its opening date.
            # Missing FX leaves USDT candles available; no interpolated values.
            with psycopg.connect(DSN) as conn:
                with conn.cursor() as cur:
                    cur.execute("SET TRANSACTION READ ONLY")
                    cur.execute("SET LOCAL statement_timeout = '5s'")
                    cur.execute("""
                        SELECT t, f.rate
                        FROM unnest(%s::bigint[]) AS times(t)
                        LEFT JOIN fx_rates f
                          ON f.source='CBR' AND f.pair='USD/RUB'
                         AND f.rate_date=(to_timestamp(t) AT TIME ZONE 'Europe/Moscow')::date
                    """, ([c["time"] for c in data["candles"]],))
                    rates = dict(cur.fetchall())
            return {**data, "candles":[{**c, "fx": None if rates.get(c["time"]) is None
                                       else str(rates[c["time"]])} for c in data["candles"]]}
        except (ValueError, psycopg.Error):
            raise HTTPException(503, "HTX candles temporarily unavailable") from None
    if valuation:
        if review or openings or balances or history_asset is not None:
            raise HTTPException(422, "Choose one market operation")
        try:
            return official_htx_valuation()
        except ValuationError:
            raise HTTPException(503, "HTX valuation temporarily unavailable") from None
    if review:
        if openings or balances or history_asset is not None:
            raise HTTPException(422, "Choose one market operation")
        return historical_review_snapshot()
    if openings:
        if balances or history_asset is not None:
            raise HTTPException(422, "Choose one market operation")
        try:
            with psycopg.connect(DSN) as conn:
                with conn.cursor() as cur:
                    cur.execute("SET TRANSACTION READ ONLY")
                    cur.execute("SET LOCAL statement_timeout = '5s'")
                    cur.execute("""
                        SELECT exchange, asset, before_trade_at, quantity,
                               cost_usdt, cost_rub, status, source_revision
                        FROM opening_balances ORDER BY exchange, asset
                    """)
                    rows = cur.fetchall()
            return {"opening_balances": [
                {"exchange": e, "asset": a, "before": dt.isoformat(),
                 "quantity": format(q, "f"),
                 "cost_usdt": None if u is None else format(u, "f"),
                 "cost_rub": None if r is None else format(r, "f"),
                 "status": status, "source_revision": revision}
                for e, a, dt, q, u, r, status, revision in rows
            ]}
        except psycopg.Error:
            raise HTTPException(503, "Opening balances unavailable") from None
    if balances:
        if history_asset is not None:
            raise HTTPException(422, "Choose one market operation")
        return htx_balance_snapshot()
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
                cur.execute("SET LOCAL statement_timeout = '5s'")
                cur.execute("""
                    SELECT m.symbol, m.price, m.observed_at,
                           EXTRACT(EPOCH FROM (now() - m.observed_at)),
                           previous.price, previous.at, pf.rate
                    FROM market_prices m
                    LEFT JOIN LATERAL (
                        SELECT candidates.price, candidates.at
                        FROM (
                            (SELECT h.price, h.observed_at AS at
                             FROM market_history h
                             WHERE h.exchange=m.exchange AND h.symbol=m.symbol
                               AND h.bucket_at >= m.observed_at - interval '24 hours 50 minutes'
                               AND h.bucket_at <= m.observed_at - interval '24 hours'
                               AND h.observed_at BETWEEN m.observed_at - interval '24 hours 35 minutes'
                                                     AND m.observed_at - interval '24 hours'
                             ORDER BY h.bucket_at DESC LIMIT 1)
                            UNION ALL
                            (SELECT c.close_price, c.closed_at
                             FROM market_candles c
                             WHERE c.exchange=m.exchange AND c.symbol=m.symbol
                               AND c.interval_minutes=15
                               AND c.opened_at BETWEEN m.observed_at - interval '24 hours 50 minutes'
                                                   AND m.observed_at - interval '24 hours 15 minutes'
                             ORDER BY c.opened_at DESC LIMIT 1)
                            UNION ALL
                            (SELECT c.close_price, c.closed_at
                             FROM market_candles c
                             WHERE c.exchange=m.exchange AND c.symbol=m.symbol
                               AND c.interval_minutes=30
                               AND c.opened_at BETWEEN m.observed_at - interval '25 hours 5 minutes'
                                                   AND m.observed_at - interval '24 hours 30 minutes'
                             ORDER BY c.opened_at DESC LIMIT 1)
                        ) candidates
                        ORDER BY candidates.at DESC
                        LIMIT 1
                    ) previous ON true
                    LEFT JOIN fx_rates pf
                      ON pf.source='CBR' AND pf.pair='USD/RUB'
                     AND pf.rate_date=(previous.at AT TIME ZONE 'Europe/Moscow')::date
                    WHERE m.exchange = 'HTX'
                      AND m.observed_at >= now() - interval '60 seconds'
                      AND m.observed_at <= now() + interval '5 seconds'
                    ORDER BY m.symbol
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
                cur.execute("""
                    SELECT rate FROM fx_rates
                    WHERE source='CBR' AND pair='USD/RUB'
                      AND rate_date=((now() - interval '24 hours') AT TIME ZONE 'Europe/Moscow')::date
                """)
                fx24 = cur.fetchone()
        return {
            "fx24": None if fx24 is None else str(fx24[0]),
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
                    "price24": None if prev is None else str(prev),
                    "observed24_at": None if prev_at is None else prev_at.isoformat(),
                    "fx24": None if prev_fx is None else str(prev_fx),
                }
                for symbol, price, observed, age, prev, prev_at, prev_fx in rows
            },
        }
    except psycopg.Error:
        raise HTTPException(503, "Market data unavailable")
