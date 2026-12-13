"""Read-only overlap audit: archive executions, API orders and staged inventory.
Never posts transactions. Even a clean result is not merge approval.
Evidence SQL rolls back by default; explicit persistence writes only provisional links.
"""
import argparse
import json
import sys
from contextlib import redirect_stdout
import math
from collections import Counter, defaultdict
from datetime import datetime, timezone
from decimal import Decimal as D, localcontext

import psycopg
from state_api import DSN, State
from htx_archive_preview import load_archive, fill_groups, utc, MSK, dec, require
from htx_journal_preview import journal
from htx_private import ACCOUNTS, private_get, match_history, spot_balances
from htx_sync import build_trade, same_trade
from htx_ledger_preview import TOL

ZERO = D(0)

def snapshot():
    with psycopg.connect(DSN) as conn:
        with conn.cursor() as cur:
            cur.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            cur.execute("SELECT revision, payload FROM owner_state WHERE id=1")
            revision, payload = cur.fetchone()
            state = State.model_validate(payload)
            cur.execute("""SELECT asset, before_trade_at, quantity, cost_usdt, cost_rub, status
                           FROM opening_balances WHERE exchange='HTX' ORDER BY asset""")
            openings = cur.fetchall()
    return revision, state.tx, openings

def api_signature(r):
    return (dec(r["filled-amount"]), dec(r["price"]), dec(r["filled-fees"]),
            str(r["fee-currency"]).upper())

def archive_signature(r):
    return (dec(r["volume"]), dec(r["price"]), dec(r["fee_amount"]),
            str(r["fee_currency"]).upper())

def fill_match_kind(api_rows, archive_rows):
    """Classify provisional evidence; never alter source prices or ledger data."""
    a = list(map(api_signature, api_rows))
    b = list(map(archive_signature, archive_rows))
    if a and Counter(a) == Counter(b):
        return "exact"
    # No fuzzy matching of multi-fill orders or of quantities/fees.
    if len(a) != 1 or len(b) != 1:
        return None
    qty, price, fee, currency = a[0]
    aq, ap, af, ac = b[0]
    if (qty, fee, currency) != (aq, af, ac):
        return None
    if not all(v.is_finite() for v in (qty, price, fee, ap)):
        return None
    if qty <= 0 or price <= 0 or ap <= 0 or fee < 0:
        return None
    p, q = float(price), float(ap)
    if not (math.isfinite(p) and math.isfinite(q) and p > 0 and q > 0):
        return None
    # Require equal or adjacent binary64 representations, with independent
    # absolute decimal bounds on both price and extended quote amount.
    if q not in (p, math.nextafter(p, math.inf), math.nextafter(p, -math.inf)):
        return None
    delta = abs(ap - price)
    if delta > min(D("1e-10"), 2 * D.from_float(math.ulp(p))):
        return None
    if qty * delta > D("1e-12"):
        return None
    return "price_rounding_candidate"


def prefix_quantity(rows, asset, before):
    return sum((dec(l["delta"]) for r in rows if r["utc"] is not None
                and utc(r["utc"]) < before for l in r["legs"]
                if l["asset"] == asset), ZERO)

def audit(data, days, evidence=None):
    rows, expected, minima = journal(data, True)
    revision, tx, openings = snapshot()
    stored = [t for t in tx if t.exchange == "HTX" and t.type in ("buy","sell")]
    groups = fill_groups(data)
    accounts = private_get(ACCOUNTS)
    spot = [str(a["id"]) for a in accounts if a.get("type") == "spot"
            and a.get("state") == "working"]
    require(len(spot)==1,"Expected one active spot account")
    live_before = spot_balances()
    issues = []
    used = set()
    seen_exec = set()
    matched = 0
    evidence_rows = []
    rounding_matches = 0
    print("Database revision:", revision, flush=True)
    print("Working transactions:", len(tx))
    print("HTX spot orders in working ledger:", len(stored))
    print("Archive spot executions:", len(data["records"]["exchange"]))
    print("===== ORDER / EXECUTION OVERLAP =====", flush=True)
    for asset in sorted({t.asset for t in stored}):
        fills = defaultdict(list)
        for f in match_history(asset.lower()+"usdt",days):
            fills[str(f["order-id"])].append(f)
        for t in (t for t in stored if t.asset==asset):
            try:
                current = fills.get(t.id, [])
                require(bool(current),"Order executions unavailable in scan")
                detail = private_get("/v1/order/orders/"+t.id)
                verified = build_trade(t.id,asset,current,detail,spot[0])
                require(same_trade(t,verified),"Stored order differs from API")
                key = (asset,t.type,utc(t.date,MSK))
                candidate = groups.get(key,[])
                require(bool(candidate),"Archive group unavailable")
                require(sum(1 for old in stored if (old.asset,old.type,utc(old.date,MSK))==key)==1,
                        "Multiple working orders in archive group")
                require(all(not r.get("fee_discount_currency") and
                            dec(r.get("fee_point_volume") or 0)==0 for r in candidate),
                        "Archive fee discount requires review")
                ids = {r["source_record_id"] for r in candidate}
                eids = {str(f["id"]) for f in current}
                require(not ids & used and not eids & seen_exec,"Overlapping evidence")
                require(len(ids)==len(candidate) and len(eids)==len(current),
                        "Duplicate source or execution IDs")
                kind = fill_match_kind(current, candidate)
                require(kind is not None, "Exact fill multiset differs; manual review")
                used.update(ids)
                seen_exec.update(eids)
                matched += 1
                evidence_rows.append({"order_id":t.id,"asset":asset,"side":t.type,
                    "utc":key[2].isoformat(),"match_kind":kind,"api_fill_count":len(current),
                    "source_ids":sorted(ids),"observed_at":datetime.now(timezone.utc).isoformat()})
                if kind == "price_rounding_candidate":
                    rounding_matches += 1
                    qty, price, _, _ = api_signature(current[0])
                    _, archive_price, _, _ = archive_signature(candidate[0])
                    print(asset,t.id,"fills",len(current),
                          "API verified; PROVISIONAL PRICE ROUNDING MATCH",
                          "price delta", archive_price-price,
                          "quote delta", qty*(archive_price-price), flush=True)
                else:
                    print(asset,t.id,"fills",len(current),"API verified; archive multiset match",flush=True)
            except Exception as exc:
                # Avoid printing upstream response or credential-bearing URLs.
                reason = str(exc) if type(exc) is ValueError else type(exc).__name__
                print("REVIEW:",asset,t.id,reason,flush=True)
                issues.append("order")
    print("Matched working orders:",matched)
    print("Exact matches:",matched-rounding_matches)
    print("Provisional price rounding matches:",rounding_matches)
    print("Archive fills covered provisionally:",len(used))
    print("Other archive fills:",len(data["records"]["exchange"])-len(used))
    print("===== STAGED OPENING OVERLAP =====")
    for asset,before,qty,cost_usdt,cost_rub,status in openings:
        prefix=prefix_quantity(rows,asset,before)
        ok=(abs(prefix-qty)<=TOL and cost_usdt is None and cost_rub is None
            and status=="review_required")
        print(asset,"archive before opening",prefix,"staged",qty,"delta",prefix-qty,
              "MATCH" if ok else "REVIEW")
        if not ok:
            issues.append("opening")
    print("===== LIVE BALANCE AND CONCURRENT CHANGE CHECK =====")
    live_after=spot_balances()
    for a in sorted(set(expected)|set(live_before)|set(live_after)):
        first=sum(live_before.get(a,{}).values(),ZERO)
        last=sum(live_after.get(a,{}).values(),ZERO)
        if first!=last or abs(last-expected.get(a,ZERO))>TOL:
            print("REVIEW:",a,"live changed or archive delta exceeds tolerance")
            issues.append("balance")
    revision2,tx2,openings2=snapshot()
    stable=(tx==tx2 and openings==openings2)
    print("Trade and opening records unchanged during audit:",stable)
    print("Final database revision:",revision2)
    if not stable:
        issues.append("concurrent change")
    print("Archive journal review rows:",sum(r["review"] is not None for r in rows))
    print("Overlap / concurrency issues:",len(issues))
    print("Archive rows have no execution IDs; all matches remain provisional evidence.")
    print("Price rounding candidates do not change source prices or authorize import.")
    print("Do not add matched fills or staged openings again to archive-derived holdings.")
    print("Unresolved movements, P2P links and fee aliases remain subject to review.")
    print("No database or exchange writes. No import approval.")
    print("MERGE PREFLIGHT:", "REVIEW REQUIRED" if issues else "OVERLAP CHECK OK")
    if evidence is not None and not issues:
        require(revision == revision2,"Revision changed during evidence collection")
        evidence.update(revision=revision2, working_count=len(tx2), orders=evidence_rows)
    return 2 if issues else 0

def self_test():
    sample={"volume":"0.02","price":"10","fee_amount":"0.001","fee_currency":"btc"}
    api={"filled-amount":"0.020","price":"10.0","filled-fees":"0.001","fee-currency":"BTC"}
    require(archive_signature(sample)==api_signature(api),"Decimal signature")
    require(Counter([archive_signature(sample)]*2)!=Counter([api_signature(api)]),"Multiplicity check")
    require(fill_match_kind([api],[sample])=="exact","Exact match classification")
    synthetic_api = dict(api, price="12345.67")
    synthetic_archive = dict(sample, price="12345.670000000002")
    require(fill_match_kind([synthetic_api],[synthetic_archive])=="price_rounding_candidate",
            "Adjacent binary64 price candidate")
    require(fill_match_kind([synthetic_api],[dict(synthetic_archive,volume="0.0200000001")]) is None,
            "Quantity mismatch rejected")
    require(fill_match_kind([synthetic_api],[dict(synthetic_archive,fee_amount="0.0010000001")]) is None,
            "Fee mismatch rejected")
    require(fill_match_kind([synthetic_api],[dict(synthetic_archive,fee_currency="USDT")]) is None,
            "Fee currency mismatch rejected")
    require(fill_match_kind([synthetic_api],[dict(synthetic_archive,price="12345.68")]) is None,
            "Real price mismatch rejected")
    require(fill_match_kind([synthetic_api]*2,[synthetic_archive]*2) is None,
            "Multi-fill rounding rejected")
    require(fill_match_kind([dict(synthetic_api, **{"filled-amount":"1000"})],
                            [dict(synthetic_archive,volume="1000")]) is None,
            "Quote delta bound enforced")
    require(fill_match_kind([dict(api,price="1234567.89")],
                            [dict(sample,price=str(math.nextafter(1234567.89, math.inf)))]) is None,
            "Absolute price delta bound enforced")
    print("PRICE ROUNDING SELF TEST: OK")
    before=datetime(2026,1,2,tzinfo=timezone.utc)
    rows=[{"utc":"2026-01-01T00:00:00+00:00","legs":[{"asset":"BTC","delta":"0.1"}]},
          {"utc":"2026-01-02T00:00:00+00:00","legs":[{"asset":"BTC","delta":"0.2"}]}]
    require(prefix_quantity(rows,"BTC",before)==D("0.1"),"Exclusive opening cutoff")
    print("MERGE PREFLIGHT SELF TEST: OK")

EVIDENCE_SQL = r"""
BEGIN ISOLATION LEVEL REPEATABLE READ;
SET LOCAL lock_timeout = '5s';
SET LOCAL statement_timeout = '30s';
LOCK TABLE owner_state IN SHARE MODE;
LOCK TABLE cryptopilot_journal_review.runs,
    cryptopilot_journal_review.events,
    cryptopilot_journal_review.order_evidence,
    cryptopilot_journal_review.order_links IN SHARE ROW EXCLUSIVE MODE;
CREATE TEMP TABLE evidence_input (payload jsonb NOT NULL) ON COMMIT DROP;
INSERT INTO evidence_input VALUES
    (convert_from(decode('__PAYLOAD_HEX__','hex'),'UTF8')::jsonb);
CREATE TEMP TABLE target_runs ON COMMIT DROP AS
SELECT r.run_id,r.scenario FROM cryptopilot_journal_review.runs r
CROSS JOIN evidence_input i
WHERE r.exchange='HTX' AND r.status='review_only'
  AND r.archive_sha256=i.payload->>'archive_sha256';
CREATE TEMP TABLE evidence_orders ON COMMIT DROP AS
SELECT o.* FROM evidence_input i CROSS JOIN LATERAL
jsonb_to_recordset(i.payload->'orders') AS o(
    order_id text, asset text, side text, utc timestamptz,
    match_kind text, api_fill_count int, source_ids jsonb, observed_at timestamptz);
CREATE TEMP TABLE evidence_links ON COMMIT DROP AS
SELECT o.order_id,o.utc,o.side,s.source_id FROM evidence_orders o
CROSS JOIN LATERAL jsonb_array_elements_text(o.source_ids) s(source_id);
DO $check$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM owner_state o CROSS JOIN evidence_input i
        WHERE o.id=1 AND o.revision=(i.payload->>'revision')::bigint
          AND jsonb_array_length(o.payload->'tx')=(i.payload->>'working_count')::int
    ) THEN RAISE EXCEPTION 'Working revision changed'; END IF;
    IF (SELECT count(*) FROM target_runs)<>2
       OR (SELECT count(DISTINCT scenario) FROM target_runs)<>2 THEN
        RAISE EXCEPTION 'Expected two isolated scenarios';
    END IF;
    IF NOT EXISTS (SELECT 1 FROM evidence_orders)
       OR EXISTS (SELECT order_id FROM evidence_orders GROUP BY order_id HAVING count(*)<>1)
       OR EXISTS (SELECT source_id FROM evidence_links GROUP BY source_id HAVING count(*)<>1)
       OR EXISTS (SELECT 1 FROM evidence_orders WHERE api_fill_count<>jsonb_array_length(source_ids))
    THEN RAISE EXCEPTION 'Invalid evidence cardinality'; END IF;
    IF EXISTS (
        SELECT 1 FROM target_runs r CROSS JOIN evidence_links l
        LEFT JOIN cryptopilot_journal_review.events e
          ON e.run_id=r.run_id AND e.category='exchange' AND e.source_id=l.source_id
        WHERE e.source_id IS NULL OR e.event_utc IS DISTINCT FROM l.utc
          OR e.disposition IS DISTINCT FROM ('spot_'||l.side)
    ) THEN RAISE EXCEPTION 'Archive event differs from candidate'; END IF;
    IF EXISTS (
        SELECT 1 FROM evidence_orders e WHERE NOT EXISTS (
            SELECT 1 FROM owner_state o CROSS JOIN LATERAL jsonb_array_elements(o.payload->'tx') t
            WHERE o.id=1 AND t->>'id'=e.order_id AND t->>'exchange'='HTX'
              AND t->>'asset'=e.asset AND t->>'type'=e.side
        )
    ) THEN RAISE EXCEPTION 'Working order not found'; END IF;
    IF EXISTS (SELECT 1 FROM cryptopilot_journal_review.order_evidence e JOIN target_runs r USING(run_id))
       OR EXISTS (SELECT 1 FROM cryptopilot_journal_review.order_links e JOIN target_runs r USING(run_id))
    THEN RAISE EXCEPTION 'Evidence already exists'; END IF;
    IF has_schema_privilege('cryptopilot','cryptopilot_journal_review','USAGE')
    THEN RAISE EXCEPTION 'Unexpected application access'; END IF;
END
$check$;
INSERT INTO cryptopilot_journal_review.order_evidence
    (run_id,order_id,match_kind,api_fill_count,observed_at)
SELECT r.run_id,o.order_id,o.match_kind,o.api_fill_count,o.observed_at
FROM target_runs r CROSS JOIN evidence_orders o;
INSERT INTO cryptopilot_journal_review.order_links
    (run_id,category,source_id,order_id)
SELECT r.run_id,'exchange',l.source_id,l.order_id
FROM target_runs r CROSS JOIN evidence_links l;
DO $check$
BEGIN
    IF EXISTS (
        SELECT 1 FROM target_runs r CROSS JOIN evidence_orders o
        WHERE (SELECT count(*) FROM cryptopilot_journal_review.order_links l
               WHERE l.run_id=r.run_id AND l.order_id=o.order_id)<>o.api_fill_count
    ) THEN RAISE EXCEPTION 'Stored link count mismatch'; END IF;
    RAISE NOTICE 'Order-level evidence and source links: OK (provisional)';
END
$check$;
SELECT r.scenario,e.match_kind,count(*) AS orders,sum(e.api_fill_count) AS fills
FROM target_runs r JOIN cryptopilot_journal_review.order_evidence e USING(run_id)
GROUP BY r.scenario,e.match_kind ORDER BY 1,2;
SELECT r.scenario,count(*) AS linked_source_rows
FROM target_runs r JOIN cryptopilot_journal_review.order_links l USING(run_id)
GROUP BY r.scenario ORDER BY 1;
ROLLBACK;
"""

def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive")
    parser.add_argument("--sha256",required=True)
    parser.add_argument("--days",type=int,choices=range(1,120),default=45)
    parser.add_argument("--evidence-sql",action="store_true",help="Emit private rollback-only SQL after successful read-only audit")
    parser.add_argument("--persist-evidence",action="store_true",
                        help="Commit provisional links only; requires evidence SQL and expected counts")
    parser.add_argument("--expected-orders",type=int)
    parser.add_argument("--expected-fills",type=int)
    args=parser.parse_args()
    if args.persist_evidence and (not args.evidence_sql or
            not args.expected_orders or args.expected_orders < 1 or
            not args.expected_fills or args.expected_fills < 1):
        parser.error("--persist-evidence requires --evidence-sql and positive expected counts")
    with localcontext() as ctx:
        ctx.prec=70
        if args.evidence_sql:
            evidence={}
            with redirect_stdout(sys.stderr):
                self_test()
                data,digest=load_archive(args.archive,args.sha256)
                result=audit(data,args.days,evidence)
            if result:
                return result
            require(bool(evidence.get("orders")),"No evidence collected")
            evidence["archive_sha256"]=digest
            encoded=json.dumps(evidence,allow_nan=False).encode("utf-8").hex()
            sql=EVIDENCE_SQL.replace("__PAYLOAD_HEX__",encoded)
            if args.persist_evidence:
                require(len(evidence["orders"])==args.expected_orders,
                        "Unexpected number of matched orders")
                require(sum(o["api_fill_count"] for o in evidence["orders"])==args.expected_fills,
                        "Unexpected number of linked fills")
                require(sql.endswith("ROLLBACK;\n") and sql.count("ROLLBACK;")==1,
                        "Unexpected transaction terminator")
                sql=sql[:-len("ROLLBACK;\n")]+"COMMIT;\n"
            print(sql)
            return 0
        self_test()
        data,_=load_archive(args.archive,args.sha256)
        return audit(data,args.days)

if __name__=="__main__":
    raise SystemExit(main())
