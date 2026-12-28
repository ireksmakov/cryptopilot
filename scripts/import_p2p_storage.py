#!/usr/bin/env python3
"""Stage-only persistent P2P import. No production writes."""
import argparse
import csv
import hashlib
import io
import json
import re
import subprocess
import sys
from datetime import datetime
from decimal import Decimal, localcontext
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))
from p2p_api import validate

def require(ok, message):
    if not ok:
        raise ValueError(message)

def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("archive", type=Path)
    p.add_argument("--sha256", required=True)
    a = p.parse_args()
    with a.archive.open("rb") as f:
        raw = f.read(2000001)
    require(0 < len(raw) <= 2000000, "Invalid archive size")
    require(re.fullmatch(r"[0-9a-f]{64}", a.sha256) and
            hashlib.sha256(raw).hexdigest() == a.sha256, "Archive hash mismatch")
    data = json.loads(raw)
    validate(data)
    rows = data["orders"]
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n", quoting=csv.QUOTE_ALL)
    with localcontext() as ctx:
        ctx.prec = 100
        for i, r in enumerate(rows, 1):
            dt = datetime.fromisoformat(r["source_time"])
            require(dt.utcoffset() is None, "Unexpected timezone")
            require(not any(c in r["order_id"] for c in "\r\n"), "Invalid ID")
            for k in ("paid_rub", "quantity_usdt", "order_price_rub"):
                d = Decimal(r[k])
                require(d.as_tuple().exponent >= -18 and d < Decimal(10)**20,
                        "Database precision exceeded")
            w.writerow([i, 1, "htx", r["order_id"], "buy", r["quantity_usdt"],
                        r["paid_rub"], "RUB", r["source_time"],
                        r["purchase_date"], r["order_price_rub"], "archive"])
        total = sum(Decimal(r["paid_rub"]) for r in rows)
        qty = sum(Decimal(r["quantity_usdt"]) for r in rows)
    schema = ""
    sql = """BEGIN;
DO $$
BEGIN
 IF current_database() <> 'cryptopilot_p2p_stage' THEN
   RAISE EXCEPTION 'Wrong database';
 END IF;
END $$;
LOCK TABLE public.users, public.portfolios, public.p2p_orders IN ACCESS EXCLUSIVE MODE;
DO $$
BEGIN
 IF (SELECT count(*) FROM public.users WHERE id=1) <> 1
 OR (SELECT count(*) FROM public.portfolios WHERE id=1 AND user_id=1) <> 1
 OR EXISTS (SELECT 1 FROM public.p2p_orders WHERE portfolio_id <> 1 OR portfolio_id IS NULL)
 OR (SELECT count(*) FROM public.owner_state) <> 1 THEN
   RAISE EXCEPTION 'Unexpected stage state';
 END IF;
END $$;
""" + schema + """


CREATE TEMP TABLE p2p_import (LIKE public.p2p_orders);
COPY p2p_import (id,portfolio_id,exchange,external_id,side,usdt_amount,
fiat_amount,fiat_currency,source_time,purchase_date,order_price_rub,data_source)
FROM STDIN WITH (FORMAT csv);
""" + buf.getvalue() + "\\.\n" + """
INSERT INTO public.p2p_orders (portfolio_id,exchange,external_id,side,usdt_amount,fiat_amount,fiat_currency,source_time,purchase_date,order_price_rub,data_source) SELECT portfolio_id,exchange,external_id,side,usdt_amount,fiat_amount,fiat_currency,source_time,purchase_date,order_price_rub,data_source FROM p2p_import
ON CONFLICT (portfolio_id,exchange,external_id) DO NOTHING;
DO $$
DECLARE n bigint;
BEGIN
 INSERT INTO public.p2p_orders (portfolio_id,exchange,external_id,side,usdt_amount,fiat_amount,fiat_currency,source_time,purchase_date,order_price_rub,data_source) SELECT portfolio_id,exchange,external_id,side,usdt_amount,fiat_amount,fiat_currency,source_time,purchase_date,order_price_rub,data_source FROM p2p_import
 ON CONFLICT (portfolio_id,exchange,external_id) DO NOTHING;
 GET DIAGNOSTICS n = ROW_COUNT;
 IF n <> 0 THEN RAISE EXCEPTION 'Duplicate import'; END IF;
END $$;
""" + f"""
DO $$
BEGIN
 IF (SELECT count(*) FROM public.p2p_orders) <> {len(rows)}
 OR (SELECT sum(fiat_amount) FROM public.p2p_orders) <> {total:f}
 OR (SELECT sum(usdt_amount) FROM public.p2p_orders) <> {qty:f}
 OR EXISTS (SELECT 1 FROM public.p2p_orders WHERE executed_at IS NOT NULL)
 THEN RAISE EXCEPTION 'Validation failed'; END IF;
END $$;
SELECT 'FINANCIAL AND REPEAT IMPORT VALIDATION: OK';

DO $$
BEGIN
    IF EXISTS (
        SELECT 1
        FROM p2p_import s
        LEFT JOIN public.p2p_orders t
          ON t.portfolio_id = s.portfolio_id
         AND t.exchange = s.exchange
         AND t.external_id = s.external_id
        WHERE t.id IS NULL
           OR t.side IS DISTINCT FROM s.side
           OR t.usdt_amount IS DISTINCT FROM s.usdt_amount
           OR t.fiat_amount IS DISTINCT FROM s.fiat_amount
           OR t.fiat_currency IS DISTINCT FROM s.fiat_currency
           OR t.source_time IS DISTINCT FROM s.source_time
           OR t.purchase_date IS DISTINCT FROM s.purchase_date
           OR t.order_price_rub IS DISTINCT FROM s.order_price_rub
           OR t.data_source IS DISTINCT FROM s.data_source
           OR t.executed_at IS NOT NULL
           OR t.fee_amount IS NOT NULL
           OR t.fee_currency IS NOT NULL
           OR t.exchange_status IS NOT NULL
           OR t.synced_at IS NOT NULL
    ) THEN
        RAISE EXCEPTION 'Archive row mismatch';
    END IF;

    IF (SELECT count(*) FROM p2p_import) <> 37
       OR (SELECT sum(fiat_amount) FROM p2p_import)
          IS DISTINCT FROM 52655.00::numeric
       OR (SELECT sum(usdt_amount) FROM p2p_import)
          IS DISTINCT FROM 543.547449::numeric
    THEN
        RAISE EXCEPTION 'Unexpected archive totals';
    END IF;
END $$;

SELECT 'ROW LEVEL VALIDATION: OK';
COMMIT;
SELECT 'P2P ROWS AFTER COMMIT: ' || count(*) FROM public.p2p_orders;
SELECT 'OWNER STATE ROWS: ' || count(*) FROM public.owner_state;
"""
    subprocess.run(["sudo", "-n", "-u", "postgres", "psql", "-X", "-At",
                    "-P", "pager=off", "-v", "ON_ERROR_STOP=1",
                    "-d", "cryptopilot_p2p_stage"], input=sql, text=True,
                   check=True, cwd="/tmp")
    print("P2P PERSISTENT IMPORT COMPLETE")

if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print("STOP:", type(exc).__name__, file=sys.stderr)
        sys.exit(1)
