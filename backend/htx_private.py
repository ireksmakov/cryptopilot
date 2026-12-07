"""Read-only HTX account diagnostics; credentials are loaded only at runtime."""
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


def private_get(path):
    if path != ACCOUNTS and not re.fullmatch(
        r"/v1/account/accounts/[0-9]+/balance", path
    ):
        raise HTXError("Endpoint not permitted")
    keys = json.loads(KEY_FILE.read_text())
    params = {
        "AccessKeyId": keys["access_key"],
        "SignatureMethod": "HmacSHA256",
        "SignatureVersion": "2",
        "Timestamp": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S"),
    }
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


def main():
    try:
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
