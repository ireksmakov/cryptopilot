"""Read-only public HTX OHLC candles. No account keys or database writes."""
import json
import math
import time
from threading import Lock
from urllib.parse import urlencode
from urllib.request import Request, urlopen

PERIODS = {1: ("15min", 900, 97), 7: ("4hour", 14400, 43), 30: ("1day", 86400, 31)}
URL = "https://api.huobi.pro/market/history/kline"
_cache = {}
_lock = Lock()
_retry_at = 0.0

def normalize(data, symbol, days, now):
    period, step, size = PERIODS[days]
    if not isinstance(data, dict) or data.get("status") != "ok" or data.get("ch") != f"market.{symbol}.kline.{period}":
        raise ValueError("Invalid HTX candle response")
    rows = data.get("data")
    if not isinstance(rows, list) or not rows or len(rows) > size:
        raise ValueError("Invalid HTX candle count")
    result = {}
    for row in rows:
        t = row["id"]
        if type(t) is not int or t > now + 5 or t < 0:
            raise ValueError("Invalid candle time")
        if t + step <= now - days * 86400:
            continue
        prices = [float(row[k]) for k in ("open", "high", "low", "close")]
        o, h, l, c = prices
        if not all(math.isfinite(v) and v > 0 for v in prices) or not l <= min(o,c) <= max(o,c) <= h:
            raise ValueError("Invalid candle OHLC")
        if t in result:
            raise ValueError("Duplicate candle")
        result[t] = dict(time=t, open=o, high=h, low=l, close=c)
    if not result:
        raise ValueError("No current-window candles")
    return [result[t] for t in sorted(result)]

def snapshot(asset, days):
    global _retry_at
    key = (asset, days)
    if not _lock.acquire(blocking=False):
        raise ValueError("Candle refresh busy")
    try:
        now = time.monotonic()
        old = _cache.get(key)
        if old and now - old[0] < 15:
            return old[1]
        if now < _retry_at:
            raise ValueError("HTX retry delay")
        period, step, size = PERIODS[days]
        symbol = asset.lower() + "usdt"
        try:
            request = Request(URL + "?" + urlencode(dict(symbol=symbol, period=period, size=size)),
                              headers={"User-Agent": "CRYPTOPILOT/2.0", "Accept": "application/json"})
            with urlopen(request, timeout=8) as response:
                raw = response.read(512001)
            if len(raw) > 512000:
                raise ValueError("Response too large")
            candles = normalize(json.loads(raw), symbol, days, time.time())
        except Exception:
            _retry_at = time.monotonic() + 5
            raise ValueError("HTX candles unavailable") from None
        value = {"exchange":"HTX", "asset":asset, "days":days, "interval_seconds":step,
                 "observed_at":int(time.time()), "candles":candles}
        if len(_cache) >= 128:
            _cache.pop(min(_cache, key=lambda k:_cache[k][0]))
        _cache[key] = (time.monotonic(), value)
        return value
    finally:
        _lock.release()

def selftest():
    now=1800000000
    row={"id":now-900,"open":2,"high":4,"low":1,"close":3}
    data={"status":"ok","ch":"market.btcusdt.kline.15min","data":[row]}
    assert normalize(data,"btcusdt",1,now)==[dict(time=now-900,open=2,high=4,low=1,close=3)]
    for bad in [dict(row,high=2),dict(row,low=0),dict(row,close=float("nan")),dict(row,id=now+100)]:
        try:
            normalize(dict(data,data=[bad]),"btcusdt",1,now)
        except ValueError:
            pass
        else:
            raise AssertionError("Invalid candle accepted")
    assert len(normalize(dict(data,data=[row,dict(row,id=now-2700)]),"btcusdt",1,now))==2
    print("HTX OHLC SELF-TEST: OK")

if __name__ == "__main__":
    selftest()
