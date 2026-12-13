"""Read-only overlap audit: archive executions, API orders and staged inventory.
Never posts transactions. Even a clean result is not merge approval.
"""
import argparse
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

def audit(data, days):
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

def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive")
    parser.add_argument("--sha256",required=True)
    parser.add_argument("--days",type=int,choices=range(1,120),default=45)
    args=parser.parse_args()
    with localcontext() as ctx:
        ctx.prec=70
        self_test()
        data,_=load_archive(args.archive,args.sha256)
        return audit(data,args.days)

if __name__=="__main__":
    raise SystemExit(main())
