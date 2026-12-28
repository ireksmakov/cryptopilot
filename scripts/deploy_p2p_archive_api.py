#!/usr/bin/env python3
"""Deploy pinned archive-only P2P read API with isolated preflight and rollback."""
import hashlib
import base64
import fcntl
import getpass
import http.client
import json
import shutil
import signal
import socket
import ssl
import time
import os
import pwd
import re
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT=Path("/opt/cryptopilot/source/backend")
SOURCE=Path("/root/cryptopilot-p2p-stage-sbtje1k9/purchases.json")
SHA="e23bd3df19a44906824ebc069dabeda705fa69e2806685d445cf309bd0907a79"
MODULE_COMMIT="4a39ca4ee9956b0e02620282d3ad411d4cfbcec2"
MAIN_COMMIT="b55c009df647e34a39acbd1dfc952fbfb119b60a"
MAIN_NEW="c3726cb38512587ce6f0b54c601f6564b80ec190"
MODULE_NEW="b11f761a96d167d64bb3f7aa75ad660d7252b11c"
HOST="cryptopilot.fizmat-course.com"
SERVICE="cryptopilot-api.service"
DATA=Path("/var/lib/cryptopilot-p2p")
PINNED={
    "main.py":"ec93478e9853ac5c593cb99eb95bbf7040102664",
    "state_api.py":"cb986b004d94a3b9df9627d2b1477d8a23af934c",
    "planning_api.py":"b4bb9c29df6e068e1de2db0060e77263944d42db",
    "htx_private.py":"d83b242ad1d40834a28959d1f38e1433a496e2cc",
    "htx_valuation.py":"b6fb66cb6d68da45eba6f0de80710342ed8aed58",
    "htx_candles.py":"1bd20b37e13b15d9e8cb3f61dfb1a65f95294cf0",
}

def require(ok, label):
    if not ok:
        raise RuntimeError(label)

def blob(raw):
    return hashlib.sha1(f"blob {len(raw)}\0".encode()+raw).hexdigest()

def child(folder, parent_net):
    import asyncio
    import json
    from decimal import Decimal
    import psycopg
    require(os.readlink("/proc/self/ns/net")!=parent_net,"Network isolation")
    require(os.geteuid()==pwd.getpwnam("cryptopilot").pw_uid,"Application identity")
    def blocked(*args,**kwargs):
        raise RuntimeError("Database or exchange call blocked")
    psycopg.connect=blocked
    psycopg.Connection.connect=blocked
    sys.path[:0]=[str(folder),str(ROOT)]
    import main
    import state_api
    import p2p_api
    require(Path(main.__file__).resolve()==folder/"main.py","Main origin")
    require(Path(state_api.__file__).resolve()==ROOT/"state_api.py","State origin")
    require(Path(p2p_api.__file__).resolve()==folder/"p2p_api.py","P2P origin")
    token="isolated-p2p-fixture-"+"x"*40
    class FixtureToken:
        def read_text(self):
            return token
    state_api.TOKEN=FixtureToken()
    main.spot_balances=blocked
    main.official_htx_valuation=blocked
    main.htx_candle_snapshot=blocked
    from functools import partial
    main.p2p_purchase_snapshot=partial(p2p_api.read_snapshot,path=folder/"purchases.json")
    require(sum(getattr(r,"path",None)=="/market" for r in main.app.routes)==1,"Market route collision")
    async def request(path,method="GET",supplied=None):
        headers=[(b"host",b"isolated.test")]
        if supplied is not None:
            headers.append((b"x-cryptopilot-proxy",supplied.encode()))
        path,_,query=path.partition("?")
        scope={"type":"http","asgi":{"version":"3.0","spec_version":"2.3"},
               "http_version":"1.1","method":method,"scheme":"https","path":path,
               "raw_path":path.encode(),"query_string":query.encode(),"root_path":"","headers":headers,
               "client":("127.0.0.1",12345),"server":("isolated.test",443)}
        sent=False
        messages=[]
        async def receive():
            nonlocal sent
            if not sent:
                sent=True
                return {"type":"http.request","body":b"","more_body":False}
            return {"type":"http.disconnect"}
        async def send(message):
            messages.append(message)
        await main.app(scope,receive,send)
        starts=[m for m in messages if m["type"]=="http.response.start"]
        require(len(starts)==1,"Response count")
        raw=b"".join(m.get("body",b"") for m in messages if m["type"]=="http.response.body")
        return starts[0]["status"],dict(starts[0]["headers"]),json.loads(raw)
    async def checks():
        url="/market?p2p=true"
        require((await request(url))[0]==403,"Missing auth")
        require((await request(url,supplied="wrong"))[0]==403,"Wrong auth")
        for path in ("/state","/market","/plans"):
            require((await request(path))[0]==403,"Existing route auth")
        print("P2P AND EXISTING ROUTE AUTH: OK",flush=True)
        status,headers,data=await request(url,supplied=token)
        require(status==200 and headers.get(b"cache-control")==b"no-store","Response status or cache")
        require(data==p2p_api.read_snapshot(folder/"purchases.json",SHA),"Snapshot response mismatch")
        t=data["summary"]
        require(t["purchase_count"]==37 and Decimal(t["paid_rub"])==52655 and
                Decimal(t["order_quantity_usdt"])==Decimal("543.547449") and
                Decimal(t["weighted_order_price_rub"])==Decimal("96.872867") and
                t["reported_zero_fee_count"]==37,"Historical totals")
        require(len(data["orders"])==37 and all("order_id" not in r for r in data["orders"]),"Private data exposure")
        require(data["sync_status"]=="archive_only" and data["net_receipt_verified"] is False,"Source metadata")
        print("REAL SNAPSHOT THROUGH MAIN ASGI: 37 / 37 OK",flush=True)
        print("TOTALS / PRIVATE FIELDS / NO-STORE: OK",flush=True)
        for query in ("balances=true","review=true","openings=true","valuation=true","history_asset=BTC","candle_asset=BTC"):
            require((await request(url+"&"+query,supplied=token))[0]==422,"Conflicting market operation")
        print("P2P CONFLICTING MARKET OPERATIONS: 6 / 6 REJECTED",flush=True)
        for method in ("POST","PUT","DELETE","PATCH"):
            require((await request(url,method,token))[0]==405,"Mutation method")
        print("P2P MUTATION METHODS: 4 / 4 REJECTED",flush=True)
        try:
            main.p2p_purchase_snapshot=partial(p2p_api.read_snapshot,path=folder/"missing.json")
            require((await request(url,supplied=token))[0]==503,"Missing snapshot")
        finally:
            main.p2p_purchase_snapshot=partial(p2p_api.read_snapshot,path=folder/"purchases.json")
        print("MISSING SNAPSHOT FAILS CLOSED: OK",flush=True)
    asyncio.run(checks())

class LocalHTTPS(http.client.HTTPSConnection):
    def connect(self):
        raw=socket.create_connection(("127.0.0.1",443),timeout=10)
        try:
            self.sock=ssl.create_default_context().wrap_socket(raw,server_hostname=HOST)
        except BaseException:
            raw.close()
            raise

def https(path,auth=None):
    conn=LocalHTTPS(HOST,timeout=10)
    try:
        headers={"Connection":"close","Cache-Control":"no-cache","Accept-Encoding":"identity"}
        if auth is not None:
            headers["Authorization"]=auth
        conn.request("GET",path,headers=headers)
        res=conn.getresponse()
        raw=res.read(2_000_001)
        require(len(raw)<=2_000_000,"HTTPS response too large")
        return res.status,res.getheader("Cache-Control") or "",res.getheader("Content-Type") or "",raw
    finally:
        conn.close()

def baseline(auth):
    for path in ("/api/state","/api/market?review=true"):
        require(https(path)[0]==401,"HTTPS authentication baseline")
        status,cache,typ,raw=https(path,auth)
        require(status==200 and "application/json" in typ.lower(),"Existing API response")
        data=json.loads(raw)
        if path=="/api/state":
            require(isinstance(data.get("revision"),int) and isinstance(data.get("state"),dict),"State response")
        else:
            require(data.get("format")=="cryptopilot.htx.portfolio-review.v1","Review response")
    print("EXISTING AUTHENTICATED STATE / REVIEW API: OK",flush=True)

def download(commit,name,digest):
    raw=subprocess.check_output(["curl","-fsSL","--max-time","30",
        f"https://raw.githubusercontent.com/ireksmakov/cryptopilot/{commit}/backend/{name}"])
    require(blob(raw)==digest,"Pinned download hash "+name)
    compile(raw,name,"exec")
    return raw

def install_file(target,raw,uid,gid,mode):
    fd,name=tempfile.mkstemp(prefix=".cp-p2p-",dir=target.parent)
    try:
        with os.fdopen(fd,"wb") as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        os.chown(name,uid,gid)
        os.chmod(name,mode)
        os.replace(name,target)
    finally:
        if os.path.exists(name):
            os.unlink(name)

def restart():
    subprocess.run(["systemctl","restart",SERVICE],check=True,timeout=40)
    for _ in range(20):
        try:
            conn=http.client.HTTPConnection("127.0.0.1",8767,timeout=2)
            try:
                conn.request("GET","/health")
                res=conn.getresponse()
                if res.status==200 and json.loads(res.read(10000)).get("status")=="ok":
                    print("LOCAL API HEALTH: OK",flush=True)
                    return
            finally:
                conn.close()
        except (OSError,ValueError,http.client.HTTPException):
            pass
        time.sleep(1)
    raise RuntimeError("API health check failed")

def interrupted(signum,frame):
    raise RuntimeError("Interrupted")

def main():
    require(os.geteuid()==0 and os.isatty(0),"Root interactive terminal required")
    os.umask(0o077)
    lock=open("/root/cryptopilot-p2p-api-release.lock","a")
    fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
    signal.signal(signal.SIGHUP,interrupted)
    signal.signal(signal.SIGTERM,interrupted)
    for name,digest in PINNED.items():
        require(blob((ROOT/name).read_bytes())==digest,"Source hash mismatch "+name)
    target=ROOT/"main.py"
    module_target=ROOT/"p2p_api.py"
    require(not target.is_symlink() and not os.path.lexists(module_target) and not os.path.lexists(DATA),
            "Unexpected existing target; inspect before retry")
    original=target.read_bytes()
    st=target.stat()
    print("LIVE BACKEND SOURCE HASHES: 6 / 6 OK",flush=True)
    raw=SOURCE.read_bytes()
    require(hashlib.sha256(raw).hexdigest()==SHA,"Snapshot SHA256")
    module=download(MODULE_COMMIT,"p2p_api.py",MODULE_NEW)
    new=download(MAIN_COMMIT,"main.py",MAIN_NEW)
    pid=subprocess.check_output(["systemctl","show",SERVICE,"-p","MainPID","--value"],text=True).strip()
    require(pid.isdigit() and int(pid)>0,"API process absent")
    first=Path(os.fsdecode(Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0")[0]))
    py=first if first.name.startswith("python") else first.parent/"python"
    require(py.is_absolute() and os.access(py,os.X_OK),"Python interpreter")
    account=pwd.getpwnam("cryptopilot")
    with tempfile.TemporaryDirectory(prefix="cp-p2p-deploy-test-",dir="/tmp") as tmp:
        folder=Path(tmp)
        os.chown(folder,0,account.pw_gid)
        folder.chmod(0o750)
        for name,content in (("p2p_api.py",module),("main.py",new),("purchases.json",raw),("rehearse.py",Path(__file__).read_bytes())):
            f=folder/name
            f.write_bytes(content)
            os.chown(f,0,account.pw_gid)
            f.chmod(0o640)
        subprocess.run(["unshare","--net","--","runuser","-u","cryptopilot","--",
                        "env","-i","PATH=/usr/bin:/bin",str(py),"-I","-B",
                        str(folder/"rehearse.py"),"--child",tmp,os.readlink("/proc/self/ns/net")],
                       check=True,timeout=60,cwd="/")
    print("PINNED DEPLOYMENT CANDIDATE TESTED: OK",flush=True)
    subprocess.run(["systemctl","is-active","--quiet",SERVICE],check=True)
    subprocess.run(["nginx","-t"],capture_output=True,check=True,timeout=20)
    username=getpass.getpass("Website login (hidden): ")
    require(bool(username) and ":" not in username,"Invalid login")
    password=getpass.getpass("Website password (hidden): ")
    auth="Basic "+base64.b64encode((username+":"+password).encode()).decode("ascii")
    del password,username
    baseline(auth)
    require(https("/api/market?p2p=true")[0]==401,"P2P URL not protected")
    out=Path(tempfile.mkdtemp(prefix="cryptopilot-p2p-api-backup-",dir="/root"))
    shutil.copy2(target,out/"main.before.py")
    require(blob((out/"main.before.py").read_bytes())==PINNED["main.py"],"Backup hash mismatch")
    print("PRIVATE BACKUP DIRECTORY:",out,flush=True)
    require(blob(target.read_bytes())==PINNED["main.py"] and not os.path.lexists(module_target)
            and not os.path.lexists(DATA),"Concurrent deployment change")
    created_data=created_module=changed_main=attempted_restart=False
    try:
        DATA.mkdir(mode=0o700)
        created_data=True
        os.chown(DATA,0,account.pw_gid)
        DATA.chmod(0o750)
        install_file(DATA/"purchases.json",raw,0,account.pw_gid,0o640)
        require(hashlib.sha256((DATA/"purchases.json").read_bytes()).hexdigest()==SHA,"Installed snapshot hash")
        install_file(module_target,module,0,account.pw_gid,0o640)
        created_module=True
        install_file(target,new,st.st_uid,st.st_gid,st.st_mode&0o777)
        changed_main=True
        require(blob(target.read_bytes())==MAIN_NEW and blob(module_target.read_bytes())==MODULE_NEW,"Installed source hash")
        # No proxy or database changes. Only the API service is restarted.
        attempted_restart=True
        restart()
        baseline(auth)
        url="/api/market?p2p=true"
        require(https(url)[0]==401,"Live P2P authentication")
        status,cache,typ,body=https(url,auth)
        require(status==200 and "no-store" in cache.lower() and "application/json" in typ.lower(),"Live P2P HTTP response")
        data=json.loads(body)
        from decimal import Decimal
        t=data["summary"]
        require(data.get("format")=="cryptopilot.htx.p2p-purchases.v1" and
                data.get("sync_status")=="archive_only" and data.get("net_receipt_verified") is False and
                t["purchase_count"]==37 and Decimal(t["paid_rub"])==52655 and
                Decimal(t["order_quantity_usdt"])==Decimal("543.547449") and
                Decimal(t["weighted_order_price_rub"])==Decimal("96.872867") and
                t["reported_zero_fee_count"]==37 and len(data["orders"])==37 and
                all("order_id" not in row for row in data["orders"]),"Live P2P journal totals or privacy")
        require(https(url+"&review=true",auth)[0]==422,"Live conflicting operation")
        print("LIVE HTTPS P2P: 37 / 37 OK; AUTH / TOTALS / NO-STORE OK",flush=True)
    except BaseException:
        if changed_main:
            require(blob(target.read_bytes())==MAIN_NEW,"Concurrent main change; manual rollback required")
            install_file(target,original,st.st_uid,st.st_gid,st.st_mode&0o777)
        if created_module:
            require(blob(module_target.read_bytes())==MODULE_NEW,"Concurrent module change; manual rollback required")
            module_target.unlink()
        if created_data:
            (DATA/"purchases.json").unlink(missing_ok=True)
            DATA.rmdir()
        if attempted_restart:
            restart()
            baseline(auth)
        print("P2P DEPLOYMENT ROLLED BACK: OK",flush=True)
        raise
    print("===== CP P2P ARCHIVE API DEPLOYMENT COMPLETE =====",flush=True)
    print("ARCHIVE ONLY; HTX P2P SYNC NOT VERIFIED; FRONTEND UNCHANGED")
    print("NO DATABASE WRITES BY SCRIPT / NO NGINX CHANGES / NO EXCHANGE REQUESTS BY SCRIPT")

if __name__=="__main__":
    try:
        if len(sys.argv)==4 and sys.argv[1]=="--child":
            child(Path(sys.argv[2]),sys.argv[3])
        else:
            require(len(sys.argv)==1,"Unexpected arguments")
            main()
    except Exception as exc:
        print("STOP:", str(exc) if isinstance(exc,RuntimeError) else type(exc).__name__)
        raise SystemExit(1) from None
