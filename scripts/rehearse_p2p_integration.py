#!/usr/bin/env python3
"""Read-only rehearsal of P2P router integration with the existing main app."""
import hashlib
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
    require(Path(main.__file__).resolve()==ROOT/"main.py","Main origin")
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
    existing=list(main.app.routes)
    require(not any(getattr(r,"path",None)=="/p2p/purchases" for r in existing),"Route collision")
    main.app.include_router(p2p_api.make_router(state_api.authorize,folder/"purchases.json"))
    require(list(main.app.routes)[:len(existing)]==existing,"Existing routes changed")
    async def request(path,method="GET",supplied=None):
        headers=[(b"host",b"isolated.test")]
        if supplied is not None:
            headers.append((b"x-cryptopilot-proxy",supplied.encode()))
        scope={"type":"http","asgi":{"version":"3.0","spec_version":"2.3"},
               "http_version":"1.1","method":method,"scheme":"https","path":path,
               "raw_path":path.encode(),"query_string":b"","root_path":"","headers":headers,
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
        url="/p2p/purchases"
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
        for method in ("POST","PUT","DELETE","PATCH"):
            require((await request(url,method,token))[0]==405,"Mutation method")
        print("P2P MUTATION METHODS: 4 / 4 REJECTED",flush=True)
    asyncio.run(checks())

def main():
    require(os.geteuid()==0,"Root required")
    os.umask(0o077)
    for name,digest in PINNED.items():
        require(blob((ROOT/name).read_bytes())==digest,"Source hash mismatch "+name)
    print("LIVE BACKEND SOURCE HASHES: 6 / 6 OK",flush=True)
    raw=SOURCE.read_bytes()
    require(hashlib.sha256(raw).hexdigest()==SHA,"Snapshot SHA256")
    pid=subprocess.check_output(["systemctl","show","cryptopilot-api.service","-p","MainPID","--value"],text=True).strip()
    require(pid.isdigit() and int(pid)>0,"API process absent")
    first=Path(os.fsdecode(Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0")[0]))
    py=first if first.name.startswith("python") else first.parent/"python"
    require(py.is_absolute() and os.access(py,os.X_OK),"Python interpreter")
    account=pwd.getpwnam("cryptopilot")
    with tempfile.TemporaryDirectory(prefix="cp-p2p-integration-",dir="/tmp") as tmp:
        folder=Path(tmp)
        os.chown(folder,0,account.pw_gid)
        folder.chmod(0o750)
        module=subprocess.check_output(["curl","-fsSL","--max-time","30",
            f"https://raw.githubusercontent.com/ireksmakov/cryptopilot/{MODULE_COMMIT}/backend/p2p_api.py"])
        require(blob(module)=="b11f761a96d167d64bb3f7aa75ad660d7252b11c","P2P module hash")
        for name,content in (("p2p_api.py",module),("purchases.json",raw),("rehearse.py",Path(__file__).read_bytes())):
            f=folder/name
            f.write_bytes(content)
            os.chown(f,0,account.pw_gid)
            f.chmod(0o640)
        subprocess.run(["unshare","--net","--","runuser","-u","cryptopilot","--",
                        "env","-i","PATH=/usr/bin:/bin",str(py),"-I","-B",
                        str(folder/"rehearse.py"),"--child",tmp,os.readlink("/proc/self/ns/net")],
                       check=True,timeout=60,cwd="/")
    print("PRIVATE TEST COPY REMOVED: OK",flush=True)
    # Inspect only location paths, never dump proxy credentials or configuration.
    cfg=subprocess.run(["nginx","-T"],capture_output=True,text=True,timeout=20,check=True)
    print("NGINX SYNTAX: OK")
    for line in cfg.stdout.splitlines():
        m=re.fullmatch(r"\s*location\s+(?:(=|\^~|~\*|~)\s+)?(/[A-Za-z0-9_./-]+)\s*\{\s*",line)
        if m and (m.group(2).startswith("/api") or m.group(2).startswith("/p2p")):
            print("NGINX LOCATION:",m.group(1) or "prefix",m.group(2))
    print("===== CP P2P MAIN INTEGRATION REHEARSAL COMPLETE =====")
    print("NO PRODUCTION WRITES / RESTARTS / EXCHANGE REQUESTS")
    print("LIVE NGINX ROUTING AND HTX P2P SYNC NOT TESTED")

if __name__=="__main__":
    try:
        if len(sys.argv)==4 and sys.argv[1]=="--child":
            child(Path(sys.argv[2]),sys.argv[3])
        else:
            require(len(sys.argv)==1,"Unexpected arguments")
            main()
    except Exception as exc:
        print("STOP:",type(exc).__name__)
        raise SystemExit(1) from None
