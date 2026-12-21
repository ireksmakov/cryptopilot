"""Read-only official HTX spot RUB/USD valuation; no portfolio or DB writes."""
import base64
import hashlib
import hmac
import http.client
import json
import ssl
import time
from datetime import datetime, timezone
from decimal import Decimal
from threading import Lock
from urllib.parse import quote, urlencode

from htx_private import HOST, KEY_FILE, connect_ipv4

PATH = "/v2/account/asset-valuation"
TTL = 30
MAX_AGE = 90
MAX_SKEW_MS = 15000
_lock = Lock()
_cache = None
_retry_at = 0.0

class ValuationError(RuntimeError):
    pass

def read_currency(currency):
    if currency not in ("RUB", "USD"):
        raise ValuationError("Unsupported valuation currency")
    keys = json.loads(KEY_FILE.read_text())
    params = {"AccessKeyId": keys["access_key"], "SignatureMethod": "HmacSHA256",
              "SignatureVersion": "2", "Timestamp": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S"),
              "accountType": "spot", "valuationCurrency": currency}
    query = urlencode(sorted(params.items()), quote_via=quote)
    payload = "\n".join(("GET", HOST, PATH, query))
    sig = base64.b64encode(hmac.new(keys["secret_key"].encode(), payload.encode(), hashlib.sha256).digest()).decode()
    conn = http.client.HTTPSConnection(HOST, timeout=8, context=ssl.create_default_context())
    conn._create_connection = connect_ipv4
    try:
        conn.request("GET", PATH+"?"+query+"&Signature="+quote(sig,safe=""))
        res = conn.getresponse()
        if res.status != 200:
            raise ValuationError("HTX valuation unavailable")
        raw = res.read(65537)
        if len(raw)>65536:
            raise ValuationError("Oversized response")
        data = json.loads(raw)
    finally:
        conn.close()
    if not isinstance(data,dict) or (data.get("status")!="ok" and str(data.get("code"))!="200") or data.get("success") is False or data.get("ok") is False:
        raise ValuationError("HTX valuation rejected")
    return data["data"]

def normalize(row, now_ms):
    if not isinstance(row,dict) or type(row.get("timestamp")) is not int:
        raise ValuationError("Invalid snapshot")
    ts = row["timestamp"]
    if not now_ms-MAX_AGE*1000 <= ts <= now_ms+5000:
        raise ValuationError("Stale snapshot")
    raw = row.get("balance")
    if isinstance(raw,bool) or raw is None:
        raise ValuationError("Invalid balance")
    v = Decimal(str(raw))
    if not v.is_finite() or not 0 <= v <= Decimal("1e20"):
        raise ValuationError("Invalid balance")
    return v,ts

def build_snapshot(rub_row, usd_row, now_ms):
    rub,rt = normalize(rub_row,now_ms)
    usd,ut = normalize(usd_row,now_ms)
    if abs(rt-ut)>MAX_SKEW_MS:
        raise ValuationError("Unsynchronized currency snapshots")
    rate = rub/usd if rub>0 and usd>0 else None
    if rate is not None and not Decimal("0.001") <= rate <= Decimal("1000000"):
        raise ValuationError("Invalid implied rate")
    return {"exchange":"HTX","account":"spot","source":"official_asset_valuation",
            "rub":str(rub),"usd":str(usd),"rub_timestamp_ms":rt,"usd_timestamp_ms":ut,
            "implied_rub_per_usd":None if rate is None else str(rate),"max_age_seconds":MAX_AGE}

def fresh(snapshot,now_ms):
    return all(now_ms-MAX_AGE*1000 < snapshot[k] <= now_ms+5000
               for k in ("rub_timestamp_ms","usd_timestamp_ms"))

def response(snapshot, now_ms):
    age = max(0,(now_ms-min(snapshot["rub_timestamp_ms"],snapshot["usd_timestamp_ms"]))/1000)
    if age>=MAX_AGE:
        raise ValuationError("Expired official valuation")
    return {**snapshot,"age_seconds":age}

def snapshot():
    global _cache,_retry_at
    if not _lock.acquire(blocking=False):
        raise ValuationError("Valuation refresh in progress")
    try:
        now = time.monotonic()
        now_ms = int(time.time()*1000)
        if _cache is not None:
            checked, value = _cache
            if now-checked<TTL and fresh(value,now_ms):
                return response(value,now_ms)
        if now<_retry_at:
            raise ValuationError("HTX valuation temporarily unavailable")
        try:
            rub = read_currency("RUB")
            usd = read_currency("USD")
            now_ms = int(time.time()*1000)
            value = build_snapshot(rub,usd,now_ms)
            result = response(value,now_ms)
            _cache = (time.monotonic(),value)
            return result
        except Exception:
            _cache = None
            _retry_at = time.monotonic()+TTL
            raise ValuationError("HTX valuation temporarily unavailable") from None
    finally:
        _lock.release()

def self_test():
    now=1800000000000
    rub={"balance":"7825.10","timestamp":now-1000}
    usd={"balance":"94.27","timestamp":now-2000}
    s=build_snapshot(rub,usd,now)
    assert Decimal(s["implied_rub_per_usd"])==Decimal("7825.10")/Decimal("94.27")
    assert s["rub"]=="7825.10" and response(s,now)["age_seconds"]==2
    assert not fresh(s,now+90000)
    assert build_snapshot(dict(rub,balance="0"),dict(usd,balance="0"),now)["implied_rub_per_usd"] is None
    for bad in (dict(rub,balance="-1"),dict(rub,balance="NaN"),dict(rub,balance=True),dict(rub,timestamp=now-90001),dict(rub,timestamp=now+5001),dict(rub,timestamp=now-18000)):
        try:
            build_snapshot(bad,usd,now)
        except (ValuationError,ArithmeticError):
            pass
        else:
            raise AssertionError("Invalid snapshot accepted")
    print("HTX VALUATION SELF-TEST: OK")

if __name__=="__main__":
    self_test()
