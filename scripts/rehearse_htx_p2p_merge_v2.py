"""Dry-run only: merge verified historical HTX orders and provisional live candidates."""
import base64
import hashlib
import hmac
import http.client
import json
import re
import ssl
import sys
import time
from datetime import datetime, timezone, timedelta
from decimal import Decimal, InvalidOperation, localcontext
from collections import Counter
from copy import deepcopy
from pathlib import Path
from urllib.parse import quote, urlencode

HOST = "api.huobi.pro"
P2P = "/v1/api/c2c/order/history"
ACCOUNTS = "/v1/account/accounts"
SOURCE = Path("/var/lib/cryptopilot-p2p/purchases.json")
SHA = "e23bd3df19a44906824ebc069dabeda705fa69e2806685d445cf309bd0907a79"
MODULE = Path("/opt/cryptopilot/source/backend/htx_private.py")
BLOB = "d83b242ad1d40834a28959d1f38e1433a496e2cc"

def require(ok, msg):
    if not ok:
        raise RuntimeError(msg)

def load_existing():
    raw = MODULE.read_bytes()
    blob = hashlib.sha1(("blob %d\0" % len(raw)).encode() + raw).hexdigest()
    require(blob == BLOB, "HTX source differs; review required")
    ns = {"__name__": "cp_p2p_probe_dependency", "__file__": str(MODULE)}
    exec(compile(raw, str(MODULE), "exec"), ns)
    return ns

def call(path, signed, keys, ipv4, extra=None):
    require(path in (ACCOUNTS, P2P), "Endpoint not allowed")
    require(path != ACCOUNTS or signed, "Baseline requires signature")
    query = ""
    extra = extra or {}
    require(not extra or (signed and path == P2P and set(extra) <= {"startTime","endTime","limit","direct","fromId","side"}), "Unexpected query parameters")
    if signed:
        params = {
            "AccessKeyId": keys["access_key"],
            "SignatureMethod": "HmacSHA256",
            "SignatureVersion": "2",
            "Timestamp": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S"),
        }
        params.update(extra)
        query = urlencode(sorted(params.items()), quote_via=quote)
        payload = "\n".join(("GET", HOST, path, query))
        sig = base64.b64encode(hmac.new(keys["secret_key"].encode(),
                    payload.encode(), hashlib.sha256).digest()).decode()
        query = "?" + query + "&Signature=" + quote(sig, safe="")
    conn = http.client.HTTPSConnection(HOST, timeout=20,
                                       context=ssl.create_default_context())
    conn._create_connection = ipv4
    try:
        conn.request("GET", path + query, headers={"Accept": "application/json",
                     "Accept-Encoding": "identity", "Connection": "close"})
        res = conn.getresponse()
        raw = res.read(2_000_001)
        require(len(raw) <= 2_000_000, "Response size limit")
        try:
            data = json.loads(raw, parse_float=Decimal)
        except (ValueError, UnicodeError):
            data = None
        return res.status, data
    finally:
        conn.close()

def order_id(row):
    v = row.get("orderNo")
    if isinstance(v, bool) or not isinstance(v, (str, int)):
        return None
    v = str(v)
    return v if re.fullmatch(r"[0-9]{1,40}", v) else None

def number(v):
    if isinstance(v, bool) or not isinstance(v, (str, int, Decimal)):
        return None
    if not re.fullmatch(r"[+-]?[0-9]{1,40}(?:\.[0-9]{1,40})?(?:[eE][+-]?[0-9]{1,3})?", str(v)):
        return None
    try:
        n = Decimal(v)
        return n if n.is_finite() and abs(n) <= Decimal("1e30") else None
    except (InvalidOperation, ValueError):
        return None

def eq(a,b):
    a,b = number(a),number(b)
    return a is not None and b is not None and a == b

def enum(v):
    if isinstance(v, bool):
        return "BOOLEAN"
    if isinstance(v, int) or isinstance(v,str) and re.fullmatch(r"-?[0-9]{1,3}",v):
        return str(v) if abs(int(v)) <= 999 else "OTHER"
    if isinstance(v,str):
        v=v.upper()
        if v in {"BUY","SELL","COMPLETE","COMPLETED","FINISHED","SUCCESS","DONE","CANCELLED","CANCELED","PENDING","PAID","RELEASED","CLOSED","UNPAID","OK","ERROR","FAIL","USDT","RUB","BTC","HTX"}:
            return v
    return "OTHER_OR_ABSENT"

def parse_rows(http,data):
    if http != 200 or not isinstance(data,dict):
        return None
    payload=data.get("data")
    rows=payload.get("openApiC2COrderInfoVOList") if isinstance(payload,dict) else None
    if not isinstance(rows,list) or len(rows)>100 or not all(isinstance(r,dict) for r in rows):
        return None
    ids=[order_id(r) for r in rows]
    if None in ids or len(ids)!=len(set(ids)):
        return None
    return rows


API=Path("/opt/cryptopilot/source/backend/p2p_api.py")
API_BLOB="b11f761a96d167d64bb3f7aa75ad660d7252b11c"
FIELDS={"amount":"quantity_usdt","unitPrice":"order_price_rub",
        "totalPrice":"paid_rub","fee":"fee_reported"}

def amount(v):
    n=number(v)
    require(n is not None and n>=0,"Invalid number")
    t=format(n,"f")
    require(re.fullmatch(r"[0-9]{1,30}(\.[0-9]{1,30})?",t) is not None,"Precision limit")
    return n

def timestamp(v):
    n=number(v)
    require(n is not None and n==n.to_integral_value() and
            Decimal("1000000000000")<=n<Decimal("5000000000000"),"Invalid epoch")
    return int(n)

def cursor(row):
    v=row.get("queryId")
    require(not isinstance(v,bool) and isinstance(v,(str,int)) and
            re.fullmatch(r"[0-9]{1,24}",str(v)) is not None and int(v)>0,"Invalid cursor")
    return str(v)

def summary(rows):
    with localcontext() as ctx:
        ctx.prec=100
        total=sum((amount(r["paid_rub"]) for r in rows),Decimal(0))
        qty=sum((amount(r["quantity_usdt"]) for r in rows),Decimal(0))
        require(qty>0,"Empty quantity")
        return {"purchase_count":len(rows),"paid_rub":format(total,"f"),
                "order_quantity_usdt":format(qty,"f"),
                "weighted_order_price_rub":format(total/qty,".6f"),
                "reported_zero_fee_count":sum(amount(r["fee_reported"])==0 for r in rows)}

TARGET = {"asset":"USDT", "fiatCurrency":"RUB", "side":"BUY"}

def token_matches(value, expected):
    return isinstance(value,str) and value.isascii() and value.upper()==expected

def is_target(r):
    return all(token_matches(r.get(k),v) for k,v in TARGET.items())

def final_status_candidate(r):
    v=r.get("orderStatus")
    return (type(v) is int and v==3) or (type(v) is str and v=="3")

def report_identity(existing,incoming):
    ids={r["order_id"] for r in existing}
    known=[r for r in incoming if order_id(r) in ids]
    print("KNOWN IDENTITY OBSERVATIONS:",len(known),flush=True)
    for k,v in TARGET.items():
        exact=sum(r.get(k)==v for r in known)
        normalized=sum(token_matches(r.get(k),v) for r in known)
        print("KNOWN "+k+" EXACT / CASE-NORMALIZED / TOTAL:",exact,normalized,len(known),flush=True)
    print("KNOWN STATUS 3:",sum(final_status_candidate(r) for r in known),"/",len(known),flush=True)

def candidate(r):
    vals={dst:amount(r.get(src)) for src,dst in FIELDS.items()}
    with localcontext() as ctx:
        ctx.prec=100
        require(all(vals[k]>0 for k in ("quantity_usdt","paid_rub","order_price_rub")),"Nonpositive value")
        require(vals["fee_reported"]==0,"Nonzero fee")
        require(abs(vals["paid_rub"]-vals["quantity_usdt"]*vals["order_price_rub"])<=Decimal("0.01"),"Price mismatch")
    ms=timestamp(r.get("createTime"))
    dt=datetime.fromtimestamp(ms//1000,timezone.utc)+timedelta(milliseconds=ms%1000)
    return dict(order_id=order_id(r),asset="USDT",payment_currency="RUB",
                source_time=dt.isoformat(),purchase_date=dt.date().isoformat(),
                fee_currency=None,**{k:format(v,"f") for k,v in vals.items()})

def merge(existing, incoming):
    # All operations in memory. An invalid existing-order observation aborts the batch.
    out=deepcopy(existing)
    ids={r["order_id"]:r for r in out}
    require(len(ids)==len(out),"Duplicate existing ID")
    seen=set()
    counts=Counter()
    for r in incoming:
        oid=order_id(r)
        require(oid is not None and oid not in seen,"Duplicate or invalid live ID")
        seen.add(oid)
        if oid in ids:
            old=ids[oid]
            require(is_target(r),"Known order identity conflict")
            require(final_status_candidate(r),"Known order status conflict")
            require(all(eq(r.get(src),old[dst]) for src,dst in FIELDS.items()),"Known order financial conflict")
            # Validate time; do not overwrite original archive date. For a simulated
            # previously-added API record, its explicit UTC timestamp must match.
            c=candidate(r)
            if datetime.fromisoformat(old["source_time"]).tzinfo is not None:
                require(datetime.fromisoformat(old["source_time"])==datetime.fromisoformat(c["source_time"]),"Known UTC timestamp conflict")
            counts["known"]+=1
            continue
        if not is_target(r):
            counts["other_market_or_side"]+=1
            continue
        if not final_status_candidate(r):
            counts["status_review"]+=1
            continue
        try:
            c=candidate(r)
        except (RuntimeError,ValueError,TypeError,ArithmeticError,OverflowError,OSError):
            counts["financial_or_time_review"]+=1
            continue
        # These are hypothetical additions, NOT authorized for production.
        out.append(c)
        ids[oid]=c
        counts["provisional_new"]+=1
        require(len(out)<=1000,"Candidate journal capacity")
    return out,counts

def collect(fetch, window, limit=100, max_pages=12):
    seen=set()
    cursors=set()
    output=[]
    params=dict(window,limit=limit,direct="prev")
    for page in range(1,max_pages+1):
        http,data=fetch(params.copy())
        require(isinstance(data,dict) and not isinstance(data.get("code"),bool)
                and str(data.get("code"))=="200","Unsuccessful API envelope")
        rows=parse_rows(http,data)
        require(rows is not None and len(rows)<=limit,"Invalid API page")
        if not rows:
            return output,page
        for r in rows:
            oid=order_id(r)
            require(oid not in seen,"Overlapping pages")
            ms=timestamp(r.get("createTime"))
            require(window["startTime"]<=ms<=window["endTime"],"Outside requested time range")
            seen.add(oid)
        output.extend(rows)
        c=cursor(rows[-1])
        require(c not in cursors,"Repeated cursor")
        cursors.add(c)
        params["fromId"]=c
    raise RuntimeError("Pagination limit reached; no complete batch")

def self_test():
    from datetime import datetime
    stamp=1796000000000
    a=dict(orderNo="101",asset="USDT",fiatCurrency="RUB",side="BUY",
           orderStatus=3,amount="2",unitPrice="90",totalPrice="180",fee="0",createTime=stamp,queryId="20")
    old=candidate(a)
    old["source_time"]="2026-11-30T00:00:00"
    old["purchase_date"]="2026-11-30"
    existing=[old]
    before=deepcopy(existing)
    b=dict(a,orderNo="102",amount="1",totalPrice="90",queryId="19")
    out,counts=merge(existing,[a,b])
    checks=[]
    def check(v):
        require(v,"Self-test assertion")
        checks.append(True)
    def reject(f):
        try:
            f()
        except RuntimeError:
            check(True)
        else:
            raise RuntimeError("Expected rejection")
    check(existing==before)
    check(out[0]==old and len(out)==2 and counts["known"]==1 and counts["provisional_new"]==1)
    check(summary(out)["paid_rub"]=="270" and summary(out)["weighted_order_price_rub"]=="90.000000")
    check(merge(out,[a,b])[0]==out)
    check(merge(existing,[])[0]==existing)
    for change in ({"orderStatus":2},{"side":"SELL"},{"asset":"BTC"},{"fiatCurrency":"USD"},
                   {"fee":"0.1"},{"amount":"0"},{"unitPrice":"1"},{"createTime":True},
                   {"amount":"NaN"},{"totalPrice":None}):
        rows,c=merge(existing,[dict(b,**change)])
        check(rows==existing and not c["provisional_new"])
    reject(lambda:merge(existing,[dict(a,totalPrice="181")]))
    reject(lambda:merge(existing,[dict(a,orderStatus=2)]))
    reject(lambda:merge(existing,[b,b]))
    reject(lambda:merge(out,[dict(b,createTime=stamp+1000)]))
    check(existing==before)
    lower=dict(a,asset="usdt",fiatCurrency="rub",side="buy",orderStatus="3")
    mixed=dict(b,asset="UsDt",fiatCurrency="rUb",side="BuY",orderStatus="3")
    check(merge(existing,[lower])[0]==existing)
    check(merge(existing,[lower,mixed])[0]==out)
    check(merge(out,[lower,mixed])[0]==out)
    for change in ({"asset":"USDT "},{"fiatCurrency":"USD"},{"side":"sell"},
                   {"side":"buу"},{"side":True},{"orderStatus":True},
                   {"orderStatus":"03"},{"orderStatus":Decimal("3")}):
        reject(lambda:merge(existing,[dict(a,**change)]))
    check(existing==before)
    w={"startTime":stamp-1000,"endTime":stamp+1000}
    def response(rows):
        return 200,{"code":200,"data":{"openApiC2COrderInfoVOList":rows}}
    def fetch(p):
        return response([a] if "fromId" not in p else [b] if p["fromId"]=="20" else [])
    check(collect(fetch,w,limit=1)==([a,b],3))
    reject(lambda:collect(lambda p:response([a]),w,limit=1))
    reject(lambda:collect(fetch,w,limit=1,max_pages=2))
    reject(lambda:collect(lambda p:(200,{"code":500,"data":{"openApiC2COrderInfoVOList":[]}}),w))
    reject(lambda:collect(lambda p:response([dict(a,createTime=stamp+2000)]),w))
    reject(lambda:collect(lambda p:response([dict(a,queryId=None)]),w))
    reject(lambda:collect(lambda p:(503,None),w))
    print("P2P MERGE SELF-TEST:",len(checks),"/",len(checks),"OK",flush=True)

def main():
    self_test()
    raw=SOURCE.read_bytes()
    require(hashlib.sha256(raw).hexdigest()==SHA,"Archive hash mismatch")
    api_raw=API.read_bytes()
    require(hashlib.sha1(("blob %d\0"%len(api_raw)).encode()+api_raw).hexdigest()==API_BLOB,"Production API source mismatch")
    ns_api={"__name__":"cp_p2p_validation","__file__":str(API)}
    exec(compile(api_raw,str(API),"exec"),ns_api)
    archive=json.loads(raw)
    ns_api["validate"](archive)
    existing=archive["orders"]
    require(len(existing)==37 and archive["summary"]["paid_rub"]=="52655.00" and
            archive["summary"]["order_quantity_usdt"]=="543.547449","Unexpected archive totals")
    print("ARCHIVE / DEPLOYED API VALIDATION: 37 / 37 OK",flush=True)
    ns=load_existing()
    require(ns["HOST"]==HOST,"HTX host mismatch")
    keys=json.loads(ns["KEY_FILE"].read_text())
    require(all(isinstance(keys.get(k),str) and keys[k] for k in ("access_key","secret_key")),"Credential fields")
    ipv4=ns["connect_ipv4"]
    http,data=call(ACCOUNTS,True,keys,ipv4)
    require(http==200 and isinstance(data,dict) and data.get("status")=="ok" and isinstance(data.get("data"),list),"Baseline authentication")
    print("EXISTING HTX READ AUTH / IPV4: OK",flush=True)
    now=datetime.now(timezone.utc)
    window={"startTime":int((now-timedelta(days=89)).timestamp()*1000),"endTime":int(now.timestamp()*1000)}
    def fetch(p):
        time.sleep(1.2)
        return call(P2P,True,keys,ipv4,p)
    incoming,pages=collect(fetch,window)
    print("PAGINATION EMPTY TERMINATOR: OK; REQUESTS:",pages,flush=True)
    print("API UNIQUE ORDERS:",len(incoming),flush=True)
    report_identity(existing,incoming)
    out,counts=merge(existing,incoming)
    repeat,again=merge(out,incoming)
    require(repeat==out and not again["provisional_new"],"Repeat import not idempotent")
    require(out[:len(existing)]==existing,"Archive changed in merge")
    require(SOURCE.read_bytes()==raw,"Live archive changed during rehearsal")
    print("KNOWN ARCHIVE MATCHES:",counts["known"],flush=True)
    print("PROVISIONAL NEW:",counts["provisional_new"],flush=True)
    print("OTHER MARKET OR SIDE:",counts["other_market_or_side"],flush=True)
    print("STATUS REVIEW:",counts["status_review"],flush=True)
    print("FINANCIAL OR TIME REVIEW:",counts["financial_or_time_review"],flush=True)
    print("REPEAT MERGE / ARCHIVE PRESERVATION: OK",flush=True)
    for k,v in summary(out).items():
        print("HYPOTHETICAL "+k.upper()+":",v,flush=True)
    print("===== CP P2P DRY-RUN MERGE COMPLETE =====")
    print("NO IMPORT / NO FILE OR DATABASE WRITES BY MERGE / NO SERVICE CHANGES")
    print("NO TRADE OR TRANSFER REQUESTS; HISTORY COMPLETENESS NOT VERIFIED")
    print("NEW ORDERS PROVISIONAL; STATUS AND FEE POLICY REQUIRE REVIEW")

if __name__=="__main__":
    try:
        if sys.argv[1:]==["--self-test"]:
            self_test()
        elif not sys.argv[1:]:
            main()
        else:
            raise RuntimeError("Unexpected arguments")
    except Exception as exc:
        # Never output request URLs, private IDs, or exceptions containing data.
        safe_reasons={
            "Known order identity conflict","Known order status conflict",
            "Known order financial conflict","Known UTC timestamp conflict",
            "Invalid number","Precision limit","Invalid epoch","Nonzero fee",
            "Nonpositive value","Price mismatch","Repeat import not idempotent",
            "Archive changed in merge","Live archive changed during rehearsal",
            "Duplicate or invalid live ID","Duplicate existing ID",
            "Candidate journal capacity","Empty quantity","Self-test assertion",
            "Pagination limit reached; no complete batch","Overlapping pages",
            "Repeated cursor","Outside requested time range","Invalid API page",
            "Unsuccessful API envelope","Invalid cursor"
        }
        print("STOP:",type(exc).__name__)
        print("CAUSE:",str(exc) if type(exc) is RuntimeError and str(exc) in safe_reasons else "REVIEW REQUIRED")
        sys.exit(1)
