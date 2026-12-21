#!/usr/bin/env python3
"""Deploy only the pinned frontend, with authenticated local HTTPS verification.
No DB, API, Nginx config or service changes. Credentials stay in process memory.
"""
import base64
import getpass
import fcntl
import signal
import hashlib
import http.client
import os
from pathlib import Path
import re
import socket
import ssl
import subprocess
import tempfile
import time
import urllib.request

HOST = "cryptopilot.fizmat-course.com"
COMMIT = "e0a703dedb7a070bcb37d842238ef54b57af49ea"
NEW = "6b2fe165761e836da39ff2778d4df19669201e23"
KNOWN = {NEW, "74d7ae9b5a6c9ffc8fed831588dde12ccef5372a", "34215a560027ab85173de9fb88d1ae5ca4dc05c4", "ad7cfa1e6235bc02b5019fb93a6439214a670849", "1a5005dc87094adc335bca34ca2f2feb40cf5031", "f9afedfdedc3c6005115f2afe574d816d70aa318"}
LIMIT = 2_000_000

def blob(data):
    return hashlib.sha1(b"blob " + str(len(data)).encode() + b"\0" + data).hexdigest()

def require(condition, message):
    if not condition:
        raise RuntimeError(message)

class LocalHTTPS(http.client.HTTPSConnection):
    def connect(self):
        raw = socket.create_connection(("127.0.0.1", 443), timeout=15)
        try:
            self.sock = ssl.create_default_context().wrap_socket(raw, server_hostname=HOST)
        except Exception:
            raw.close()
            raise

def read_page(path, auth):
    conn = LocalHTTPS(HOST, timeout=15)
    try:
        conn.request("GET", path, headers={"Authorization": auth,
                     "Cache-Control": "no-cache", "Accept-Encoding": "identity",
                     "Connection": "close"})
        res = conn.getresponse()
        require(res.status == 200, "Authenticated HTTPS did not return 200: " + str(res.status))
        require("text/html" in (res.getheader("Content-Type") or "").lower(), "Unexpected response type")
        data = res.read(LIMIT+1)
        require(len(data) <= LIMIT, "Unexpected response size")
        cache = res.getheader("Cache-Control") or "NOT SET"
        require("no-cache" in cache.lower() or "no-store" in cache.lower(), "HTML cache revalidation missing")
        print(path.split("?")[0], "HTML BLOB:", blob(data), "CACHE-CONTROL:", cache, flush=True)
        return blob(data)
    finally:
        conn.close()

def atomic_replace(target, data):
    fd, filename = tempfile.mkstemp(prefix=".cryptopilot-ui-", dir=target.parent)
    os.close(fd)
    temp = Path(filename)
    try:
        subprocess.run(["cp", "-a", "--", str(target), str(temp)], check=True)
        with temp.open("wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, target)
    finally:
        if temp.exists():
            temp.unlink()

def interrupted(signum, frame):
    raise RuntimeError("Interrupted")

def check_protected(path):
    conn = LocalHTTPS(HOST, timeout=15)
    try:
        conn.request("GET", path, headers={"Connection": "close"})
        require(conn.getresponse().status == 401, "HTML authentication not protected")
    finally:
        conn.close()

def main():
    require(os.geteuid() == 0 and os.isatty(0), "Run as root in interactive Termius")
    os.umask(0o077)
    lock = open("/root/cryptopilot-frontend-release.lock", "a")
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    signal.signal(signal.SIGHUP, interrupted)
    signal.signal(signal.SIGTERM, interrupted)
    out = Path(tempfile.mkdtemp(prefix="cryptopilot-live-reference-pnl-", dir="/root"))
    print("PRIVATE BACKUP DIRECTORY:", out, flush=True)
    with urllib.request.urlopen("https://raw.githubusercontent.com/ireksmakov/cryptopilot/"
                                + COMMIT + "/index.html", timeout=30) as res:
        new = res.read(LIMIT+1)
    require(len(new) <= LIMIT and blob(new) == NEW, "GitHub source mismatch")
    print("PINNED GITHUB SOURCE: OK", flush=True)
    config = subprocess.run(["nginx", "-T"], capture_output=True, text=True, check=True).stdout
    username = getpass.getpass("Website login (hidden): ")
    require(bool(username) and ":" not in username, "Invalid username")
    password = getpass.getpass("Website password (hidden): ")
    auth = "Basic " + base64.b64encode((username+":"+password).encode()).decode("ascii")
    del password
    for path in ("/", "/index.html"):
        check_protected(path)
    nonce = str(time.time_ns())
    observed = {read_page("/", auth), read_page("/index.html", auth),
                read_page("/index.html?_cpcheck="+nonce, auth)}
    require(len(observed) == 1, "Nginx routes return different HTML; inspect routing")
    old_hash = observed.pop()
    require(old_hash in KNOWN, "Served HTML differs from all known versions; inspect routing")
    candidates = set()
    for match in re.finditer(r'(?m)^\s*root\s+([^;]+);', config):
        root = match.group(1).strip().strip('"').strip("'")
        if not root.startswith("/") or "$" in root:
            continue
        p = Path(root, "index.html")
        if p.is_file() and not p.is_symlink():
            p = p.resolve()
            if p.name == "index.html" and p.stat().st_size <= LIMIT and blob(p.read_bytes()) == old_hash:
                candidates.add(p)
    require(len(candidates) == 1, "Could not uniquely match served HTML to Nginx root")
    target = candidates.pop()
    original = target.read_bytes()
    require(blob(original) == old_hash, "Concurrent file change")
    subprocess.run(["cp", "-a", "--", str(target), str(out/"index.before.html")], check=True)
    require(blob((out/"index.before.html").read_bytes()) == old_hash, "Backup mismatch")
    changed = False
    try:
        if old_hash != NEW:
            require(blob(target.read_bytes()) == old_hash, "Concurrent file change")
            changed = True
            atomic_replace(target, new)
        require(blob(target.read_bytes()) == NEW, "File verification failed")
        for path in ("/", "/index.html", "/index.html?cpv=20261221.15"):
            require(read_page(path, auth) == NEW, "Nginx still serves a different version")
        for path in ("/", "/index.html"):
            check_protected(path)
        subprocess.run(["systemctl", "is-active", "nginx", "cryptopilot-api.service"], check=True)
    except BaseException:
        if changed and blob(target.read_bytes()) == NEW:
            atomic_replace(target, original)
            print("FRONTEND FILE ROLLED BACK; inspect routing/cache before retry")
        raise
    print("FRONTEND RELEASE 20261221.15 SERVED: OK")
    print("NO DATABASE, NGINX CONFIG OR SERVICE RESTART CHANGES")
    print("===== CRYPTOPILOT LIVE REFERENCE PNL VERIFIED =====")

if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        # Never include arbitrary server responses, credentials or URLs in diagnostics.
        if isinstance(exc, RuntimeError):
            print("STOP:", str(exc))
        else:
            print("STOP:", type(exc).__name__)
        raise SystemExit(1)
