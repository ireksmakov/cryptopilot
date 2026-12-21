#!/usr/bin/env python3
"""Stage 69.1c: existing credentials and direct IPv4 read-only audit."""
import base64
import hashlib
import hmac
import http.client
import socket
import ssl
import stat
import json
import os
import re
import sys
import time
from datetime import datetime, timezone
from decimal import Decimal
from urllib.parse import urlencode, quote, urlsplit

HOST = "api.huobi.pro"
LIMIT = 2_000_000
DAY = 86400000
ALLOWED = {"/v2/account/asset-valuation", "/v2/account/valuation",
           "/v1/order/matchresults", "/v1/account/accounts"}

def signed_url(path, params, key, secret, stamp):
    if path not in ALLOWED:
        raise ValueError("Endpoint not permitted")
    fields = dict(params, AccessKeyId=key, SignatureMethod="HmacSHA256",
                  SignatureVersion="2", Timestamp=stamp)
    query = urlencode(sorted(fields.items()), quote_via=quote)
    message = "\n".join(("GET", HOST, path, query))
    sig = base64.b64encode(hmac.new(secret.encode(), message.encode(),
                                   hashlib.sha256).digest()).decode()
    return "https://" + HOST + path + "?" + query + "&" + urlencode({"Signature": sig})

def safe_code(value):
    value = str(value)
    return value if re.fullmatch(r"[a-zA-Z0-9_-]{1,60}", value) else "unknown"

def number(value):
    if value is None or isinstance(value, bool):
        raise ValueError("Missing number")
    n = Decimal(str(value))
    if not n.is_finite():
        raise ValueError("Nonfinite number")
    return n

def utc(ms):
    return datetime.fromtimestamp(ms/1000, timezone.utc).isoformat()

def connect_ipv4(address, timeout=20, source_address=None):
    host, port = address
    for family, kind, proto, _, addr in socket.getaddrinfo(host, port, socket.AF_INET, socket.SOCK_STREAM):
        sock = socket.socket(family, kind, proto)
        try:
            sock.settimeout(timeout)
            if source_address:
                sock.bind(source_address)
            sock.connect(addr)
            return sock
        except OSError:
            sock.close()
    raise OSError("IPv4 connection failed")

def direct_get(target, limit=LIMIT):
    conn = http.client.HTTPSConnection(HOST, timeout=20, context=ssl.create_default_context())
    conn._create_connection = connect_ipv4
    try:
        conn.request("GET", target, headers={"Accept": "application/json"})
        response = conn.getresponse()
        return response.status, response.read(limit+1)
    finally:
        conn.close()

def existing_credentials():
    fd = os.open("/etc/cryptopilot/htx.json", os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(fd, "r", encoding="utf-8") as stream:
        st = os.fstat(stream.fileno())
        if not stat.S_ISREG(st.st_mode) or st.st_mode & 0o027 or st.st_size > 65536:
            raise ValueError("Unexpected credential file permissions or type")
        d = json.load(stream)
    k, secret = d["access_key"], d["secret_key"]
    if not isinstance(k, str) or not isinstance(secret, str) or not k or not secret:
        raise ValueError("Missing credentials")
    return k, secret

class Client:
    def __init__(self, key, secret):
        self.key = key
        self.secret = secret
    def get(self, path, params):
        stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
        url = signed_url(path, params, self.key, self.secret, stamp)
        try:
            parsed = urlsplit(url)
            if parsed.scheme != "https" or parsed.netloc != HOST or parsed.path != path:
                raise ValueError("Unexpected request destination")
            status, raw = direct_get(parsed.path + "?" + parsed.query)
            if status != 200:
                print("HTTP STATUS:", status)
                return None
        except Exception as exc:
            print("REQUEST FAILED:", type(exc).__name__)
            return None
        try:
            if len(raw) > LIMIT:
                raise ValueError("Oversized response")
            d = json.loads(raw)
            if not isinstance(d, dict):
                raise ValueError("Unexpected response")
            if d.get("status") != "ok" and str(d.get("code")) != "200":
                print("HTX ERROR CODE:", safe_code(d.get("err-code", d.get("code"))))
                # Print only fixed diagnostic labels, never arbitrary server text or signed URLs.
                msg = " ".join(str(d.get(k, "")) for k in ("message", "err-msg", "msg")).lower()
                labels = [label for label, terms in (
                    ("SIGNATURE", ("signature",)),
                    ("IP RESTRICTION", ("ip address", "whitelist", "white list", "ip binding")),
                    ("KEY", ("api key", "access key", "accesskey", "api-key")),
                    ("TIME", ("timestamp", "expired")),
                    ("PERMISSION", ("permission", "forbidden")),
                    ("PARAMETER", ("parameter", "invalid field")),
                    ("SERVICE", ("service unavailable", "system error")),
                ) if any(t in msg for t in terms)]
                print("ERROR CATEGORY:", ", ".join(labels) if labels else "UNCLASSIFIED")
                return None
            if d.get("success") is False or d.get("ok") is False:
                print("HTX RESULT UNSUCCESSFUL")
                return None
            return d
        except Exception as exc:
            print("INVALID RESPONSE:", type(exc).__name__)
            return None

def check_clock(client):
    try:
        start = time.time()*1000
        status, raw = direct_get("/v1/common/timestamp", 65536)
        if status != 200 or len(raw) > 65536:
            raise ValueError("Clock response unavailable")
        d = json.loads(raw)
        end = time.time()*1000
        if d.get("status") != "ok" or type(d.get("data")) is not int:
            raise ValueError("Invalid clock response")
        offset = d["data"] - (start + end)/2
        print("SERVER CLOCK OFFSET MS:", round(offset))
        print("CLOCK ROUND TRIP MS:", round(end-start))
        return abs(offset) <= 5000
    except Exception as exc:
        print("CLOCK CHECK UNAVAILABLE:", type(exc).__name__)
        return False

def check_auth(client):
    print("\nBASE AUTH: GET /v1/account/accounts", flush=True)
    d = client.get("/v1/account/accounts", {})
    if not d or not isinstance(d.get("data"), list):
        print("BASE AUTH FAILED")
        return False
    accounts = d["data"]
    print("BASE AUTH: OK")
    print("SPOT ACCOUNTS:", sum(isinstance(a, dict) and a.get("type") == "spot" for a in accounts))
    return True

def valuations(client):
    values = {}
    for currency in ("RUB", "USD"):
        print("\nSPOT VALUATION", currency, flush=True)
        d = client.get("/v2/account/asset-valuation",
                       {"accountType": "spot", "valuationCurrency": currency})
        try:
            data = d["data"]
            v = number(data["balance"])
            if v < 0:
                raise ValueError("Negative balance")
            stamp = int(data["timestamp"])
            values[currency] = (v, stamp)
            print("BALANCE:", v)
            print("TIMESTAMP UTC:", utc(stamp))
            print("RESPONSE FIELDS:", ",".join(sorted(safe_code(k) for k in data)))
        except Exception:
            print("VALUATION UNAVAILABLE")
    if len(values) == 2:
        rub, rt = values["RUB"]
        usd, ut = values["USD"]
        if usd > 0 and abs(rt-ut) <= 60000:
            print("IMPLIED RUB PER USD (ACCOUNT ESTIMATE):", rub/usd)
        else:
            print("CROSS-CURRENCY RATIO NOT COMPARABLE")
    for scope, params in (("ALL", {"valuationCurrency": "BTC"}),
                          ("SPOT", {"accountType": "1", "valuationCurrency": "BTC"})):
        print("\nTODAY PROFIT", scope, "(BTC)", flush=True)
        d = client.get("/v2/account/valuation", params)
        try:
            data = d["data"]
            for field in ("totalBalance", "todayProfit", "todayProfitRate"):
                print(field, ":", number(data.get(field)))
            updated = data.get("updated") or {}
            print("UPDATED SUCCESS:", updated.get("success") is True)
            if updated.get("time") is not None:
                print("UPDATED UTC:", utc(int(updated["time"])))
            print("RESPONSE FIELDS:", ",".join(sorted(safe_code(k) for k in data)))
        except Exception:
            print("TODAY PROFIT UNAVAILABLE")
    return values

def windows(now):
    # Stay a day inside the documented 120-day limit.
    start = now - 119*DAY
    while start <= now:
        end = min(start + 2*DAY - 1, now)
        yield start, end
        start = end + 1

def summarize(rows):
    buys = sells = 0
    buy_qty = buy_value = sell_qty = sell_value = Decimal(0)
    fees = {}
    first = last = None
    for r in rows:
        if r.get("symbol") != "zrousdt":
            raise ValueError("Wrong symbol")
        q = number(r["filled-amount"])
        p = number(r["price"])
        fee = number(r["filled-fees"])
        fc = r.get("fee-currency")
        if q <= 0 or p <= 0 or not isinstance(fc, str) or not re.fullmatch(r"[a-zA-Z0-9]{1,40}", fc):
            raise ValueError("Invalid fill")
        side = r["type"].split("-")[0]
        if side == "buy":
            buys += 1
            buy_qty += q
            buy_value += q*p
        elif side == "sell":
            sells += 1
            sell_qty += q
            sell_value += q*p
        else:
            raise ValueError("Unknown side")
        fees[fc] = fees.get(fc, Decimal(0)) + fee
        ts = int(r["created-at"])
        first = ts if first is None else min(first, ts)
        last = ts if last is None else max(last, ts)
    return buys, sells, buy_qty, buy_value, sell_qty, sell_value, fees, first, last

def audit_zro(client):
    now = int(time.time()*1000) - 1000
    ranges = list(windows(now))
    fills = {}
    complete = 0
    print("\nZRO/USDT MATCH HISTORY (119 DAYS)", flush=True)
    for i, (start, end) in enumerate(ranges, 1):
        params = {"symbol": "zrousdt", "start-time": str(start),
                  "end-time": str(end), "size": "500"}
        d = client.get("/v1/order/matchresults", params)
        if not d or not isinstance(d.get("data"), list):
            print("INCOMPLETE WINDOW:", i, utc(start), flush=True)
            break
        rows = d["data"]
        # Never silently call a capped page complete.
        if len(rows) >= 500 or d.get("next-id") is not None or d.get("next-time") is not None:
            print("PAGINATION REQUIRED IN WINDOW:", i, flush=True)
            break
        try:
            for r in rows:
                ts = int(r["created-at"])
                if not start <= ts <= end or r.get("symbol") != "zrousdt":
                    raise ValueError("Unexpected fill")
                rid = str(r["id"])
                if rid in fills:
                    raise ValueError("Duplicate fill")
                fills[rid] = r
            summarize(rows)
        except Exception:
            print("INVALID WINDOW:", i, flush=True)
            print("NO HISTORY TOTALS: invalid response")
            return
        complete += 1
        if i % 10 == 0 or rows or i == len(ranges):
            print("WINDOWS:", i, "/", len(ranges), "FILLS:", len(fills), flush=True)
        time.sleep(0.35)
    result = summarize(list(fills.values()))
    buys, sells, bq, bv, sq, sv, fees, first, last = result
    print("COVERAGE:", complete, "/", len(ranges))
    print("HISTORY COMPLETE WITHIN WINDOW:", complete == len(ranges))
    print("BUY FILLS:", buys, "SELL FILLS:", sells)
    print("GROSS BUY QTY:", bq, "GROSS BUY USDT:", bv)
    print("GROSS SELL QTY:", sq, "GROSS SELL USDT:", sv)
    for asset, fee in sorted(fees.items()):
        print("FEES", asset.upper(), ":", fee)
    if first is not None:
        print("FIRST FILL UTC:", utc(first))
        print("LAST FILL UTC:", utc(last))
    print("NOT A LIFETIME COST BASIS; older trades, other pairs and transfers not covered")

def self_test():
    sample = signed_url("/v2/account/asset-valuation", {"valuationCurrency":"RUB"},
                        "test", "secret", "2026-12-21T00:00:00")
    assert sample.startswith("https://api.huobi.pro/v2/account/asset-valuation?")
    assert "secret" not in sample and "Signature=" in sample
    try:
        signed_url("/v1/order/orders/place", {}, "test", "secret", "x")
    except ValueError:
        pass
    else:
        raise AssertionError("Write endpoint permitted")
    r = list(windows(1800000000000))
    assert len(r) == 60 and all(b-a < 2*DAY for a,b in r)
    assert all(r[i][1]+1 == r[i+1][0] for i in range(len(r)-1))
    v = summarize([{"symbol":"zrousdt","filled-amount":"2","price":"4",
                    "filled-fees":"0.01","fee-currency":"zro","type":"buy-limit",
                    "created-at":1800000000000}])
    assert v[:4] == (1, 0, Decimal(2), Decimal(8))
    print("AUDIT SELF-TEST: OK")

def main():
    if sys.argv[1:] == ["--self-test"]:
        self_test()
        return
    if len(sys.argv) != 1 or not sys.stdin.isatty():
        print("Run interactively in Termius")
        raise SystemExit(1)
    self_test()
    key, secret = existing_credentials()
    print("EXISTING SERVER CREDENTIALS LOADED (NOT DISPLAYED)")
    print("TRANSPORT: DIRECT HTTPS IPV4")
    client = Client(key, secret)
    del key, secret
    if not check_clock(client):
        print("STOP: verify server time or timestamp endpoint")
        raise SystemExit(1)
    if not check_auth(client):
        print("STOP: existing credentials with IPv4 not authenticated; inspect configuration without changing it")
        raise SystemExit(1)
    values = valuations(client)
    if not values:
        print("VALUATION NOT VERIFIED; CHECKING TRADE HISTORY INDEPENDENTLY")
    print("\nZRO HISTORY PROBE (last 24 hours)")
    now = int(time.time()*1000) - 1000
    d = client.get("/v1/order/matchresults", {"symbol":"zrousdt",
                   "start-time":str(now-DAY), "end-time":str(now), "size":"100"})
    if d and isinstance(d.get("data"), list):
        print("ZRO HISTORY ACCESS: OK")
        print("FILLS RETURNED:", len(d["data"]))
        print("PAGE MAY BE TRUNCATED:", len(d["data"]) >= 100)
        audit_zro(client)
    else:
        print("ZRO HISTORY ACCESS: NOT VERIFIED")
    print("\n===== HTX EXISTING IPV4 AUDIT 69.1c FINISHED =====")
    print("READ ONLY; NO DATABASE OR ACCOUNT CHANGES")

if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print("STOP:", type(exc).__name__)
        raise SystemExit(1)
