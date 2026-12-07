"""Read-only HTX account diagnostics; credentials are loaded only at runtime."""
import argparse
import time
import base64
import hashlib
import hmac
import http.client
import json
import re
import socket
import ssl
from collections import defaultdict
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from urllib.parse import quote, urlencode

HOST = "api.huobi.pro"
KEY_FILE = Path("/etc/cryptopilot/htx.json")
ACCOUNTS = "/v1/account/accounts"
MATCHES = "/v1/order/matchresults"


def connect_ipv4(address, timeout=20, source_address=None):
    """Use IPv4 only for this HTTPS connection, not for the whole process."""
    host, port = address
    for family, kind, proto, _, addr in socket.getaddrinfo(
        host, port, socket.AF_INET, socket.SOCK_STREAM
    ):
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


class HTXError(RuntimeError):
    pass


def private_get(path, filters=None):
    if path not in (ACCOUNTS, MATCHES) and not re.fullmatch(
        r"/v1/(?:account/accounts/[0-9]+/balance|order/orders/[0-9]+)", path
    ):
        raise HTXError("Endpoint not permitted")
    keys = json.loads(KEY_FILE.read_text())
    params = {
        "AccessKeyId": keys["access_key"],
        "SignatureMethod": "HmacSHA256",
        "SignatureVersion": "2",
        "Timestamp": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S"),
    }
    if filters:
        if path != MATCHES or set(filters) - {"symbol", "start-time", "end-time", "size"}:
            raise HTXError("Query parameters not permitted")
        params.update(filters)
    query = urlencode(sorted(params.items()), quote_via=quote)
    payload = "\n".join(("GET", HOST, path, query))
    signature = base64.b64encode(hmac.new(
        keys["secret_key"].encode(), payload.encode(), hashlib.sha256
    ).digest()).decode()
    conn = http.client.HTTPSConnection(HOST, timeout=20,
                                       context=ssl.create_default_context())
    conn._create_connection = connect_ipv4
    try:
        conn.request("GET", path + "?" + query + "&Signature=" + quote(signature, safe=""))
        response = conn.getresponse()
        if response.status != 200:
            raise HTXError(f"HTTP status {response.status}")
        raw = response.read(8 * 1024 * 1024 + 1)
        if len(raw) > 8 * 1024 * 1024:
            raise HTXError("Response too large")
        data = json.loads(raw)
    finally:
        conn.close()
    if data.get("status") != "ok":
        msg = str(data.get("err-msg", ""))
        if "Incorrect IP" in msg:
            raise HTXError("Incorrect IP address")
        raise HTXError("HTX rejected request")
    return data["data"]


def spot_balances():
    accounts = private_get(ACCOUNTS)
    spot = [a for a in accounts if a.get("type") == "spot"
            and a.get("state") == "working"]
    if len(spot) != 1:
        raise HTXError("Expected exactly one active spot account")
    account_id = str(spot[0]["id"])
    data = private_get(f"{ACCOUNTS}/{account_id}/balance")
    if str(data.get("id")) != account_id or data.get("type") != "spot":
        raise HTXError("Unexpected account response")
    balances = defaultdict(lambda: {"trade": Decimal(0), "frozen": Decimal(0)})
    for row in data["list"]:
        asset = row["currency"].upper()
        kind = row["type"]
        amount = Decimal(str(row["balance"]))
        if not amount.is_finite() or amount < 0:
            raise HTXError("Invalid balance")
        if not amount:
            continue
        if not re.fullmatch(r"[A-Z0-9]{1,40}", asset):
            raise HTXError("Unexpected asset ticker")
        if kind not in ("trade", "frozen"):
            raise HTXError("Unexpected nonzero spot balance type")
        balances[asset][kind] += amount
    return dict(balances)


def match_history(symbol, days=45):
    if not re.fullmatch(r"[a-z0-9]{1,40}usdt", symbol) or not 1 <= days <= 119:
        raise HTXError("Invalid history scope")
    end = int(time.time() * 1000)
    start = end - days * 86400000
    seen = {}
    pending = []
    cursor = start
    while cursor <= end:
        stop = min(cursor + 48 * 3600000 - 1, end)
        pending.append((cursor, stop))
        cursor = stop + 1
    requests = 0
    while pending:
        lo, hi = pending.pop()
        requests += 1
        if requests > 500:
            raise HTXError("History request safety limit reached; no import")
        rows = private_get(MATCHES, {
            "symbol": symbol, "start-time": lo, "end-time": hi, "size": 500
        })
        time.sleep(0.25)
        if not isinstance(rows, list) or len(rows) > 500:
            raise HTXError("Unexpected history response")
        if len(rows) == 500:
            if lo == hi:
                raise HTXError("History window saturated; no import")
            mid = (lo + hi) // 2
            pending.extend(((lo, mid), (mid + 1, hi)))
            continue
        for row in rows:
            if row.get("symbol") != symbol or not lo <= int(row["created-at"]) <= hi:
                raise HTXError("Unexpected trade outside requested scope")
            key = str(row["id"])
            if key in seen and seen[key] != row:
                raise HTXError("Conflicting execution ID")
            seen[key] = row
    return sorted(seen.values(), key=lambda row: (int(row["created-at"]), str(row["id"])))


def show_history(symbol, days):
    rows = match_history(symbol, days)
    print("Pair:", symbol.upper())
    print("Requested days:", days)
    print("Executions found:", len(rows))
    print("UTC | Source | Side | Quantity | Price | Quote estimate | Fee | Fee currency | Deduction")
    for row in rows:
        date = datetime.fromtimestamp(int(row["created-at"]) / 1000, timezone.utc)
        qty, price, fee = (Decimal(str(row[k])) for k in ("filled-amount", "price", "filled-fees"))
        if not all(x.is_finite() for x in (qty, price, fee)) or qty <= 0 or price <= 0:
            raise HTXError("Invalid execution values")
        side = str(row["type"]).split("-")[0]
        if side not in ("buy", "sell"):
            raise HTXError("Unexpected execution side")
        def label(value):
            value = str(value or "-")
            return value if re.fullmatch(r"[A-Za-z0-9_-]{1,40}", value) else "unknown"
        print(f"{date.isoformat()} | {label(row.get('source'))} | {side} | {qty:f} | {price:f} | {qty*price:f} | {fee:f} | {label(row.get('fee-currency'))} | {label(row.get('fee-deduct-currency'))}/{label(row.get('filled-points'))}")
    print("HTX HISTORY READ: OK")
    print("No transactions saved or changed")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--history", help="Read executions for one USDT pair, e.g. btcusdt")
    parser.add_argument("--days", type=int, default=45)
    args = parser.parse_args()
    try:
        if args.history:
            show_history(args.history.lower(), args.days)
            return
        balances = spot_balances()
        print("HTX authentication: OK")
        print("Active SPOT accounts: 1")
        print("Network protocol: IPv4")
        print("Nonzero assets:", len(balances))
        print("Asset | Available | Frozen | Total")
        for asset, amounts in sorted(balances.items()):
            available, frozen = amounts["trade"], amounts["frozen"]
            print(f"{asset} | {available:f} | {frozen:f} | {available+frozen:f}")
        print("HTX SPOT BALANCES: OK")
    except HTXError as exc:
        # Only internally authored error messages are exposed.
        raise SystemExit(str(exc)) from None
    except Exception as exc:
        # Never output signed URLs, credentials or raw response payloads.
        raise SystemExit("HTX diagnostic failed: " + type(exc).__name__) from None


if __name__ == "__main__":
    main()
