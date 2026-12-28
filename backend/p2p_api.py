"""Read-only HTX P2P purchase journal. No trading or accounting writes."""
import hashlib
import json
import re
from datetime import datetime
from decimal import Decimal, localcontext
from pathlib import Path

SNAPSHOT = Path("/var/lib/cryptopilot-p2p/purchases.json")
MAX_BYTES = 2_000_000

def require(ok, message):
    if not ok:
        raise ValueError(message)

def decimal_field(value):
    require(isinstance(value, str) and
            re.fullmatch(r"[0-9]{1,30}([.][0-9]{1,30})?", value) is not None,
            "Invalid decimal")
    return Decimal(value)

def validate(data):
    require(isinstance(data, dict), "Invalid snapshot")
    expected = {"format":"cryptopilot.htx.p2p-purchases.v1", "exchange":"HTX",
                "source":"historical_archive", "sync_status":"archive_only",
                "history_completeness":"unverified", "date_basis":"original_export",
                "net_receipt_verified":False}
    require(all(data.get(k) == v for k,v in expected.items()) and
            data.get("net_receipt_verified") is False, "Unexpected source metadata")
    prepared = datetime.fromisoformat(data["prepared_at"])
    require(prepared.tzinfo is not None, "Missing snapshot timezone")
    rows = data["orders"]
    require(isinstance(rows,list) and 0 < len(rows) <= 1000, "Invalid order count")
    ids, clean = set(), []
    with localcontext() as ctx:
        ctx.prec = 100
        total, qty = Decimal(0), Decimal(0)
        for row in rows:
            oid = row["order_id"]
            require(isinstance(oid,str) and 0 < len(oid) <= 128 and
                    oid == oid.strip() and oid not in ids, "Invalid or duplicate ID")
            ids.add(oid)
            dt = datetime.fromisoformat(row["source_time"])
            require(row["purchase_date"] == dt.date().isoformat() and
                    row["asset"] == "USDT" and row["payment_currency"] == "RUB",
                    "Unexpected date or currency")
            paid, amount, price, fee = (decimal_field(row[k]) for k in
                ("paid_rub","quantity_usdt","order_price_rub","fee_reported"))
            require(paid>0 and amount>0 and price>0 and fee==0 and
                    row["fee_currency"] is None, "Amounts or fees require review")
            require(abs(paid-amount*price)<=Decimal("0.01"), "Price mismatch")
            total += paid
            qty += amount
            # Explicit allowlist: no order IDs, counterparties, or payment details.
            clean.append({k:row[k] for k in ("asset","payment_currency","source_time",
                "purchase_date","paid_rub","quantity_usdt","order_price_rub",
                "fee_reported","fee_currency")})
        summary = {"purchase_count":len(clean), "paid_rub":format(total,"f"),
                   "order_quantity_usdt":format(qty,"f"),
                   "weighted_order_price_rub":format(total/qty,".6f"),
                   "reported_zero_fee_count":len(clean)}
        require(data["summary"] == summary, "Summary mismatch")
    clean.sort(key=lambda r:r["source_time"], reverse=True)
    return {**expected,"prepared_at":prepared.isoformat(),"orders":clean,"summary":summary}

def read_snapshot(path=SNAPSHOT, expected_sha=None):
    with Path(path).open("rb") as stream:
        raw = stream.read(MAX_BYTES+1)
    require(0 < len(raw) <= MAX_BYTES, "Invalid snapshot size")
    if expected_sha is not None:
        require(hashlib.sha256(raw).hexdigest()==expected_sha, "Snapshot SHA256 mismatch")
    return validate(json.loads(raw))

def make_router(authorize, path=SNAPSHOT):
    from fastapi import APIRouter, HTTPException, Request, Response
    router = APIRouter()
    @router.get("/p2p/purchases")
    def purchases(request: Request, response: Response):
        authorize(request)
        response.headers["Cache-Control"] = "no-store"
        try:
            return read_snapshot(path)
        except (OSError,ValueError,TypeError,KeyError,ArithmeticError):
            raise HTTPException(503,"P2P purchase journal unavailable",
                                headers={"Cache-Control":"no-store"}) from None
    return router

def self_test():
    import asyncio
    import copy
    import tempfile
    from fastapi import FastAPI, HTTPException
    row = {"order_id":"private-test-a","asset":"USDT","payment_currency":"RUB",
           "source_time":"2024-01-02T03:04:05","purchase_date":"2024-01-02",
           "paid_rub":"100","quantity_usdt":"1","order_price_rub":"100",
           "fee_reported":"0","fee_currency":None,"private_field":"do-not-return"}
    data = {"format":"cryptopilot.htx.p2p-purchases.v1","exchange":"HTX",
            "source":"historical_archive","sync_status":"archive_only",
            "history_completeness":"unverified","date_basis":"original_export",
            "net_receipt_verified":False,"prepared_at":"2026-12-28T00:00:00+00:00",
            "orders":[row,dict(row,order_id="private-test-b",paid_rub="180",
                               quantity_usdt="2",order_price_rub="90")],
            "summary":{"purchase_count":2,"paid_rub":"280","order_quantity_usdt":"3",
                       "weighted_order_price_rub":"93.333333","reported_zero_fee_count":2}}
    clean = validate(data)
    assert clean["summary"]==data["summary"]
    assert all("order_id" not in r and "private_field" not in r for r in clean["orders"])
    for field,value in (("order_id","private-test-a"),("fee_reported","1"),
                        ("quantity_usdt","0"),("order_price_rub","1"),
                        ("purchase_date","2024-03-01"),("asset","BTC")):
        bad=copy.deepcopy(data)
        bad["orders"][1][field]=value
        try:
            validate(bad)
        except ValueError:
            pass
        else:
            raise AssertionError("Invalid fixture accepted")
    bad=copy.deepcopy(data)
    bad["summary"]["paid_rub"]="1"
    try:
        validate(bad)
    except ValueError:
        pass
    else:
        raise AssertionError("Invalid summary accepted")
    # Use the actual service authorization function with only a synthetic token.
    import state_api
    with tempfile.TemporaryDirectory(prefix="cp-p2p-fixture-") as tmp:
        path=Path(tmp)/"purchases.json"
        token_path=Path(tmp)/"token"
        token="fixture-only-"+"x"*40
        token_path.write_text(token)
        state_api.TOKEN=token_path
        path.write_text(json.dumps(data))
        app=FastAPI()
        app.include_router(make_router(state_api.authorize,path))
        async def request(method="GET", supplied=None):
            url="/p2p/purchases"
            headers=[(b"host",b"isolated.test")]
            if supplied is not None:
                headers.append((b"x-cryptopilot-proxy",supplied.encode()))
            scope={"type":"http","asgi":{"version":"3.0","spec_version":"2.3"},
                   "http_version":"1.1","method":method,"scheme":"https",
                   "path":url,"raw_path":url.encode(),"query_string":b"",
                   "root_path":"","headers":headers,"client":("127.0.0.1",12345),
                   "server":("isolated.test",443)}
            sent=False
            output=[]
            async def receive():
                nonlocal sent
                if not sent:
                    sent=True
                    return {"type":"http.request","body":b"","more_body":False}
                return {"type":"http.disconnect"}
            async def send(message):
                output.append(message)
            await app(scope,receive,send)
            starts=[m for m in output if m["type"]=="http.response.start"]
            assert len(starts)==1
            raw=b"".join(m.get("body",b"") for m in output if m["type"]=="http.response.body")
            return starts[0]["status"],dict(starts[0]["headers"]),json.loads(raw)
        async def checks():
            assert (await request())[0]==403
            assert (await request(supplied="wrong"))[0]==403
            status,headers,body=await request(supplied=token)
            assert status==200 and headers[b"cache-control"]==b"no-store"
            assert body==clean
            assert (await request(method="POST",supplied=token))[0]==405
            path.write_text("{}")
            status,headers,_=await request(supplied=token)
            assert status==503 and headers[b"cache-control"]==b"no-store"
            path.unlink()
            assert (await request(supplied=token))[0]==503
        asyncio.run(checks())
    print("P2P API SELF-TEST: VALIDATION / AUTH / READ ONLY / FAILURE HANDLING OK")

if __name__=="__main__":
    import argparse
    import sys
    p=argparse.ArgumentParser()
    p.add_argument("--self-test",action="store_true")
    p.add_argument("--check-snapshot",type=Path)
    p.add_argument("--sha256")
    a=p.parse_args()
    try:
        if a.self_test and a.check_snapshot is None:
            sys.path.insert(0,"/opt/cryptopilot/source/backend")
            self_test()
        elif a.check_snapshot is not None and not a.self_test:
            require(bool(a.sha256 and re.fullmatch(r"[0-9a-f]{64}",a.sha256)),
                    "Pinned SHA256 required")
            data=read_snapshot(a.check_snapshot,a.sha256)
            for k,v in data["summary"].items():
                print(k.upper()+":",v)
            print("P2P SNAPSHOT VALIDATION: OK")
        else:
            p.error("Choose one test")
    except ModuleNotFoundError as exc:
        name = exc.name or "unknown"
        print("STOP: MISSING MODULE:", name if re.fullmatch(r"[a-zA-Z0-9_.]{1,120}",name) else "unknown")
        raise SystemExit(1) from None
    except Exception as exc:
        print("STOP:",type(exc).__name__)
        raise SystemExit(1) from None
