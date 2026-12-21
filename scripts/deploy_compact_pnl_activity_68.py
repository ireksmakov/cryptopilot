#!/usr/bin/env python3
"""Deploy pinned frontend and isolated public trade-count timer.
No DB, existing API, Nginx config or existing service restarts.
Credentials stay in process memory.
"""
import base64
import getpass
import fcntl
import signal
import hashlib
import json
import pwd
import shutil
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
COMMIT = "839f190d9762742955143a861dfa22e7417c3e3a"
NEW = "5cef2427e4aa573f7de4419a3b3d8f0148fc98b6"
KNOWN = {NEW, "6b2fe165761e836da39ff2778d4df19669201e23"}
COLLECTOR_COMMIT = "fdbee9f8b191851debfcd7a6734a8985ac4f59f6"
COLLECTOR_BLOB = "2c517c8a4218ab763f00a8c6259138f0e70f7b63"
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

ACTIVITY_USER = "cryptopilot-activity"
ACTIVITY_SERVICE = "cryptopilot-activity.service"
ACTIVITY_TIMER = "cryptopilot-activity.timer"
ACTIVITY_PATH = "/cp-market-activity-v1/spot.json"

def read_activity(auth):
    check_protected(ACTIVITY_PATH)
    conn = LocalHTTPS(HOST, timeout=15)
    try:
        conn.request("GET", ACTIVITY_PATH + "?check=" + str(time.time_ns()),
                     headers={"Authorization": auth, "Cache-Control": "no-cache",
                              "Accept-Encoding": "identity", "Connection": "close"})
        res = conn.getresponse()
        require(res.status == 200 and "application/json" in
                (res.getheader("Content-Type") or "").lower(),
                "Activity JSON is not served by the authenticated site")
        raw = res.read(LIMIT+1)
        require(len(raw) <= LIMIT, "Activity response too large")
        d = json.loads(raw)
        now = int(time.time()*1000)
        require(d.get("version") == 1 and d.get("exchange") == "HTX" and
                type(d.get("observed_ms")) is int and
                now-120000 <= d["observed_ms"] <= now+30000 and
                isinstance(d.get("counts"), dict) and bool(d["counts"]) and
                all(re.fullmatch(r"[A-Z0-9]{1,40}", a) and a not in ("USDT","RUB") and
                    type(n) is int and 0 <= n <= 9007199254740991
                    for a,n in d["counts"].items()),
                "Activity snapshot invalid or stale")
        print("PUBLIC HTX COUNTS:", len(d["counts"]), "symbols", flush=True)
        for a in ("BTC", "ZRO", "GRAM"):
            print(a, "TRADES 24H:", d["counts"].get(a, "UNKNOWN"), flush=True)
    finally:
        conn.close()

def path_exists(p):
    return p.exists() or p.is_symlink()

def exclusive_write(p, data, mode=0o644):
    fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, mode)
    with os.fdopen(fd, "wb") as stream:
        os.fchmod(stream.fileno(), mode)
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())

class ActivityInstall:
    def __init__(self, target, out):
        self.directory = target.parent / "cp-market-activity-v1"
        require(bool(re.fullmatch(r"/[A-Za-z0-9_./-]+", str(self.directory))) and
                not str(self.directory).startswith(("/root/", "/home/", "/tmp/", "/run/")),
                "Unsupported web root for isolated collector")
        self.script = Path("/usr/local/lib/cryptopilot-trade-activity.py")
        self.service = Path("/etc/systemd/system", ACTIVITY_SERVICE)
        self.timer = Path("/etc/systemd/system", ACTIVITY_TIMER)
        with urllib.request.urlopen("https://raw.githubusercontent.com/ireksmakov/cryptopilot/"
                                    + COLLECTOR_COMMIT + "/scripts/htx_trade_activity_68.py", timeout=30) as res:
            code = res.read(LIMIT+1)
        require(len(code) <= LIMIT and blob(code) == COLLECTOR_BLOB, "Collector source mismatch")
        test_copy = out / "activity.verified.py"
        exclusive_write(test_copy, code, 0o600)
        subprocess.run(["/usr/bin/python3", "-I", "-B", str(test_copy), "--self-test"], check=True)
        service = ("""[Unit]
Description=CRYPTOPILOT public HTX trade activity (no private account data)
After=network-online.target
Wants=network-online.target

[Service]
Type=oneshot
User=cryptopilot-activity
Group=cryptopilot-activity
ExecStart=/usr/bin/python3 -I -B """ + str(self.script) + " " + str(self.directory / "spot.json") + """
TimeoutStartSec=30s
NoNewPrivileges=yes
ProtectSystem=strict
ProtectHome=yes
PrivateTmp=yes
PrivateDevices=yes
RestrictSUIDSGID=yes
CapabilityBoundingSet=
RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6
ReadWritePaths=""" + str(self.directory) + """
UMask=0022
""").encode()
        timer = b"""[Unit]
Description=Refresh public HTX trade counts every minute

[Timer]
OnBootSec=15s
OnUnitActiveSec=60s
AccuracySec=1s
Unit=cryptopilot-activity.service

[Install]
WantedBy=timers.target
"""
        self.files = {self.script: code, self.service: service, self.timer: timer}
        self.created_files = []
        self.created_user = False
        self.created_dir = False
        self.fresh = False
        try:
            self.account = pwd.getpwnam(ACTIVITY_USER)
        except KeyError:
            self.account = None
        existing = [path_exists(p) for p in (self.directory, *self.files)]
        if any(existing) or self.account is not None:
            require(all(existing) and self.account is not None,
                    "Partial previous collector installation; inspect before retry")
            require(self.account.pw_uid != 0 and
                    self.directory.is_dir() and not self.directory.is_symlink() and
                    self.directory.stat().st_uid == self.account.pw_uid and
                    self.directory.stat().st_gid == self.account.pw_gid and
                    self.directory.stat().st_mode & 0o777 == 0o755,
                    "Existing collector directory is unexpected")
            require(all(p.is_file() and not p.is_symlink() and p.stat().st_uid == 0 and
                        p.stat().st_mode & 0o022 == 0 and p.read_bytes() == value
                        for p,value in self.files.items()), "Existing collector files differ")
        else:
            self.fresh = True
            for unit in (ACTIVITY_SERVICE, ACTIVITY_TIMER):
                q = subprocess.run(["systemctl", "cat", unit], capture_output=True)
                require(q.returncode != 0, "Unexpected existing systemd unit")

    def install(self, auth):
        if self.fresh:
            subprocess.run(["useradd", "--system", "--user-group", "--no-create-home",
                            "--home-dir", "/nonexistent", "--shell", "/usr/sbin/nologin",
                            ACTIVITY_USER], check=True)
            self.created_user = True
            self.account = pwd.getpwnam(ACTIVITY_USER)
            require(self.account.pw_uid != 0 and self.account.pw_gid != 0, "Unsafe service identity")
            self.directory.mkdir(mode=0o755)
            self.created_dir = True
            os.chown(self.directory, self.account.pw_uid, self.account.pw_gid)
            os.chmod(self.directory, 0o755)
            for p,value in self.files.items():
                exclusive_write(p, value)
                self.created_files.append(p)
            subprocess.run(["systemctl", "daemon-reload"], check=True)
        subprocess.run(["systemctl", "start", ACTIVITY_SERVICE], check=True)
        read_activity(auth)
        subprocess.run(["systemctl", "enable", "--now", ACTIVITY_TIMER], check=True)
        subprocess.run(["systemctl", "is-active", "--quiet", ACTIVITY_TIMER], check=True)
        print("TRADE ACTIVITY TIMER VERIFIED", flush=True)

    def rollback(self):
        if not self.fresh:
            return
        if self.created_files:
            subprocess.run(["systemctl", "disable", "--now", ACTIVITY_TIMER], check=False)
            subprocess.run(["systemctl", "stop", ACTIVITY_SERVICE], check=False)
        for p in reversed(self.created_files):
            if p.is_file() and not p.is_symlink() and p.read_bytes() == self.files[p]:
                p.unlink()
        if self.created_files:
            subprocess.run(["systemctl", "daemon-reload"], check=False)
        if self.created_dir and self.directory.is_dir() and not self.directory.is_symlink():
            shutil.rmtree(self.directory)
        if self.created_user:
            subprocess.run(["userdel", ACTIVITY_USER], check=False)
        print("NEW TRADE ACTIVITY COLLECTOR ROLLED BACK", flush=True)

def main():
    require(os.geteuid() == 0 and os.isatty(0), "Run as root in interactive Termius")
    os.umask(0o077)
    lock = open("/root/cryptopilot-frontend-release.lock", "a")
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    signal.signal(signal.SIGHUP, interrupted)
    signal.signal(signal.SIGTERM, interrupted)
    out = Path(tempfile.mkdtemp(prefix="cryptopilot-compact-pnl-", dir="/root"))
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
    activity = ActivityInstall(target, out)
    changed = False
    try:
        activity.install(auth)
        if old_hash != NEW:
            require(blob(target.read_bytes()) == old_hash, "Concurrent file change")
            changed = True
            atomic_replace(target, new)
        require(blob(target.read_bytes()) == NEW, "File verification failed")
        for path in ("/", "/index.html", "/index.html?cpv=20261221.16"):
            require(read_page(path, auth) == NEW, "Nginx still serves a different version")
        for path in ("/", "/index.html"):
            check_protected(path)
        subprocess.run(["systemctl", "is-active", "nginx", "cryptopilot-api.service", "cryptopilot-market.service", ACTIVITY_TIMER], check=True)
        read_activity(auth)
    except BaseException:
        try:
            if changed and blob(target.read_bytes()) == NEW:
                atomic_replace(target, original)
                print("FRONTEND FILE ROLLED BACK; inspect routing/cache before retry")
        finally:
            activity.rollback()
        raise
    print("FRONTEND RELEASE 20261221.16 SERVED: OK")
    print("NO DATABASE, NGINX CONFIG OR EXISTING SERVICE RESTART CHANGES")
    print("ISOLATED PUBLIC TRADE ACTIVITY TIMER: ACTIVE")
    print("===== CRYPTOPILOT COMPACT PNL AND TRADE ACTIVITY VERIFIED =====")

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
