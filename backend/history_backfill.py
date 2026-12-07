"""Import completed HTX spot candles without modifying portfolio or live snapshots."""
import argparse
import json
import re
from datetime import datetime, timezone, timedelta
from decimal import Decimal, localcontext
from urllib.parse import urlencode
from urllib.request import Request, urlopen

import psycopg

DSN = "dbname=cryptopilot_db user=cryptopilot host=/var/run/postgresql connect_timeout=3"
URL = "https://api.huobi.pro/market/history/kline"
SQL = """
INSERT INTO market_candles(exchange,symbol,interval_minutes,opened_at,closed_at,close_price)
VALUES ('HTX',%s,%s,%s,%s,%s)
ON CONFLICT (exchange,symbol,interval_minutes,opened_at) DO NOTHING
"""

def candles(symbol, minutes, size, now):
    query = urlencode({"symbol":symbol, "period":f"{minutes}min", "size":size})
    req = Request(URL+"?"+query, headers={"User-Agent":"CRYPTOPILOT/2.0"})
    with urlopen(req, timeout=30) as response:
        raw = response.read(8*1024*1024+1)
    if len(raw)>8*1024*1024:
        raise ValueError("HTX response too large")
    data = json.loads(raw, parse_float=Decimal)
    if data.get("status")!="ok" or not isinstance(data.get("data"),list):
        raise ValueError("Invalid HTX candle response")
    rows = {}
    cutoff = now-timedelta(days=30)
    for item in data["data"]:
        epoch = item["id"]
        if type(epoch) is not int or epoch % (minutes*60):
            raise ValueError("Invalid candle timestamp")
        opened = datetime.fromtimestamp(epoch, timezone.utc)
        closed = opened+timedelta(minutes=minutes)
        if closed > now or closed < cutoff:
            continue
        price = Decimal(str(item["close"]))
        if not price.is_finite() or not 0 < price < Decimal("1e20"):
            raise ValueError("Invalid candle price")
        with localcontext() as ctx:
            ctx.prec=50
            price=price.quantize(Decimal("1e-18"))
        if not 0 < price < Decimal("1e20"):
            raise ValueError("Candle outside numeric precision")
        rows[epoch]=(symbol,minutes,opened,closed,price)
    if not rows:
        raise ValueError("No completed candles")
    return [rows[k] for k in sorted(rows)]

def main():
    parser=argparse.ArgumentParser()
    parser.add_argument("asset", nargs="?", default="BTC")
    asset=parser.parse_args().asset.upper()
    if not re.fullmatch(r"[A-Z0-9]{1,40}",asset) or asset=="USDT":
        parser.error("Expected a non-USDT asset ticker")
    symbol=asset.lower()+"usdt"
    now=datetime.now(timezone.utc)
    rows=[]
    for minutes,size in [(15,673),(30,1442)]:
        batch=candles(symbol,minutes,size,now)
        print(f"{asset} {minutes}min: {len(batch)} completed candles; {batch[0][3]} to {batch[-1][3]}")
        rows.extend(batch)
    with psycopg.connect(DSN) as conn:
        with conn.cursor() as cur:
            cur.execute("SET LOCAL statement_timeout = '30s'")
            cur.executemany(SQL,rows)
            print("Inserted candles:",cur.rowcount)
            cur.execute("DELETE FROM market_candles WHERE closed_at < now() - interval '30 days'")
            print("Expired candles removed:",cur.rowcount)
    print("HTX backfill: OK")

if __name__=="__main__":
    main()
