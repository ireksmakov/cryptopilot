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
ORDER_HISTORY = "/v1/order/history"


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
    if path not in (ACCOUNTS, MATCHES, ORDER_HISTORY) and not re.fullmatch(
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
        allowed = {
            MATCHES: {"symbol", "start-time", "end-time", "size"},
            ORDER_HISTORY: {"start-time", "end-time", "size", "direct"},
        }.get(path, set())
        if set(filters) - allowed:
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
        # Avoid a trailing one-timestamp window (start-time == end-time).
        # Preserve every millisecond while keeping each request below 48 hours.
        if stop == end - 1:
            stop -= 1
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
            # Both child windows must have a positive time interval.
            if hi - lo < 3:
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


def discover_orders(days=2):
    """Discover account-wide orders without a symbol filter; read only."""
    if not 1 <= days <= 2:
        raise HTXError("Account-wide discovery limited to recent 48 hours; use --pairs-preview for older trades")
    accounts = private_get(ACCOUNTS)
    spot = [str(a["id"]) for a in accounts if a.get("type") == "spot"
            and a.get("state") == "working"]
    if len(spot) != 1:
        raise HTXError("Expected exactly one active spot account")
    end = int(time.time() * 1000)
    start = end - days * 86400000
    pending = []
    cursor = start
    while cursor <= end:
        stop = min(cursor + 48 * 3600000 - 1, end)
        pending.append((cursor, stop))
        cursor = stop + 1
    seen = {}
    requests = 0
    while pending:
        lo, hi = pending.pop()
        requests += 1
        if requests > 500:
            raise HTXError("Discovery safety limit reached")
        rows = private_get(ORDER_HISTORY, {
            "start-time": lo, "end-time": hi, "size": 1000, "direct": "next"
        })
        time.sleep(0.35)
        if not isinstance(rows, list) or len(rows) > 1000:
            raise HTXError("Unexpected order history response")
        if len(rows) == 1000:
            if lo == hi:
                raise HTXError("Saturated order history window")
            mid = (lo + hi) // 2
            pending.extend(((lo, mid), (mid + 1, hi)))
            continue
        for row in rows:
            if str(row.get("account-id")) != spot[0]:
                continue
            if not lo <= int(row["created-at"]) <= hi:
                raise HTXError("Order outside requested creation time window")
            oid = str(row["id"])
            if not re.fullmatch(r"[0-9]+", oid):
                raise HTXError("Invalid order identifier")
            if oid in seen and seen[oid] != row:
                raise HTXError("Order changed during scan; retry")
            seen[oid] = row
    return sorted(seen.values(), key=lambda row: (int(row["created-at"]), str(row["id"])))


def show_order_preview(days):
    from state_api import DSN
    import psycopg
    with psycopg.connect(DSN) as conn:
        with conn.cursor() as cur:
            cur.execute("SET TRANSACTION READ ONLY")
            cur.execute("SELECT revision, payload FROM owner_state WHERE id=1")
            revision, state = cur.fetchone()
    if state is None:
        raise HTXError("Portfolio is not initialized")
    existing = {str(t["id"]): t for t in state["tx"] if t["exchange"] == "HTX"
                and t["type"] in ("buy", "sell")}
    rows = discover_orders(days)
    known = new = open_orders = other = 0
    matched = set()
    print("Database revision:", revision)
    print("Requested days:", days)
    print("Spot orders returned:", len(rows))
    print("UTC created | Pair | Side | Order ID | Executed qty | Cash | Status")
    for row in rows:
        qty = Decimal(str(row["field-amount"]))
        cash = Decimal(str(row["field-cash-amount"]))
        if not qty.is_finite() or not cash.is_finite() or min(qty, cash) < 0:
            raise HTXError("Invalid executed order values")
        if qty == 0:
            continue
        oid = str(row["id"])
        symbol = str(row["symbol"])
        side = str(row["type"]).split("-")[0]
        if not re.fullmatch(r"[a-z0-9]{1,80}", symbol) or side not in ("buy", "sell"):
            raise HTXError("Unexpected order symbol or side")
        matched.add(oid)
        if row.get("state") not in ("filled", "partial-canceled"):
            status = "OPEN_OR_UNCONFIRMED"
            open_orders += 1
        elif not symbol.endswith("usdt") or len(symbol) <= 4:
            status = "NON_USDT_REVIEW"
            other += 1
        elif oid in existing:
            t = existing[oid]
            same = (t["asset"] == symbol[:-4].upper() and t["type"] == side
                    and Decimal(str(t["qty"])) == qty
                    and abs(Decimal(str(t["amount"])) - cash) <= Decimal("0.00000001"))
            status = "KNOWN_ID" if same else "KNOWN_ID_MISMATCH"
            known += 1
        else:
            status = "NEW_CANDIDATE"
            new += 1
        date = datetime.fromtimestamp(int(row["created-at"]) / 1000, timezone.utc)
        print(f"{date.isoformat()} | {symbol.upper()} | {side} | {oid} | {qty:f} | {cash:f} | {status}")
    print("Known executed order IDs:", known)
    print("New USDT candidates:", new)
    print("Open or unconfirmed executed orders:", open_orders)
    print("Non-USDT executed orders:", other)
    print("Stored HTX IDs not seen in recent scan (not missing trades):", len(set(existing) - matched))
    print("ORDER DISCOVERY: OK")
    print("No transactions saved or changed")


def show_pairs_preview(days):
    """Read-only backfill for held, configured and previously recorded assets."""
    from state_api import DSN
    from decimal import localcontext
    import psycopg
    with psycopg.connect(DSN) as conn:
        with conn.cursor() as cur:
            cur.execute("SET TRANSACTION READ ONLY")
            cur.execute("SELECT revision, payload FROM owner_state WHERE id=1")
            revision, state = cur.fetchone()
    if state is None:
        raise HTXError("Portfolio is not initialized")
    existing = {str(t["id"]): t for t in state["tx"]
                if t["exchange"] == "HTX" and t["type"] in ("buy", "sell")}
    accounts = private_get(ACCOUNTS)
    spot = [str(a["id"]) for a in accounts if a.get("type") == "spot"
            and a.get("state") == "working"]
    if len(spot) != 1:
        raise HTXError("Expected exactly one active spot account")
    assets = (set(spot_balances()) | set(state["targets"]) |
              {t["asset"] for t in existing.values()}) - {"USDT", "RUB"}
    if not 1 <= days <= 119 or len(assets) > 40:
        raise HTXError("Backfill scope exceeds safety limit")
    print("Database revision:", revision, flush=True)
    print("Requested days:", days, flush=True)
    print("Selected assets:", ", ".join(sorted(assets)), flush=True)
    print("Scope: known assets / USDT only; not complete account history", flush=True)
    known = new = review = executions = 0
    failed = []
    matched = set()
    for asset in sorted(assets, key=lambda a: (a != "BTC", a)):
        try:
            symbol = asset.lower() + "usdt"
            rows = match_history(symbol, days)
            orders = defaultdict(list)
            for row in rows:
                oid = str(row["order-id"])
                if not re.fullmatch(r"[0-9]+", oid):
                    raise HTXError("Invalid order identifier")
                orders[oid].append(row)
            result = []
            with localcontext() as ctx:
                ctx.prec = 70
                for oid, fills in orders.items():
                    detail = private_get("/v1/order/orders/" + oid)
                    time.sleep(0.35)
                    if str(detail.get("id")) != oid or detail.get("symbol") != symbol:
                        raise HTXError("Unexpected order detail")
                    if str(detail.get("account-id")) != spot[0]:
                        continue
                    side = str(detail["type"]).split("-")[0]
                    if side not in ("buy", "sell"):
                        raise HTXError("Invalid side")
                    qty = Decimal(str(detail["field-amount"]))
                    cash = Decimal(str(detail["field-cash-amount"]))
                    filled = sum(Decimal(str(f["filled-amount"])) for f in fills)
                    estimated = sum(Decimal(str(f["filled-amount"])) *
                                    Decimal(str(f["price"])) for f in fills)
                    fee_values = [Decimal(str(f["filled-fees"])) for f in fills]
                    fee_coins = {str(f.get("fee-currency", "")).upper() for f in fills}
                    if not all(x.is_finite() for x in [qty, cash, filled, estimated, *fee_values]):
                        raise HTXError("Invalid numeric field")
                    fee = sum(fee_values)
                    fee_coin = next(iter(fee_coins)) if len(fee_coins) == 1 else ""
                    supported = (detail["state"] in ("filled", "partial-canceled")
                                 and qty > 0 and cash > 0 and qty == filled
                                 and abs(cash - estimated) <= Decimal("0.00000001")
                                 and all(str(f["type"]).split("-")[0] == side for f in fills)
                                 and all(v >= 0 for v in fee_values)
                                 and fee_coin in (asset, "USDT")
                                 and all(not f.get("fee-deduct-currency")
                                         and Decimal(str(f.get("filled-points") or 0)) == 0
                                         for f in fills))
                    t = existing.get(oid)
                    if not supported:
                        status = "REVIEW"
                    elif t is not None:
                        same = (t["asset"] == asset and t["type"] == side
                                and Decimal(str(t["qty"])) == qty
                                and abs(Decimal(str(t["amount"])) - cash) <= Decimal("0.00000001")
                                and Decimal(str(t["fee"])) == fee and t["feeCoin"] == fee_coin)
                        status = "KNOWN_ID" if same else "REVIEW"
                    else:
                        status = "NEW_CANDIDATE"
                    result.append((oid, side, qty, cash, fee, fee_coin, status, len(fills)))
            executions += len(rows)
            print(f"{asset}: {len(rows)} executions, {len(result)} spot orders", flush=True)
            for oid, side, qty, cash, fee, fee_coin, status, count in result:
                if oid in matched:
                    raise HTXError("Order repeated across pairs")
                matched.add(oid)
                known += status == "KNOWN_ID"
                new += status == "NEW_CANDIDATE"
                review += status == "REVIEW"
                print(f"  {oid} | {side} | {qty:f} | {cash:f} USDT | fee {fee:f} {fee_coin or 'mixed'} | {count} fills | {status}", flush=True)
        except Exception as exc:
            failed.append(asset)
            print(f"{asset}: SCAN_FAILED ({type(exc).__name__})", flush=True)
    print("Executions returned:", executions)
    print("Known verified orders:", known)
    print("New candidates:", new)
    print("Orders requiring review:", review)
    print("Stored HTX IDs not seen:", len(set(existing) - matched))
    print("Failed pairs:", ", ".join(failed) or "none")
    print("No transactions saved or changed")
    if failed:
        raise HTXError("Partial scan; do not treat as complete")
    print("SELECTED PAIRS PREVIEW: OK")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--history", help="Read executions for one USDT pair, e.g. btcusdt")
    parser.add_argument("--orders-preview", action="store_true", help="Discover orders across spot pairs without writing")
    parser.add_argument("--pairs-preview", action="store_true", help="Read historical fills for known USDT pairs")
    parser.add_argument("--days", type=int, default=None)
    args = parser.parse_args()
    try:
        if args.pairs_preview:
            show_pairs_preview(45 if args.days is None else args.days)
            return
        if args.orders_preview:
            show_order_preview(2 if args.days is None else args.days)
            return
        if args.history:
            show_history(args.history.lower(), 45 if args.days is None else args.days)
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
