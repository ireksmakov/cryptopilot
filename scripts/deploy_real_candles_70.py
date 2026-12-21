#!/usr/bin/env python3
"""Deploy validated real HTX candle chart and read-only API; automatic rollback.
No database, Nginx configuration or trading changes. Controlled API restart.
"""
import base64
import getpass
import fcntl
import signal
import hashlib
import json
import math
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
COMMIT = "b88c1977e6fac2adecf500afb47dd31fd0032072"
NEW = "f94841616048e97e188c8c0634248428831a14e1"
KNOWN = {NEW, "ea5aef532ee1ff26fc4f1adb85f4a3a8871454c0"}
LIMIT = 2_000_000
BACKEND = Path("/opt/cryptopilot/source/backend")
API = "cryptopilot-api.service"
MAIN_OLD = "173b2568e08b25b29c6d76edb8d242f6c29eec09"
MAIN_NEW = "ec93478e9853ac5c593cb99eb95bbf7040102664"
MODULE_NEW = "1bd20b37e13b15d9e8cb3f61dfb1a65f95294cf0"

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

def download(commit,path,expected):
    with urllib.request.urlopen("https://raw.githubusercontent.com/ireksmakov/cryptopilot/"
                                +commit+"/"+path,timeout=30) as res:
        data=res.read(LIMIT+1)
    require(len(data)<=LIMIT and blob(data)==expected,"Pinned backend source mismatch")
    return data

def api_json(path,auth):
    check_protected(path)
    conn=LocalHTTPS(HOST,timeout=45)
    try:
        conn.request("GET",path,headers={"Authorization":auth,"Cache-Control":"no-cache","Connection":"close"})
        res=conn.getresponse()
        require(res.status==200,"Authenticated API status "+str(res.status))
        require("application/json" in (res.getheader("Content-Type") or "").lower(),"API content type mismatch")
        require("no-store" in (res.getheader("Cache-Control") or "").lower(),"Private API cache policy missing")
        raw=res.read(LIMIT+1)
        require(len(raw)<=LIMIT,"API response too large")
        d=json.loads(raw)
        require(isinstance(d,dict),"API response invalid")
        return d
    finally:
        conn.close()

def check_market(auth):
    m=api_json("/api/market",auth)
    require(isinstance(m.get("quotes"),dict) and bool(m["quotes"]),"Existing market endpoint invalid")
    b=api_json("/api/market?balances=true",auth)
    require(b.get("exchange")=="HTX" and b.get("account")=="spot" and
            isinstance(b.get("balances"),dict),"Existing balance endpoint invalid")
    print("EXISTING MARKET AND BALANCE: OK",flush=True)

def restart_api():
    subprocess.run(["systemctl","restart",API],check=True)
    subprocess.run(["systemctl","is-active","--quiet",API],check=True)
    time.sleep(2)

def check_candles(auth):
    for asset, days, step in (("BTC",1,900),("GRAM",7,14400),("GRAM",30,86400)):
        d=api_json("/api/market?candle_asset="+asset+"&days="+str(days),auth)
        require(d.get("exchange")=="HTX" and d.get("asset")==asset and
                d.get("days")==days and d.get("interval_seconds")==step,"Wrong candle metadata")
        now=time.time()
        require(type(d.get("observed_at")) is int and now-60<d["observed_at"]<=now+5,"Stale candle response")
        rows=d.get("candles")
        require(isinstance(rows,list) and 0<len(rows)<=100,"Missing candles")
        last=-1
        fx_count=0
        for c in rows:
            t=c["time"]
            require(type(t) is int and last<t<=now+5 and t+step>now-days*86400,"Invalid candle time")
            last=t
            o,h,l,close=(c[k] for k in ("open","high","low","close"))
            require(all(isinstance(v,(int,float)) and math.isfinite(v) and v>0 for v in (o,h,l,close)) and
                    l<=min(o,close)<=max(o,close)<=h,"Invalid OHLC")
            if c["fx"] is not None:
                rate=float(c["fx"])
                require(math.isfinite(rate) and rate>0,"Invalid FX")
                fx_count+=1
        require(fx_count>0,"No historical RUB rates")
        print("HTX",asset,days,"DAYS:",len(rows),"REAL OHLC; RUB FX:",fx_count,flush=True)
    print("AUTHENTICATED OHLC API VERIFIED",flush=True)

class BackendInstall:
    def __init__(self,out,auth):
        require(subprocess.check_output(["systemctl","show",API,"-p","WorkingDirectory","--value","--no-pager"],text=True).strip()==str(BACKEND),"Unexpected API working directory")
        self.main=BACKEND/"main.py"
        self.module=BACKEND/"htx_candles.py"
        require(self.main.is_file() and not self.main.is_symlink() and self.main.stat().st_size<=LIMIT,"Unexpected backend file")
        self.original=self.main.read_bytes()
        self.old=blob(self.original)
        require(self.old in (MAIN_OLD,MAIN_NEW),"Backend main.py differs from verified baseline")
        self.new=download("de178e50ca5061d2c8e6aed4e89f7e1bf6029862","backend/main.py",MAIN_NEW)
        self.code=download("bafde23a38760f2e8a56bea0fc0f5266d9f09db7","backend/htx_candles.py",MODULE_NEW)
        compile(self.new,str(self.main),"exec")
        compile(self.code,str(self.module),"exec")
        (out/"main.before.py").write_bytes(self.original)
        (out/"htx_candles.verified.py").write_bytes(self.code)
        self.created=False
        self.changed=False
        self.restart_attempted=False
        if self.module.exists() or self.module.is_symlink():
            require(self.module.is_file() and not self.module.is_symlink() and self.module.read_bytes()==self.code and self.old==MAIN_NEW,"Unexpected preexisting candle module")
        else:
            require(self.old==MAIN_OLD,"New backend missing candle module")
        subprocess.run(["/usr/bin/python3","-I","-B",str(out/"htx_candles.verified.py")],check=True)
        check_market(auth)
        print("BACKEND PREFLIGHT AND BACKUP: OK",flush=True)

    def install(self,auth):
        if self.old==MAIN_OLD:
            require(blob(self.main.read_bytes())==MAIN_OLD,"Concurrent backend change")
            st=self.main.stat()
            fd=os.open(self.module,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o600)
            self.created=True
            with os.fdopen(fd,"wb") as stream:
                os.fchown(stream.fileno(),st.st_uid,st.st_gid)
                os.fchmod(stream.fileno(),st.st_mode&0o666)
                stream.write(self.code)
                stream.flush()
                os.fsync(stream.fileno())
            require(blob(self.module.read_bytes())==MODULE_NEW,"Module verification failed")
            self.changed=True
            atomic_replace(self.main,self.new)
            require(blob(self.main.read_bytes())==MAIN_NEW,"Backend verification failed")
            self.restart_attempted=True
            restart_api()
        check_market(auth)
        check_candles(auth)

    def rollback(self):
        if self.changed:
            require(blob(self.main.read_bytes()) in (MAIN_NEW,MAIN_OLD),"Concurrent backend change; manual rollback required")
            if blob(self.main.read_bytes())==MAIN_NEW:
                atomic_replace(self.main,self.original)
        if self.created and self.module.is_file() and not self.module.is_symlink():
            self.module.unlink()
        if self.restart_attempted:
            restart_api()
        if self.changed or self.created:
            print("BACKEND ROLLED BACK",flush=True)

def main():
    require(os.geteuid() == 0 and os.isatty(0), "Run as root in interactive Termius")
    os.umask(0o077)
    lock = open("/root/cryptopilot-frontend-release.lock", "a")
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    signal.signal(signal.SIGHUP, interrupted)
    signal.signal(signal.SIGTERM, interrupted)
    out = Path(tempfile.mkdtemp(prefix="cryptopilot-real-candles-", dir="/root"))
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
    backend = BackendInstall(out,auth)
    changed = False
    try:
        backend.install(auth)
        if old_hash != NEW:
            require(blob(target.read_bytes()) == old_hash, "Concurrent file change")
            changed = True
            atomic_replace(target, new)
        require(blob(target.read_bytes()) == NEW, "File verification failed")
        for path in ("/", "/index.html", "/index.html?cpv=20261222.1"):
            require(read_page(path, auth) == NEW, "Nginx still serves a different version")
        for path in ("/", "/index.html"):
            check_protected(path)
        subprocess.run(["systemctl", "is-active", "nginx", "cryptopilot-api.service", "cryptopilot-market.service", "cryptopilot-activity.timer"], check=True)
    except BaseException:
        try:
            if changed and blob(target.read_bytes()) == NEW:
                atomic_replace(target, original)
                print("FRONTEND FILE ROLLED BACK; inspect routing/cache before retry")
        finally:
            backend.rollback()
        raise
    print("FRONTEND RELEASE 20261222.1 SERVED: OK")
    print("NO DATABASE OR NGINX CONFIG CHANGES; ONLY API RESTART IF REQUIRED")
    print("===== CRYPTOPILOT REAL HTX CANDLES VERIFIED =====")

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
