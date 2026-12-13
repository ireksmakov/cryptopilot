#!/usr/bin/env python3
"""Public HTX reference data only. Atomic replacement; no credentials."""
import json
import math
import os
import re
import sys
import tempfile
import time
import urllib.request

def normalize(data):
    if data.get("status") != "ok" or not isinstance(data.get("data"), list):
        raise ValueError("Invalid HTX symbol response")
    out = {}
    for r in data["data"]:
        base = r.get("bc", r.get("base-currency", ""))
        quote = r.get("qc", r.get("quote-currency"))
        if quote != "usdt" or not isinstance(base,str) or not re.fullmatch(r"[a-z0-9]{1,24}",base):
            continue
        if r.get("symbol") != base+"usdt" or r.get("state") != "online" or r.get("castate",r.get("ca-state")):
            continue
        if r.get("at") not in (None,"enabled"):
            continue
        try:
            lo=float(r.get("minov",r.get("min-order-value")))
            hi=float(r.get("bmmaxov",r.get("buy-market-max-order-value")))
            vp=r.get("vp",r.get("value-precision"))
            ap=r.get("ap",r.get("amount-precision"))
            if not (math.isfinite(lo) and math.isfinite(hi) and 0<lo<=hi and type(vp) is int and type(ap) is int and 0<=vp<=12 and 0<=ap<=12):
                continue
        except (ValueError,TypeError):
            continue
        a=base.upper()
        if a in out:
            raise ValueError("Duplicate symbol")
        out[a]={"min":lo,"max":hi,"vp":vp,"ap":ap}
    if not all(a in out for a in ("BTC","ETH","SOL")):
        raise ValueError("Required symbols missing")
    return out

def main():
    if len(sys.argv)!=2:
        raise SystemExit("usage: htx_public_rules.py OUTPUT")
    rules=None
    for path in ("/v1/settings/common/market-symbols","/v1/common/symbols"):
        try:
            req=urllib.request.Request("https://api.huobi.pro"+path,headers={"User-Agent":"CRYPTOPILOT/2.0"})
            with urllib.request.urlopen(req,timeout=15) as response:
                raw=response.read(8_000_001)
            if len(raw)>8_000_000:
                raise ValueError("Oversize response")
            rules=normalize(json.loads(raw))
            break
        except Exception as e:
            print("Public reference request failed:",type(e).__name__,file=sys.stderr)
    if rules is None:
        raise SystemExit("No validated reference data; previous file retained")
    dest=os.path.abspath(sys.argv[1])
    fd,tmp=tempfile.mkstemp(prefix=".htx-rules-",dir=os.path.dirname(dest))
    try:
        with os.fdopen(fd,"w") as f:
            json.dump({"exchange":"HTX","source":path,"observed_at":int(time.time()),"rules":rules},f,allow_nan=False)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp,0o644)
        os.replace(tmp,dest)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)
    print("Public HTX rules:",len(rules),"pairs; source:",path)

if __name__=="__main__":
    main()
