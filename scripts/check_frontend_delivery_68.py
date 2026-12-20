#!/usr/bin/env python3
"""Read-only authenticated HTML delivery check. No credentials or HTML logged."""
import base64
import getpass
import hashlib
import http.client
import re
import socket
import ssl
import time

HOST = "cryptopilot.fizmat-course.com"
EXPECTED = "b4465d51627f32d2fbc3570ae1c839eb5b476e13"
LIMIT = 2_000_000

class LocalHTTPS(http.client.HTTPSConnection):
    def connect(self):
        raw = socket.create_connection(("127.0.0.1", 443), timeout=12)
        try:
            self.sock = ssl.create_default_context().wrap_socket(raw, server_hostname=HOST)
        except Exception:
            raw.close()
            raise

def check(label, cls, path, auth):
    conn = cls(HOST, timeout=12)
    try:
        conn.request("GET", path, headers={"Authorization": auth, "Accept-Encoding": "identity", "Connection": "close"})
        res = conn.getresponse()
        print(label, "HTTP:", res.status, flush=True)
        for header in ("Cache-Control", "Age", "Expires", "ETag", "Last-Modified"):
            value = res.getheader(header)
            if value:
                print(" ", header + ":", value[:180])
        if res.status != 200 or "text/html" not in (res.getheader("Content-Type") or "").lower():
            return False
        data = res.read(LIMIT+1)
        if len(data) > LIMIT:
            print("  RESPONSE TOO LARGE")
            return False
        sha = hashlib.sha1(b"blob " + str(len(data)).encode() + b"\0" + data).hexdigest()
        version = re.search(rb'<meta name="cryptopilot-release" content="([0-9.]+)">', data)
        print("  HTML BLOB:", sha)
        print("  RELEASE:", version.group(1).decode() if version else "OLD / NO MARKER")
        print("  EXPECTED HTML:", "OK" if sha == EXPECTED else "DIFFERENT")
        return sha == EXPECTED
    except Exception as exc:
        print(label, "ERROR:", type(exc).__name__)
        return False
    finally:
        conn.close()

def main():
    login = input("Website login: ")
    if not login or ":" in login:
        raise SystemExit("STOP: invalid login")
    password = getpass.getpass("Website password (hidden): ")
    auth = "Basic " + base64.b64encode((login + ":" + password).encode()).decode("ascii")
    del password
    nonce = str(time.time_ns())
    results = []
    for label, cls in (("LOCAL NGINX", LocalHTTPS), ("PUBLIC DNS FROM VPS", http.client.HTTPSConnection)):
        for path in ("/", "/index.html", "/index.html?_cpcheck="+nonce):
            results.append(check(label+" "+path.split("?")[0]+(" (fresh URL)" if "?" in path else ""), cls, path, auth))
    print("ALL SIX HTML RESPONSES:", "MATCH" if all(results) else "REVIEW REQUIRED")
    print("No files, services or database changed. Public check originates on VPS, not phone.")
    print("===== FRONTEND DELIVERY CHECK COMPLETED =====")

if __name__ == "__main__":
    main()
