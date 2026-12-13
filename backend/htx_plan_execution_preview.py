"""HTX execution discovery and explicitly approved private evidence storage. No exchange writes or plan attribution."""
import argparse
import hashlib
import hmac
import json
import sys
from contextlib import redirect_stdout
import re
import time
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D, localcontext

UTC = timezone.utc
ID = re.compile(r"[0-9]{1,40}")
ASSET = re.compile(r"[A-Z0-9]{1,32}")


class Review(ValueError):
    pass


def require(condition, message):
    if not condition:
        raise Review(message)


def dec(value):
    # Reject binary floats instead of silently treating them as exact evidence.
    require(isinstance(value, (str, int)) and not isinstance(value, bool),
            "unsupported numeric encoding")
    x = D(value)
    require(x.is_finite() and 0 <= x <= D("1e30")
            and x.as_tuple().exponent >= -30, "invalid numeric value")
    return x


def ident(value):
    require(isinstance(value, (str, int)) and not isinstance(value, bool)
            and ID.fullmatch(str(value)) is not None, "invalid identifier")
    return str(value)


def stamp(value):
    return datetime(1970, 1, 1, tzinfo=UTC) + timedelta(milliseconds=int(ident(value)))


def verify_order(asset, oid, rows, detail, spot_id, observed):
    symbol = asset.lower() + "usdt"
    require(ident(detail["id"]) == oid and detail["symbol"] == symbol, "order identity mismatch")
    if ident(detail["account-id"]) != spot_id:
        return None
    require(str(detail["type"]).startswith("buy-"), "order is not a buy")
    require(detail["state"] in ("filled", "partial-canceled"), "order not terminal")
    require(bool(rows), "no executions")
    with localcontext() as ctx:
        ctx.prec = 100
        out, seen, coins = [], set(), set()
        for row in rows:
            fid = ident(row["id"])
            require(fid not in seen and ident(row["order-id"]) == oid
                    and row["symbol"] == symbol and str(row["type"]).startswith("buy-"),
                    "execution identity mismatch")
            seen.add(fid)
            when = stamp(row["created-at"])
            require(when <= observed, "future execution")
            q, price, fee = (dec(row[k]) for k in ("filled-amount", "price", "filled-fees"))
            coin = str(row.get("fee-currency") or "").upper()
            require(q > 0 and price > 0 and coin in (asset, "USDT"), "unsupported fee or fill")
            require(not row.get("fee-deduct-currency")
                    and dec(row.get("filled-points") or 0) == 0, "fee deduction requires review")
            require(coin != asset or fee < q, "invalid net quantity")
            coins.add(coin)
            cash = q * price
            require(0 < cash <= D("1e30"), "quote value outside storage bounds")
            out.append((fid, oid, asset, when, q, price, cash, fee, coin))
        require(len(coins) == 1, "mixed fee currencies")
        require(sum(x[4] for x in out) == dec(detail["field-amount"]), "incomplete executions")
        # No allocation of a rounded order total across fills at this stage.
        require(sum(x[6] for x in out) == dec(detail["field-cash-amount"]), "quote rounding or mismatch")
        require(sum(x[7] for x in out) == dec(detail["field-fees"]), "fee total mismatch")
    return out


def read_scope(cutoff):
    from state_api import DSN
    import psycopg
    with psycopg.connect(DSN) as conn, conn.cursor() as cur:
        cur.execute("SET TRANSACTION READ ONLY")
        cur.execute("SET LOCAL statement_timeout = '5s'")
        cur.execute("SELECT created_at, snapshot->'purchases' FROM cryptopilot_planning.topup_plans WHERE created_at >= %s ORDER BY created_at LIMIT 101", (cutoff,))
        plans = cur.fetchall()
        require(len(plans) <= 100, "too many recent plans")
        cur.execute("SELECT count(*) FROM cryptopilot_planning.topup_plans WHERE created_at < %s", (cutoff,))
        older = cur.fetchone()[0]
    scope = {}
    for created, purchases in plans:
        require(isinstance(purchases, list) and bool(purchases), "invalid saved plan")
        for p in purchases:
            asset = p["asset"]
            require(isinstance(asset, str) and ASSET.fullmatch(asset)
                    and asset not in ("USDT", "RUB"), "invalid plan asset")
            scope[asset] = min(created, scope.get(asset, created))
    require(len(scope) <= 25, "too many pairs")
    return len(plans), older, scope


def run(days, evidence=None):
    from htx_private import ACCOUNTS, private_get, match_history
    started = datetime.now(UTC)
    cutoff = started - timedelta(days=days)
    count, older, scope = read_scope(cutoff)
    print("Recent saved plans:", count, flush=True)
    print("Older plans outside scope:", older, flush=True)
    print("Scope UTC:", cutoff.isoformat(), "to", started.isoformat(), flush=True)
    print("Pairs:", ", ".join(sorted(scope)) or "none", flush=True)
    if evidence is not None:
        evidence.update(format="cryptopilot.htx.execution-evidence.v1",
                        cutoff=cutoff.isoformat(), started=started.isoformat(), fills=[])
    if not scope:
        print("NO RECENT PLANS; no exchange scan")
        return 0
    accounts = private_get(ACCOUNTS)
    spot = [ident(a["id"]) for a in accounts if a.get("type") == "spot" and a.get("state") == "working"]
    require(len(spot) == 1, "expected exactly one working spot account")
    verified, reviews, skipped, seen = [], 0, 0, set()
    for asset, earliest in sorted(scope.items()):
        # One extra day provides a boundary buffer for complete orders.
        rows = match_history(asset.lower()+"usdt", days+1)
        groups = defaultdict(list)
        for row in rows:
            groups[ident(row["order-id"])].append(row)
        candidate_orders = 0
        for oid, fills in groups.items():
            if not any(earliest <= stamp(f["created-at"]) <= started
                       and str(f["type"]).startswith("buy-") for f in fills):
                continue
            candidate_orders += 1
            if candidate_orders > 200:
                raise Review("candidate order safety limit")
            detail = private_get("/v1/order/orders/"+oid)
            time.sleep(0.35)
            try:
                result = verify_order(asset, oid, fills, detail, spot[0], datetime.now(UTC))
                if result is None:
                    skipped += 1
                    continue
                require(not any(x[0] in seen for x in result), "duplicate execution across pairs")
                seen.update(x[0] for x in result)
                # Retain only executions within the fixed scan and plan time boundary.
                verified.extend(x for x in result if earliest <= x[3] <= started)
            except Review as exc:
                reviews += 1
                print(asset, "ORDER_REVIEW:", str(exc), flush=True)
        print(asset, "candidate orders:", candidate_orders, flush=True)
    print("===== EXECUTION EVIDENCE PREVIEW =====")
    for fid, oid, asset, when, q, price, cash, fee, coin in sorted(verified, key=lambda x:(x[3],x[0])):
        print(f"{asset} | {when.isoformat()} | fill {fid} | order {oid} | qty {q:f} | price {price:f} | quote {cash:f} USDT | fee {fee:f} {coin}")
    print("Verified candidate fills:", len(verified))
    print("Orders requiring review:", reviews)
    print("Other accounts skipped:", skipped)
    print("No attribution, no database writes, no exchange orders")
    print("Scope is recent saved-plan pairs only; not complete account history")
    print("EXECUTION PREVIEW:", "REVIEW REQUIRED" if reviews else "OK")
    if evidence is not None and not reviews:
        evidence["fills"] = [[fid, oid, asset, when.isoformat(),
                              format(q,"f"), format(price,"f"), format(cash,"f"),
                              format(fee,"f"), coin]
                             for fid, oid, asset, when, q, price, cash, fee, coin in verified]
    return 2 if reviews else 0


def self_test():
    observed = datetime(2026, 1, 1, tzinfo=UTC)
    r = {"id":"1","order-id":"2","symbol":"btcusdt","type":"buy-market",
         "created-at":str(int(observed.timestamp())*1000-1),
         "filled-amount":"0.00123456789123456","price":"50000",
         "filled-fees":"0.000001","fee-currency":"btc"}
    d = {"id":"2","account-id":"3","symbol":"btcusdt","type":"buy-market",
         "state":"filled","field-amount":r["filled-amount"],
         "field-cash-amount":"61.728394561728","field-fees":r["filled-fees"]}
    assert verify_order("BTC","2",[r],d,"3",observed)[0][6] == D(d["field-cash-amount"])
    assert verify_order("BTC","2",[r],d,"4",observed) is None
    for rows, detail in [([r,r],d), ([r],{**d,"field-cash-amount":"61.72839456"}),
                         ([r],{**d,"state":"partial-filled"}),
                         ([{**r,"filled-points":"1"}],d),
                         ([{**r,"fee-currency":"HTX"}],d),
                         ([{**r,"price":50000.0}],d)]:
        try:
            verify_order("BTC","2",rows,detail,"3",observed)
        except Review:
            pass
        else:
            raise AssertionError("invalid evidence accepted")
    print("EXECUTION PREVIEW SELF TEST: OK")



def utc_value(value):
    require(isinstance(value, str) and len(value) <= 40, "invalid timestamp")
    x = datetime.fromisoformat(value)
    require(x.tzinfo is not None and x.utcoffset() == timedelta(0), "UTC required")
    return x


def evidence_rows(doc, now):
    require(isinstance(doc, dict) and doc.get("format") == "cryptopilot.htx.execution-evidence.v1",
            "unsupported evidence format")
    cutoff, started, completed = (utc_value(doc[k]) for k in ("cutoff","started","completed"))
    require(timedelta(days=1) <= started-cutoff <= timedelta(days=7)
            and started <= completed <= now
            and completed-started <= timedelta(hours=2)
            and now-completed <= timedelta(minutes=10), "stale or invalid scan")
    rows = doc["fills"]
    require(isinstance(rows,list) and len(rows)<=10000, "invalid evidence size")
    result, seen = [], set()
    for row in rows:
        require(isinstance(row,list) and len(row)==9, "invalid evidence row")
        fid, oid = ident(row[0]), ident(row[1])
        asset, when, coin = row[2], utc_value(row[3]), row[8]
        require(isinstance(asset,str) and ASSET.fullmatch(asset)
                and asset not in ("USDT","RUB") and coin in (asset,"USDT"),
                "invalid evidence asset")
        require(fid not in seen and cutoff <= when <= started, "duplicate or out-of-scope fill")
        seen.add(fid)
        q, price, cash, fee = (dec(str(v).rstrip("0").rstrip(".") if isinstance(v,str)
                                   and "." in v else v) for v in row[4:8])
        with localcontext() as ctx:
            ctx.prec = 100
            require(q>0 and price>0 and cash==q*price and cash>0
                    and (coin!=asset or fee<q), "invalid execution arithmetic")
        result.append((fid,oid,asset,when,q,price,cash,fee,coin))
    return cutoff, result


def insert_rows(cur, rows, temporary=False):
    # Table names are fixed literals; no input is interpolated into SQL.
    table = "pg_temp.execution_test" if temporary else "cryptopilot_execution.fills"
    fields = ("execution_id,order_id,asset,executed_at,gross_qty,price_usdt,"
              "quote_amount_usdt,fee_qty,fee_asset")
    inserted = existing = 0
    for row in rows:
        cur.execute(f"INSERT INTO {table} ({fields},source) "
                    "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,'authenticated_htx_api') "
                    "ON CONFLICT (execution_id) DO NOTHING RETURNING execution_id", row)
        if cur.fetchone():
            inserted += 1
        else:
            cur.execute(f"SELECT {fields},source,exchange,account_kind,side,quote_asset "
                        f"FROM {table} WHERE execution_id=%s", (row[0],))
            require(cur.fetchone()==(*row,"authenticated_htx_api","HTX","spot","buy","USDT"),
                    "existing execution differs; entire batch rejected")
            existing += 1
    return inserted, existing


def load_evidence(approved_digest=None):
    """Rollback by default; explicitly approved fresh evidence may be committed."""
    import psycopg
    raw = sys.stdin.buffer.read(8*1024*1024+1)
    require(len(raw)<=8*1024*1024, "evidence too large")
    if approved_digest is not None:
        require(hmac.compare_digest(hashlib.sha256(raw).hexdigest(), approved_digest),
                "approved evidence digest mismatch")
    cutoff, rows = evidence_rows(json.loads(raw), datetime.now(UTC))
    with psycopg.connect("dbname=cryptopilot_db user=postgres host=/var/run/postgresql connect_timeout=3") as conn:
        committed = False
        try:
            with conn.cursor() as cur:
                cur.execute("SET LOCAL lock_timeout='5s'")
                cur.execute("SET LOCAL statement_timeout='30s'")
                cur.execute("SELECT current_user")
                require(cur.fetchone()[0]=="postgres", "administrator required")
                cur.execute("LOCK TABLE cryptopilot_execution.fills IN SHARE ROW EXCLUSIVE MODE")
                cur.execute("SELECT NOT has_schema_privilege('cryptopilot','cryptopilot_execution','USAGE,CREATE')")
                require(cur.fetchone()[0], "execution schema access changed")
                cur.execute("""SELECT NOT EXISTS (
                    SELECT 1 FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
                    WHERE n.nspname='cryptopilot_execution' AND c.relkind='r'
                      AND has_table_privilege('cryptopilot',c.oid,
                          'SELECT,INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER'))""")
                require(cur.fetchone()[0], "execution table privileges changed")
                # Test real database constraints and retry/conflict handling using a temporary clone.
                cur.execute("CREATE TEMP TABLE execution_test (LIKE cryptopilot_execution.fills INCLUDING ALL) ON COMMIT DROP")
                example = ("1","2","BTC",datetime.now(UTC)-timedelta(seconds=1),
                           D("0.000123456789123456"),D("50000"),D("6.1728394561728"),
                           D("0.000000123456789123"),"BTC")
                require(insert_rows(cur,[example],True)==(1,0), "test insert failed")
                require(insert_rows(cur,[example],True)==(0,1), "test retry failed")
                try:
                    insert_rows(cur,[(*example[:-1],"USDT")],True)
                except Review:
                    pass
                else:
                    raise Review("test conflict accepted")
                print("Temporary precision / retry / conflict test: OK",flush=True)
                for row in rows:
                    cur.execute("""SELECT EXISTS (
                        SELECT 1 FROM cryptopilot_planning.topup_plans p
                        CROSS JOIN LATERAL jsonb_array_elements(p.snapshot->'purchases') item
                        WHERE p.created_at >= %s AND p.created_at <= %s
                          AND item->>'asset'=%s)""",(cutoff,row[3],row[2]))
                    require(cur.fetchone()[0], "no eligible saved plan for fill")
                cur.execute("SELECT count(*) FROM cryptopilot_execution.fills")
                before = cur.fetchone()[0]
                inserted, existing = insert_rows(cur,rows)
                require(insert_rows(cur,rows)==(0,len(rows)), "real batch retry failed")
                print("Stored fills before:",before)
                print("Verified input fills:",len(rows))
                print("Would insert:",inserted)
                print("Already stored:",existing)
                cur.execute("SELECT count(*) FROM cryptopilot_execution.fills")
                require(cur.fetchone()[0]==before+inserted, "unexpected stored fill count")
                # Revalidate freshness after lock acquisition and all checks.
                if approved_digest is not None:
                    evidence_rows(json.loads(raw), datetime.now(UTC))
            if approved_digest is not None and inserted:
                conn.commit()
                committed = True
        finally:
            if not committed:
                conn.rollback()
    if approved_digest is None:
        print("EXECUTION STORAGE ROLLBACK: OK")
        print("No permanent writes; no plan attribution; no exchange orders")
    else:
        print("EXECUTION EVIDENCE SAVE: OK")
        print("New stored fills:", inserted)
        print("Already stored fills:", existing)
        print("No plan attribution, no portfolio postings, no exchange orders")
    return 0



def match_candidates(plans, fills, links, cancelled):
    """Whole-fill candidates only; never infer owner intent from timing."""
    result = []
    for row in sorted(fills, key=lambda x: (x[3], x[0])):
        fid, oid, asset, when = row[:4]
        eligible = sorted(str(pid) for pid, created, assets in plans
                          if created <= when and asset in assets
                          and str(pid) not in cancelled)
        linked = links.get(fid)
        status = ("OWNER_CONFIRMED" if linked is not None else
                  "NO_CANDIDATE" if not eligible else
                  "SINGLE_CANDIDATE" if len(eligible) == 1 else "AMBIGUOUS")
        result.append((row, status, eligible, linked))
    return result


def matching_self_test():
    t = datetime(2026,1,1,tzinfo=UTC)
    plans = [("a",t,{"BTC"}),("b",t+timedelta(seconds=2),{"BTC","ETH"}),
             ("c",t,{"SOL"}),("d",t,{"BTC"})]
    def fill(fid, asset, seconds):
        return (fid,"10",asset,t+timedelta(seconds=seconds))
    out = match_candidates(plans,[fill("1","BTC",-1),fill("2","BTC",1),
        fill("3","BTC",3),fill("4","SOL",3),fill("5","ETH",3)],
        {"5":"b"},{"c","d"})
    assert [x[1] for x in out] == ["NO_CANDIDATE","SINGLE_CANDIDATE",
        "AMBIGUOUS","NO_CANDIDATE","OWNER_CONFIRMED"]
    assert out[1][2]==["a"] and out[2][2]==["a","b"] and out[4][3]=="b"
    print("MATCHING SELF TEST: OK")


def match_preview():
    import psycopg
    raw = sys.stdin.buffer.read(8*1024*1024+1)
    require(len(raw)<=8*1024*1024, "evidence too large")
    doc = json.loads(raw)
    cutoff, incoming = evidence_rows(doc, datetime.now(UTC))
    started = utc_value(doc["started"])
    with psycopg.connect("dbname=cryptopilot_db user=postgres host=/var/run/postgresql connect_timeout=3") as conn:
        with conn.cursor() as cur:
            cur.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            cur.execute("SET LOCAL statement_timeout='10s'")
            cur.execute("SELECT current_user")
            require(cur.fetchone()[0]=="postgres", "administrator required")
            cur.execute("""SELECT plan_id, created_at, snapshot->'purchases'
                FROM cryptopilot_planning.topup_plans
                WHERE created_at <= %s ORDER BY created_at,plan_id LIMIT 1001""",(started,))
            plans = cur.fetchall()
            require(len(plans)<=1000, "plan history safety limit")
            parsed = []
            for pid, created, purchases in plans:
                require(isinstance(purchases,list) and bool(purchases), "invalid plan purchases")
                assets = [p["asset"] for p in purchases]
                require(all(isinstance(a,str) and ASSET.fullmatch(a) for a in assets)
                        and len(set(assets))==len(assets), "invalid plan assets")
                parsed.append((pid,created,set(assets)))
            cur.execute("SELECT plan_id FROM cryptopilot_execution.plan_cancellations")
            cancelled = {str(x[0]) for x in cur.fetchall()}
            cur.execute("""SELECT execution_id,order_id,asset,executed_at,gross_qty,
                price_usdt,quote_amount_usdt,fee_qty,fee_asset
                FROM cryptopilot_execution.fills
                WHERE executed_at BETWEEN %s AND %s LIMIT 10001""",(cutoff,started))
            stored = cur.fetchall()
            require(len(stored)<=10000, "stored fill safety limit")
            by_id = {x[0]:x for x in stored}
            for row in incoming:
                require(any(cutoff<=created<=row[3] and row[2] in assets
                            for _,created,assets in parsed), "fresh fill has no scan-scope plan")
                if row[0] in by_id:
                    require(by_id[row[0]]==row, "stored evidence conflict")
                else:
                    # Check IDs outside the requested time range as well.
                    cur.execute("SELECT EXISTS (SELECT 1 FROM cryptopilot_execution.fills WHERE execution_id=%s)",(row[0],))
                    require(not cur.fetchone()[0], "stored evidence outside scope conflicts")
                    by_id[row[0]]=row
            require(len(by_id)<=10000, "combined fill safety limit")
            cur.execute("""SELECT l.execution_id,l.plan_id
                FROM cryptopilot_execution.plan_fill_links l
                JOIN cryptopilot_execution.fills f USING(execution_id)
                WHERE f.executed_at BETWEEN %s AND %s""",(cutoff,started))
            links = {fid:str(pid) for fid,pid in cur.fetchall()}
            result = match_candidates(parsed,by_id.values(),links,cancelled)
    print("===== PLAN MATCHING PREVIEW =====")
    print("Scope UTC:",cutoff.isoformat(),"to",started.isoformat())
    print("Plans considered:",len(parsed))
    print("Cancelled plans excluded from new candidates:",sum(str(p[0]) in cancelled for p in parsed))
    print("Fresh verified fills:",len(incoming))
    print("Stored fills in scope:",len(stored))
    counts = defaultdict(int)
    for row,status,eligible,linked in result:
        counts[status]+=1
        print(row[2],"fill",row[0],"order",row[1],row[3].isoformat(),
              "quote USDT",format(row[6],"f"),status,
              "candidate plans",",".join(eligible) or "-",
              "confirmed plan",linked or "-")
    for status in ("NO_CANDIDATE","SINGLE_CANDIDATE","AMBIGUOUS","OWNER_CONFIRMED"):
        print(status+":",counts[status])
    print("Candidate status is not confirmation; no amount or time heuristic approves a link.")
    print("Recent scoped evidence only; older plans considered for ambiguity, not fully scanned.")
    print("No database writes, no plan attribution, no exchange orders.")
    print("PLAN MATCHING PREVIEW: OK")
    return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--days", type=int, choices=range(1,8), default=2)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--self-test", action="store_true")
    mode.add_argument("--evidence-json", action="store_true")
    mode.add_argument("--load-evidence", action="store_true")
    mode.add_argument("--match-preview", action="store_true")
    mode.add_argument("--save-evidence", metavar="APPROVED_SHA256",
                      help="Explicitly commit the exact fresh, privately collected evidence on stdin")
    args = parser.parse_args()
    if args.self_test:
        self_test()
        matching_self_test()
        return 0
    try:
        if args.match_preview:
            return match_preview()
        if args.load_evidence:
            return load_evidence()
        if args.save_evidence is not None:
            require(re.fullmatch(r"[a-f0-9]{64}", args.save_evidence) is not None,
                    "invalid approved SHA256")
            return load_evidence(args.save_evidence)
        if args.evidence_json:
            evidence = {}
            with redirect_stdout(sys.stderr):
                rc = run(args.days,evidence)
            if rc == 0:
                evidence["completed"] = datetime.now(UTC).isoformat()
                print(json.dumps(evidence,separators=(",",":")))
            return rc
        return run(args.days)
    except Review as exc:
        print("PREVIEW STOPPED:", str(exc), file=sys.stderr)
    except Exception as exc:
        # Never output signed requests, credentials, raw API payloads or DB DSN.
        print("PREVIEW STOPPED:", type(exc).__name__, file=sys.stderr)
    print("Operation incomplete; no plan attribution or exchange orders. Verify storage status before retry.", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
