"""Read-only HTX P2P field reconciliation and bounded cursor probe."""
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
from decimal import Decimal, InvalidOperation
from collections import Counter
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

def compare(rows,archive):
    matches=[(r,archive[order_id(r)]) for r in rows if order_id(r) in archive]
    fields={"AMOUNT_EQUALS_USDT":("amount","quantity_usdt"),
            "AMOUNT_EQUALS_RUB":("amount","paid_rub"),
            "UNIT_PRICE_EQUALS_ARCHIVE":("unitPrice","order_price_rub"),
            "TOTAL_PRICE_EQUALS_RUB":("totalPrice","paid_rub"),
            "FEE_EQUALS_ARCHIVE":("fee","fee_reported")}
    counts={k:sum(eq(r.get(a),old.get(b)) for r,old in matches) for k,(a,b) in fields.items()}
    return matches,counts

def report(label,http,data,archive):
    print(label+" HTTP:",http,flush=True)
    if isinstance(data,dict):
        for k in ("code","status","success"):
            if k in data:
                print(label+" ENVELOPE "+k+":",enum(data[k]),flush=True)
    rows=parse_rows(http,data)
    if rows is None:
        print(label+" ORDER LIST: INVALID_OR_UNAVAILABLE",flush=True)
        return None
    matches,counts=compare(rows,archive)
    print(label+" ROWS:",len(rows),flush=True)
    print(label+" ARCHIVE OVERLAP:",len(matches),flush=True)
    for k in ("asset","fiatCurrency","side","orderStatus","status","feeCurrency","feeAsset"):
        c=Counter(enum(r.get(k)) for r,_ in matches)
        print(label+" MATCHED "+k+":",dict(sorted(c.items())),flush=True)
    for k in ("amount","unitPrice","totalPrice","fee","createTime","queryId","query_id","feeCurrency","feeAsset"):
        print(label+" FIELD "+k+":",sum(k in r and r[k] is not None for r in rows),"/",len(rows),flush=True)
    for k,n in counts.items():
        print(label+" "+k+":",n,"/",len(matches),flush=True)
    # Compare exact source clock only if archive timestamp has an explicit offset.
    dates=0; aware=0; exact=0; epoch=0
    for r,old in matches:
        try:
            n=number(r.get("createTime"))
            if n is not None and n==n.to_integral_value() and Decimal("1000000000000")<=n<Decimal("5000000000000"):
                dt=datetime.fromtimestamp(int(n)//1000,timezone.utc)+timedelta(milliseconds=int(n)%1000)
                epoch+=1
            else:
                v=r.get("createTime")
                if not isinstance(v,str):
                    continue
                dt=datetime.fromisoformat(v)
            dates+=dt.date().isoformat()==old["purchase_date"]
            original=datetime.fromisoformat(old["source_time"])
            if dt.tzinfo is not None and original.tzinfo is not None:
                aware+=1; exact+=dt==original
        except (ValueError,TypeError,OverflowError,OSError):
            pass
    print(label+" EPOCH_MS / SAME_REPORTED_DATE / AWARE_EXACT:",epoch,dates,str(exact)+"/"+str(aware),flush=True)
    return rows

def cursor(row):
    v=row.get("queryId",row.get("query_id"))
    if isinstance(v,bool) or not isinstance(v,(str,int)):
        return None
    s=str(v)
    return s if re.fullmatch(r"[0-9]{1,24}",s) and int(s)>0 else None

def self_test():
    r={"orderNo":"123","amount":"2.00","unitPrice":"90","totalPrice":"180","fee":"0","queryId":10}
    a={"123":{"quantity_usdt":"2","order_price_rub":"90.00","paid_rub":"180.00","fee_reported":"0"}}
    payload=lambda rows:{"data":{"openApiC2COrderInfoVOList":rows}}
    checks=[
        parse_rows(200,payload([r]))==[r],
        parse_rows(500,payload([r])) is None,
        parse_rows(200,payload([r,r])) is None,
        parse_rows(200,payload([dict(r,orderNo=True)])) is None,
        parse_rows(200,payload([]))==[],
        compare([r],a)[1]=={"AMOUNT_EQUALS_USDT":1,"AMOUNT_EQUALS_RUB":0,"UNIT_PRICE_EQUALS_ARCHIVE":1,"TOTAL_PRICE_EQUALS_RUB":1,"FEE_EQUALS_ARCHIVE":1},
        not eq(None,"0"),not eq(True,"1"),not eq("NaN","NaN"),
        cursor(r)=="10",cursor(dict(r,queryId="bad")) is None,
        enum("private value")=="OTHER_OR_ABSENT",
    ]
    require(all(checks),"Self-test failed")
    print("P2P RECONCILIATION SELF-TEST:",len(checks),"/",len(checks),"OK",flush=True)

def main():
    self_test()
    raw=SOURCE.read_bytes()
    require(hashlib.sha256(raw).hexdigest()==SHA,"Archive hash mismatch")
    archive={str(r["order_id"]):r for r in json.loads(raw)["orders"]}
    require(len(archive)==37,"Archive count mismatch")
    print("ARCHIVE INTEGRITY: 37 / 37 OK",flush=True)
    ns=load_existing()
    require(ns["HOST"]==HOST,"HTX host mismatch")
    keys=json.loads(ns["KEY_FILE"].read_text())
    require(all(isinstance(keys.get(k),str) and keys[k] for k in ("access_key","secret_key")),"Credential fields")
    ipv4=ns["connect_ipv4"]
    http,data=call(ACCOUNTS,True,keys,ipv4)
    require(http==200 and isinstance(data,dict) and data.get("status")=="ok" and isinstance(data.get("data"),list),"Baseline authentication")
    print("EXISTING HTX READ AUTH / IPV4: OK",flush=True)
    def get(label,params=None):
        time.sleep(1.2)
        return report(label,*call(P2P,True,keys,ipv4,params),archive)
    base=get("DEFAULT")
    require(base is not None,"Default order list unavailable")
    now=datetime.now(timezone.utc)
    window={"startTime":int((now-timedelta(days=89)).timestamp()*1000),"endTime":int(now.timestamp()*1000),"direct":"prev"}
    full=get("WINDOW_89D",dict(window,limit=100))
    first=get("LIMIT_ONE",dict(window,limit=1))
    if full is not None and first is not None:
        print("LIMIT_ONE HONORED:",len(first)==min(1,len(full)),flush=True)
        if len(first)==1:
            c=cursor(first[0])
            print("CURSOR PRESENT:",c is not None,flush=True)
            if c is not None:
                second=get("CURSOR_PREV",dict(window,limit=1,fromId=c))
                if second is not None:
                    print("CURSOR DISJOINT:",not ({order_id(r) for r in first}&{order_id(r) for r in second}),flush=True)
                    print("CURSOR RETURNS EXPECTED SECOND:",len(full)>=2 and len(second)==1 and order_id(second[0])==order_id(full[1]),flush=True)
    get("BUY_FILTER",dict(window,limit=100,side="0"))
    print("===== CP HTX P2P RECONCILIATION PROBE COMPLETE =====")
    print("NO IMPORT / NO DATABASE WRITES / NO TRADE OR TRANSFER REQUESTS")
    print("HISTORY COMPLETENESS / FEE CURRENCY / FINAL STATUS REQUIRE REVIEW")

if __name__ == "__main__":
    try:
        if sys.argv[1:]==["--self-test"]:
            self_test()
        elif not sys.argv[1:]:
            main()
        else:
            raise RuntimeError("Unexpected arguments")
    except Exception as exc:
        # Never output request URLs, response values, or credential-bearing exceptions.
        print("STOP:", type(exc).__name__)
        sys.exit(1)
