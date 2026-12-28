"""One-off read-only HTX P2P capability probe; no persistence or raw output."""
import base64
import hashlib
import hmac
import http.client
import json
import re
import ssl
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote, urlencode

HOST = "api.huobi.pro"
P2P = "/v1/api/c2c/order/history"
ACCOUNTS = "/v1/account/accounts"
SOURCE = Path("/var/lib/cryptopilot-p2p/purchases.json")
SHA = "e23bd3df19a44906824ebc069dabeda705fa69e2806685d445cf309bd0907a79"
MODULE = Path("/opt/cryptopilot/source/backend/htx_private.py")
BLOB = "d83b242ad1d40834a28959d1f38e1433a496e2cc"

def require(ok, msg):
    if not ok:
        raise RuntimeError(msg)

def load_existing():
    raw = MODULE.read_bytes()
    blob = hashlib.sha1(("blob %d\0" % len(raw)).encode() + raw).hexdigest()
    require(blob == BLOB, "HTX source differs; review required")
    ns = {"__name__": "cp_p2p_probe_dependency", "__file__": str(MODULE)}
    exec(compile(raw, str(MODULE), "exec"), ns)
    return ns

def call(path, signed, keys, ipv4):
    require(path in (ACCOUNTS, P2P), "Endpoint not allowed")
    require(path != ACCOUNTS or signed, "Baseline requires signature")
    query = ""
    if signed:
        params = {
            "AccessKeyId": keys["access_key"],
            "SignatureMethod": "HmacSHA256",
            "SignatureVersion": "2",
            "Timestamp": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S"),
        }
        query = urlencode(sorted(params.items()), quote_via=quote)
        payload = "\n".join(("GET", HOST, path, query))
        sig = base64.b64encode(hmac.new(keys["secret_key"].encode(),
                    payload.encode(), hashlib.sha256).digest()).decode()
        query = "?" + query + "&Signature=" + quote(sig, safe="")
    conn = http.client.HTTPSConnection(HOST, timeout=20,
                                       context=ssl.create_default_context())
    conn._create_connection = ipv4
    try:
        conn.request("GET", path + query, headers={"Accept": "application/json",
                     "Accept-Encoding": "identity", "Connection": "close"})
        res = conn.getresponse()
        raw = res.read(2_000_001)
        require(len(raw) <= 2_000_000, "Response size limit")
        try:
            data = json.loads(raw)
        except (ValueError, UnicodeError):
            data = None
        return res.status, data
    finally:
        conn.close()

def inspect(label, http, data, known):
    print(label + " HTTP:", http, flush=True)
    if not isinstance(data, dict):
        print(label + " JSON OBJECT: NO", flush=True)
        return set()
    status = data.get("status")
    safe_status = status if status in ("ok", "error", "fail", "success") else "OTHER_OR_ABSENT"
    print(label + " STATUS:", safe_status, flush=True)
    msg = " ".join(str(data.get(k, "")) for k in ("err-msg", "message", "msg", "err-code")).lower()
    categories = {
        "IP": ("incorrect ip", "ip address", "ip whitelist"),
        "AUTH": ("auth", "signature", "login", "access key", "access-key"),
        "PERMISSION": ("permission", "forbidden", "unauthorized"),
        "PARAMETERS": ("parameter", "required", "missing", "invalid argument"),
        "NOT_FOUND": ("not found", "not exist", "no route"),
    }
    hits = [k for k, words in categories.items() if any(w in msg for w in words)]
    print(label + " ERROR CLASS:", ",".join(hits) or "NONE_RECOGNIZED", flush=True)
    payload = data.get("data")
    rows = payload.get("openApiC2COrderInfoVOList") if isinstance(payload, dict) else payload
    if not isinstance(rows, list) or not all(isinstance(r, dict) for r in rows):
        print(label + " ORDER LIST: NOT_RECOGNIZED", flush=True)
        return set()
    ids = set()
    for row in rows:
        for field in ("orderId", "order_id", "order-id", "id", "orderNo", "orderNumber"):
            value = row.get(field)
            if isinstance(value, (str, int)) and not isinstance(value, bool):
                if str(value) in known:
                    ids.add(str(value))
    print(label + " ROW COUNT:", len(rows), flush=True)
    print(label + " ARCHIVE ID OVERLAP:", len(ids), flush=True)
    for field in ("orderId", "order_id", "id", "orderNo", "orderNumber",
                  "currency", "asset", "coin", "cryptoCurrency", "fiatCurrency",
                  "payCurrency", "tradeType", "side", "status", "amount", "quantity",
                  "price", "total", "fee", "createTime", "createdAt"):
        n = sum(field in row for row in rows)
        if n:
            print(label + " FIELD " + field + ":", n, flush=True)
    return ids

def main():
    raw = SOURCE.read_bytes()
    require(hashlib.sha256(raw).hexdigest() == SHA, "Archive SHA256 mismatch")
    known = {str(r["order_id"]) for r in json.loads(raw)["orders"]}
    require(len(known) == 37, "Archive ID count mismatch")
    print("ARCHIVE INTEGRITY: 37 / 37 OK", flush=True)
    ns = load_existing()
    require(ns["HOST"] == HOST, "HTX host mismatch")
    keys = json.loads(ns["KEY_FILE"].read_text())
    require(all(isinstance(keys.get(k), str) and keys[k] for k in ("access_key", "secret_key")),
            "Missing credential fields")
    ipv4 = ns["connect_ipv4"]
    http, data = call(ACCOUNTS, True, keys, ipv4)
    require(http == 200 and isinstance(data, dict) and data.get("status") == "ok"
            and isinstance(data.get("data"), list), "Existing HTX read authentication failed")
    print("EXISTING HTX READ AUTH / IPV4: OK", flush=True)
    time.sleep(1)
    public = inspect("UNSIGNED P2P", *call(P2P, False, keys, ipv4), known)
    time.sleep(1)
    signed = inspect("SIGNED P2P", *call(P2P, True, keys, ipv4), known)
    if signed - public:
        print("PERSONAL HISTORY CANDIDATE: ARCHIVE OVERLAP; REVIEW REQUIRED")
    else:
        print("PERSONAL HISTORY NOT CONFIRMED BY THIS PROBE")
    print("===== CP HTX P2P READ PROBE COMPLETE =====")
    print("NO IMPORT / NO DATABASE WRITES / NO TRADE OR TRANSFER REQUESTS")

if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        # Never output request URLs, response values, or credential-bearing exceptions.
        print("STOP:", type(exc).__name__)
        sys.exit(1)
