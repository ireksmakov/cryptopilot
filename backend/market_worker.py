"""Central HTX spot quote collector. No exchange credentials or trading calls."""
import argparse
import json
import logging
import re
import time
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, localcontext
from urllib.request import Request, urlopen

import psycopg

URL = "https://api.huobi.pro/market/tickers"
DSN = "dbname=cryptopilot_db user=cryptopilot host=/var/run/postgresql connect_timeout=3"
INTERVAL = 10
SYMBOL = re.compile(r"[a-z0-9]{1,40}usdt")
SQL = """
INSERT INTO market_prices(exchange, symbol, price, observed_at)
VALUES ('HTX', %s, %s, %s)
ON CONFLICT (exchange, symbol) DO UPDATE
SET price=EXCLUDED.price, observed_at=EXCLUDED.observed_at
WHERE market_prices.observed_at <= EXCLUDED.observed_at
"""

def parse_tickers(data):
    if data.get("status") != "ok" or not isinstance(data.get("data"), list):
        raise ValueError("HTX ticker response invalid")
    observed = datetime.now(timezone.utc)
    rows = {}
    for tick in data["data"]:
        if not isinstance(tick, dict):
            continue
        symbol = tick.get("symbol")
        if not isinstance(symbol, str) or not SYMBOL.fullmatch(symbol):
            continue
        try:
            price = Decimal(str(tick["close"]))
            if not price.is_finite() or not (0 < price < Decimal("1e20")):
                continue
            with localcontext() as ctx:
                ctx.prec = 50
                price = price.quantize(Decimal("1e-18"))
            if price <= 0 or price >= Decimal("1e20"):
                continue
        except (KeyError, InvalidOperation, ValueError):
            continue
        rows[symbol] = (symbol, price, observed)
    if "btcusdt" not in rows:
        raise ValueError("BTC ticker missing; snapshot rejected")
    return list(rows.values())

def collect():
    req = Request(URL, headers={"Accept": "application/json", "User-Agent": "CRYPTOPILOT/2.0"})
    with urlopen(req, timeout=15) as response:
        raw = response.read(8 * 1024 * 1024 + 1)
    if len(raw) > 8 * 1024 * 1024:
        raise ValueError("Ticker response too large")
    rows = parse_tickers(json.loads(raw, parse_float=Decimal))
    with psycopg.connect(DSN) as conn:
        with conn.cursor() as cur:
            cur.execute("SET LOCAL statement_timeout = '10s'")
            cur.executemany(SQL, rows)
    return len(rows)

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--once", action="store_true")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    failures = 0
    last_log = None
    while True:
        started = time.monotonic()
        try:
            count = collect()
            if args.once or last_log is None or failures or started - last_log >= 300:
                logging.info("HTX: saved %s USDT pairs", count)
                last_log = started
            failures = 0
            if args.once:
                return
            delay = max(0, INTERVAL - (time.monotonic() - started))
        except Exception as exc:
            failures += 1
            logging.warning("HTX collection failed (%s): %s", failures, type(exc).__name__)
            if args.once:
                raise
            delay = min(120, INTERVAL * 2 ** min(failures - 1, 4))
        time.sleep(delay)

if __name__ == "__main__":
    main()
