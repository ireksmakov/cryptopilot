#!/usr/bin/env python3
"""Stage a private, read-only HTX USDT/RUB purchase snapshot. No live deployment."""
import argparse
import hashlib
import json
import os
import re
import subprocess
import tempfile
from datetime import datetime, timezone
from decimal import Decimal, localcontext
from pathlib import Path

SQL = """
BEGIN READ ONLY;
SET LOCAL statement_timeout = '15s';
SELECT coalesce(jsonb_agg(jsonb_build_object(
 'order_id', record->>'order_id',
 'source_time', record->>'source_time',
 'paid_rub', record->>'total',
 'quantity_usdt', record->>'quantity',
 'price_rub', record->>'price',
 'fee', record->>'fee',
 'point_card', record->>'point_card'
 )), '[]'::jsonb)::text
FROM (
 SELECT record FROM cryptopilot_archive.htx_records
 WHERE category='completed_p2p'
 AND upper(record->>'side')='BUY'
 AND upper(record->>'asset')='USDT'
 AND upper(record->>'payment_currency')='RUB'
 AND upper(record->>'status')='COMPLETE'
 LIMIT 1001
) AS selected;
COMMIT;
"""

def require(condition, message):
    if not condition:
        raise ValueError(message)

def number(value):
    require(isinstance(value, str) and
            re.fullmatch(r"[0-9]{1,30}([.][0-9]{1,30})?", value) is not None,
            "Invalid decimal field")
    return Decimal(value)

def build(rows):
    require(isinstance(rows, list) and 0 < len(rows) <= 1000, "Invalid archive row count")
    ids, result = set(), []
    with localcontext() as ctx:
        ctx.prec = 100
        total, qty = Decimal(0), Decimal(0)
        for row in rows:
            oid = row["order_id"]
            require(isinstance(oid, str) and 0 < len(oid) <= 128 and
                    oid == oid.strip() and oid not in ids, "Invalid or duplicate order ID")
            ids.add(oid)
            dt = datetime.fromisoformat(row["source_time"])
            paid, amount, price, fee, points = (number(row[k]) for k in
                ("paid_rub", "quantity_usdt", "price_rub", "fee", "point_card"))
            require(paid > 0 and amount > 0 and price > 0, "Nonpositive trade value")
            require(fee == 0 and points == 0, "Nonzero fee or points require explicit review")
            require(abs(paid-amount*price) <= Decimal("0.01"), "Order price discrepancy")
            result.append({"order_id": oid, "asset": "USDT", "payment_currency": "RUB",
                           "source_time": dt.isoformat(), "purchase_date": dt.date().isoformat(),
                           "paid_rub": format(paid, "f"), "quantity_usdt": format(amount, "f"),
                           "order_price_rub": format(price, "f"), "fee_reported": format(fee, "f"),
                           "fee_currency": None})
            total += paid
            qty += amount
        result.sort(key=lambda r: (r["source_time"], r["order_id"]), reverse=True)
        return {"format": "cryptopilot.htx.p2p-purchases.v1", "exchange": "HTX",
                "source": "historical_archive", "sync_status": "archive_only",
                "history_completeness": "unverified", "date_basis": "original_export",
                "net_receipt_verified": False, "orders": result,
                "summary": {"purchase_count": len(result), "paid_rub": format(total, "f"),
                            "order_quantity_usdt": format(qty, "f"),
                            "weighted_order_price_rub": format(total/qty, ".6f"),
                            "reported_zero_fee_count": len(result)}}

def self_test():
    a = dict(order_id="test-a", source_time="2024-01-02T03:04:05",
             paid_rub="100", quantity_usdt="1", price_rub="100", fee="0", point_card="0")
    b = dict(a, order_id="test-b", source_time="2024-02-02T03:04:05",
             paid_rub="180", quantity_usdt="2", price_rub="90")
    d = build([a,b])
    assert d["summary"] == {"purchase_count": 2, "paid_rub": "280",
                            "order_quantity_usdt": "3", "weighted_order_price_rub": "93.333333",
                            "reported_zero_fee_count": 2}
    assert d["orders"][0]["order_id"] == "test-b"
    assert d["orders"][1]["purchase_date"] == "2024-01-02"
    assert d["orders"][0]["fee_currency"] is None and not d["net_receipt_verified"]
    for rows in ([a,a], [dict(a,fee="0.1")], [dict(a,point_card="1")],
                 [dict(a,quantity_usdt="0")], [dict(a,price_rub="50")],
                 [dict(a,fee=None)], [dict(a,source_time="invalid")], []):
        try:
            build(rows)
        except ValueError:
            continue
        raise AssertionError("Invalid fixture accepted")
    print("P2P SNAPSHOT SELF-TEST: 12 / 12 OK")

def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--self-test", action="store_true")
    args = parser.parse_args()
    self_test()
    if args.self_test:
        return
    require(os.geteuid() == 0, "Run as root")
    os.umask(0o077)
    result = subprocess.run(
        ["runuser","-u","postgres","--","psql","-X","-q","-w","-At",
         "-d","cryptopilot_db","-v","ON_ERROR_STOP=1"],
        input=SQL, text=True, capture_output=True, check=True, timeout=30, cwd="/")
    require(len(result.stdout) <= 2_000_000, "Archive query output too large")
    snapshot = build(json.loads(result.stdout))
    snapshot["prepared_at"] = datetime.now(timezone.utc).isoformat()
    raw = (json.dumps(snapshot, ensure_ascii=False, indent=2)+"\n").encode()
    out = Path(tempfile.mkdtemp(prefix="cryptopilot-p2p-stage-", dir="/root"))
    (out/"purchases.json").write_bytes(raw)
    digest = hashlib.sha256(raw).hexdigest()
    (out/"SHA256SUMS").write_text(digest+"  purchases.json\n", encoding="ascii")
    print("PRIVATE STAGING DIRECTORY:",out)
    for k,v in snapshot["summary"].items():
        print(k.upper()+":",v)
    print("SNAPSHOT SHA256:",digest)
    print("===== CP P2P PRIVATE SNAPSHOT READY =====")
    print("ARCHIVE ONLY; API SYNC AND NET RECEIPT NOT VERIFIED")
    print("NO PRODUCTION WRITES / API OR SERVICE CHANGES")

if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        # Never print raw personal rows or subprocess stderr.
        print("STOP:", type(exc).__name__)
        raise SystemExit(1) from None
