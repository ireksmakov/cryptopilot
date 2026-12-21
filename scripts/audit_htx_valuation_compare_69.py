#!/usr/bin/env python3
"""Stage 69.2a: synchronized valuation comparison, read only."""
import base64
import hashlib
import hmac
import getpass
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

SITE = "cryptopilot.fizmat-course.com"

def site_get(path, auth):
    if path not in ("/api/market", "/api/market?balances=true"):
        raise ValueError("Unexpected site endpoint")
    conn = http.client.HTTPSConnection(SITE, timeout=20, context=ssl.create_default_context())
    try:
        conn.request("GET", path, headers={"Authorization": auth, "Cache-Control":"no-cache"})
        res = conn.getresponse()
        if res.status != 200:
            print("SITE HTTP STATUS:", res.status)
            raise ValueError("Site response unavailable")
        raw = res.read(LIMIT+1)
        if len(raw) > LIMIT:
            raise ValueError("Oversized site response")
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise ValueError("Unexpected site response")
        return data
    finally:
        conn.close()

def timestamp_ms(value):
    dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        raise ValueError("Timezone missing")
    return int(dt.timestamp()*1000)

def cp_valuation(bal, market, now):
    if bal.get("exchange") != "HTX" or bal.get("account") != "spot":
        raise ValueError("Unexpected account scope")
    stamp = timestamp_ms(bal["observed_at"])
    if not now-60000 <= stamp <= now+5000:
        raise ValueError("Stale balance")
    fx = number(market["fx"]["rate"])
    if fx <= 0:
        raise ValueError("Invalid FX")
    rows, missing, times = {}, [], [stamp]
    total = Decimal(0)
    for asset, row in sorted(bal["balances"].items()):
        if not re.fullmatch(r"[A-Z0-9]{1,40}", asset):
            raise ValueError("Invalid asset")
        qty = number(row["total"])
        if qty < 0:
            raise ValueError("Negative balance")
        if not qty:
            continue
        try:
            if asset == "USDT":
                price = Decimal(1)
            else:
                q = market["quotes"][asset]
                qt = timestamp_ms(q["observed_at"])
                if not now-60000 <= qt <= now+5000:
                    raise ValueError("Stale quote")
                price = number(q["price"])
                times.append(qt)
            if price <= 0:
                raise ValueError("Invalid price")
            value = qty*price
            rows[asset] = value
            total += value
        except (KeyError, TypeError, ValueError, ArithmeticError):
            missing.append(asset)
    return total, fx, rows, missing, times

def official_value(client, currency):
    d = client.get("/v2/account/asset-valuation",
                   {"accountType":"spot", "valuationCurrency":currency})
    data = d["data"]
    v, stamp = number(data["balance"]), int(data["timestamp"])
    if v < 0 or not int(time.time()*1000)-60000 <= stamp <= int(time.time()*1000)+5000:
        raise ValueError("Official value invalid or stale")
    return v, stamp

def show_today(client):
    print("\nTODAY PROFIT SPOT (BTC)")
    d = client.get("/v2/account/valuation", {"accountType":"1", "valuationCurrency":"BTC"})
    if not d or not isinstance(d.get("data"), dict):
        print("TODAY RESPONSE UNAVAILABLE")
        return
    data = d["data"]
    print("RESPONSE FIELDS:", ",".join(sorted(safe_code(k) for k in data)))
    for field in ("totalBalance", "todayProfit", "todayProfitRate"):
        try:
            print(field, ":", number(data.get(field)))
        except (ValueError, ArithmeticError):
            print(field, ": NOT PROVIDED OR INVALID")
    updated = data.get("updated")
    if isinstance(updated, dict):
        print("UPDATED SUCCESS:", updated.get("success") is True)
        if type(updated.get("time")) is int:
            try:
                print("UPDATED UTC:", utc(updated["time"]))
            except (ValueError, OverflowError, OSError):
                print("UPDATED TIME INVALID")
    else:
        print("UPDATED STATUS NOT PROVIDED")
    print("TODAY PROFIT IS NOT ROLLING 24H PNL; DO NOT SUBSTITUTE")

def self_test():
    now = 1800000000000
    dt = utc(now)
    bal = {"exchange":"HTX","account":"spot","observed_at":dt,
           "balances":{"BTC":{"total":"2"},"USDT":{"total":"3"},"ZRO":{"total":"1"}}}
    market = {"fx":{"rate":"80"},"quotes":{"BTC":{"observed_at":dt,"price":"10"}}}
    total,fx,rows,missing,times = cp_valuation(bal,market,now)
    assert total == 23 and fx == 80 and missing == ["ZRO"] and rows["USDT"] == 3
    assert all(t == now for t in times)
    try:
        cp_valuation(bal,market,now+60001)
    except ValueError:
        pass
    else:
        raise AssertionError("Stale balance accepted")
    try:
        signed_url("/v1/order/orders/place", {}, "test", "secret", "x")
    except ValueError:
        pass
    else:
        raise AssertionError("Write endpoint permitted")
    print("VALUATION COMPARISON SELF-TEST: OK")

def main():
    self_test()
    if sys.argv[1:] == ["--self-test"]:
        return
    if len(sys.argv) != 1 or not sys.stdin.isatty():
        raise ValueError("Run interactively")
    key, secret = existing_credentials()
    client = Client(key, secret)
    del key, secret
    if not check_clock(client) or not check_auth(client):
        raise ValueError("HTX connection not verified")
    user = getpass.getpass("Website login (hidden): ")
    pw = getpass.getpass("Website password (hidden): ")
    auth = "Basic " + base64.b64encode((user+":"+pw).encode()).decode()
    del user,pw
    start = int(time.time()*1000)
    rub, rt = official_value(client,"RUB")
    usd, ut = official_value(client,"USD")
    bal = site_get("/api/market?balances=true",auth)
    market = site_get("/api/market",auth)
    end = int(time.time()*1000)
    del auth
    total, fx, rows, missing, stamps = cp_valuation(bal,market,end)
    print("\n===== SPOT VALUATION COMPARISON =====")
    print("HTX RUB:", rub)
    print("HTX USD:", usd)
    print("CP USDT PRICED SUM:", total)
    print("CP CBR FX:", fx)
    print("CP RUB PRICED SUM:", total*fx)
    print("PRICED ASSETS:", len(rows))
    print("UNPRICED ASSETS:", ",".join(missing) or "NONE")
    print("REQUEST DURATION SEC:", (end-start)/1000)
    all_stamps = [rt,ut,*stamps]
    spread = max(all_stamps)-min(all_stamps)
    print("SNAPSHOT SPREAD SEC:", spread/1000)
    if usd>0 and abs(rt-ut)<=30000:
        implied = rub/usd
        print("HTX IMPLIED RUB PER USD:", implied)
        print("CBR MINUS IMPLIED RATE:", fx-implied)
        if not missing and spread<=60000 and end-start<=60000:
            print("CP RUB MINUS HTX RUB:", total*fx-rub)
            print("ILLUSTRATIVE FX EFFECT:", total*(fx-implied))
            print("REMAINING DIFFERENCE AT IMPLIED FX:", total*implied-rub)
            print("USD VS USDT AND PRICE/TIMING EFFECTS NOT SEPARATELY IDENTIFIED")
        else:
            print("NO DECOMPOSITION: incomplete or asynchronous snapshots")
    else:
        print("NO COMPARABLE FX RATIO")
    for a in ("BTC","ZRO","GRAM"):
        if a in rows:
            print(a, "CP RUB:", rows[a]*fx)
    show_today(client)
    print("\n===== HTX VALUATION AUDIT 69.2a FINISHED =====")
    print("READ ONLY; NO DATABASE OR ACCOUNT CHANGES")

if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print("STOP:", type(exc).__name__)
        raise SystemExit(1)
