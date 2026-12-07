"""Bounded HTX history refresh for assets in the owner portfolio or target plan."""
import argparse
import hashlib
import logging
import re
import time
from datetime import datetime, timezone, timedelta
from decimal import Decimal, InvalidOperation

import psycopg
from history_backfill import DSN, SQL, candles

MAX_ASSETS = 4
REFRESH_AFTER = timedelta(hours=12)
TICKER = re.compile(r"[A-Z0-9]{1,40}")

def valid_asset(asset):
    return isinstance(asset, str) and bool(TICKER.fullmatch(asset)) and asset not in ("USDT", "RUB")

def tracked_assets(payload):
    payload = payload or {}
    assets = {t["asset"] for t in payload.get("tx", [])
              if isinstance(t, dict) and valid_asset(t.get("asset"))}
    for asset, weight in payload.get("targets", {}).items():
        if not valid_asset(asset):
            continue
        try:
            if Decimal(str(weight)) > 0:
                assets.add(asset)
        except (InvalidOperation, ValueError):
            continue
    return assets

def planned_assets(now, explicit=None):
    with psycopg.connect(DSN) as conn:
        with conn.cursor() as cur:
            cur.execute("SET LOCAL statement_timeout = '10s'")
            cur.execute("SELECT payload FROM owner_state WHERE id=1")
            row = cur.fetchone()
            tracked = {explicit} if explicit else tracked_assets(row[0] if row else None)
            if not tracked:
                return []
            symbols = sorted(a.lower() + "usdt" for a in tracked)
            cur.execute("""
                SELECT m.symbol,
                       max(c.closed_at) FILTER (WHERE c.interval_minutes=15),
                       max(c.closed_at) FILTER (WHERE c.interval_minutes=30)
                FROM market_prices m
                LEFT JOIN market_candles c ON c.exchange=m.exchange AND c.symbol=m.symbol
                WHERE m.exchange='HTX' AND m.symbol=ANY(%s)
                  AND m.observed_at BETWEEN now()-interval '60 seconds'
                                        AND now()+interval '5 seconds'
                GROUP BY m.symbol
            """, (symbols,))
            rows = cur.fetchall()
    if explicit and not rows:
        raise ValueError("No fresh HTX quote for requested asset")
    due = []
    slot = int(now.timestamp()) // 900
    for symbol, latest15, latest30 in rows:
        if explicit or any(t is None or t < now - REFRESH_AFTER for t in (latest15, latest30)):
            # Rotate equally eligible assets so a failed listing cannot starve others.
            rank = hashlib.sha256(f"{slot}:{symbol}".encode()).digest()
            due.append((rank, symbol))
    return [symbol for _, symbol in sorted(due)[:MAX_ASSETS]]

def refresh(symbol):
    success = 0
    now = datetime.now(timezone.utc)
    for minutes, size in ((15, 673), (30, 1442)):
        try:
            rows = candles(symbol, minutes, size, now)
            with psycopg.connect(DSN) as conn:
                with conn.cursor() as cur:
                    cur.execute("SET LOCAL statement_timeout = '30s'")
                    cur.executemany(SQL, rows)
                    inserted = cur.rowcount
            logging.info("%s %smin: fetched=%s inserted=%s", symbol.upper(), minutes, len(rows), inserted)
            success += 1
        except Exception as exc:
            logging.warning("%s %smin failed: %s", symbol.upper(), minutes, type(exc).__name__)
        time.sleep(1)
    return success == 2

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--asset", type=str.upper, help="Refresh one available HTX asset")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    if args.asset and not valid_asset(args.asset):
        parser.error("Expected an alphanumeric non-USDT asset ticker")
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    planned = planned_assets(datetime.now(timezone.utc), args.asset)
    logging.info("Assets due: %s", ", ".join(s.upper() for s in planned) or "none")
    if args.dry_run:
        return
    results = [refresh(symbol) for symbol in planned]
    with psycopg.connect(DSN) as conn:
        with conn.cursor() as cur:
            cur.execute("SET LOCAL statement_timeout = '30s'")
            cur.execute("DELETE FROM market_candles WHERE closed_at < now() - interval '30 days'")
            logging.info("Expired candles removed: %s", cur.rowcount)
    logging.info("History refresh: %s/%s assets complete", sum(results), len(results))
    if results and not all(results):
        raise SystemExit(1)

if __name__ == "__main__":
    main()
