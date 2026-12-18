#!/usr/bin/env python3
"""Read-only authenticated ingress check against the existing production API.
Connect only to local Nginx with certificate validation and correct TLS SNI.
Owner credentials are entered locally, never printed, persisted or put in argv.
"""
import base64
import getpass
import http.client
import json
import socket
import ssl
import sys
import warnings

HOST = "cryptopilot.fizmat-course.com"
LIST = "/api/plans?limit=1&offset=0"
MISSING = "/api/plans/ffffffff-0000-4000-8000-000000067472"
FAKE = "synthetic-invalid-token-" + "0" * 64

def require(ok, message):
    if not ok:
        raise SystemExit("STOP: " + message)

def request(path, auth=None, spoof=False):
    conn = http.client.HTTPSConnection(HOST, timeout=10,
                                       context=ssl.create_default_context())
    try:
        # Force the connection to local Nginx, while preserving TLS SNI and
        # normal hostname/certificate verification. Never follow redirects.
        with socket.create_connection(("127.0.0.1", 443), timeout=10) as raw:
            with ssl.create_default_context().wrap_socket(raw, server_hostname=HOST) as tls:
                conn.sock = tls
                headers = {"Accept": "application/json", "Cache-Control": "no-cache"}
                if auth is not None:
                    headers["Authorization"] = auth
                if spoof:
                    headers["x-cryptopilot-proxy"] = FAKE
                conn.request("GET", path, headers=headers)
                response = conn.getresponse()
                body = response.read(2_000_001)
                require(len(body) <= 2_000_000, "Unexpected response size")
                return response.status, response.getheader("WWW-Authenticate", ""), response.getheader("Cache-Control", ""), body
    finally:
        conn.close()

def validate_list(result):
    status, _, cache, body = result
    require(status == 200, "Authorized plan list returned HTTP " + str(status))
    require("no-store" in [s.strip().lower() for s in cache.split(",")], "Missing no-store")
    try:
        data = json.loads(body)
    except (ValueError, UnicodeError):
        raise SystemExit("STOP: Expected JSON response")
    require(isinstance(data, dict) and isinstance(data.get("plans"), list)
            and len(data["plans"]) <= 1 and type(data.get("has_more")) is bool,
            "Unexpected plan list contract")

def validate_missing(result):
    status, _, _, body = result
    require(status == 404, "Missing plan returned HTTP " + str(status))
    try:
        data = json.loads(body)
    except (ValueError, UnicodeError):
        raise SystemExit("STOP: Expected Backend JSON error")
    require(isinstance(data, dict) and data.get("detail") == "Plan not found",
            "404 was not the expected Backend response")

def main():
    status, challenge, _, _ = request(LIST)
    require(status == 401 and challenge.lower().startswith("basic"),
            "Expected HTTP Basic authentication challenge")
    require(request(LIST, spoof=True)[0] in (401, 403),
            "Unauthenticated spoof request accepted")
    print("01 BASIC AUTH CHALLENGE AND UNAUTHENTICATED SPOOF: OK", flush=True)

    require(sys.stdin.isatty(), "Interactive Termius terminal required")
    print("Enter the existing website login and password locally.", flush=True)
    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)
        username = getpass.getpass("Website login (hidden): ")
        password = getpass.getpass("Website password (hidden): ")
    require(bool(username) and bool(password) and ":" not in username,
            "Invalid or empty local credentials")
    auth = "Basic " + base64.b64encode((username + ":" + password).encode("utf-8")).decode("ascii")
    del username, password
    try:
        validate_list(request(LIST, auth=auth))
        print("02 AUTHENTICATED PLAN LIST AND NO-STORE: OK")
        validate_list(request(LIST, auth=auth, spoof=True))
        print("03 AUTHENTICATED REQUEST WITH INVALID CLIENT PROXY HEADER: OK")
        validate_missing(request(MISSING, auth=auth))
        validate_missing(request(MISSING, auth=auth, spoof=True))
        print("04 AUTHENTICATED DETAIL ROUTE AND HEADER SPOOF HANDLING: OK")
    finally:
        del auth
    print("Credentials and response bodies were not logged by this script.")
    print("Existing API only; new history deployment and external firewall not tested.")
    print("===== 67.4.6.7.2 AUTHENTICATED NGINX PREFLIGHT PASSED =====")

if __name__ == "__main__":
    try:
        main()
    except (OSError, http.client.HTTPException, getpass.GetPassWarning) as exc:
        raise SystemExit("STOP: Local transport or terminal error (" + type(exc).__name__ + ")")
