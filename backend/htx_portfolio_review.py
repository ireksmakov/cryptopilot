"""Consolidated historical HTX review. Never modifies the portfolio or exchange."""
import argparse
import json
from datetime import datetime, timezone
from decimal import Decimal as D, localcontext
from htx_archive_preview import load_archive, require
from htx_ledger_preview import TOL
from htx_usdt_basis_preview import calculate as usdt_calculate
from htx_rub_funding_preview import calculate as rub_calculate
from htx_private import spot_balances

ZERO = D(0)

def decimal_string(v):
    return None if v is None else format(v,"f")

def build_report(data, digest, live, observed_at):
    u,expected,pnl,unknown_sales,sales,_,_=usdt_calculate(data)
    strict=rub_calculate(data,False)
    broad=rub_calculate(data,True)
    result=[]
    for a in sorted(set(expected)|set(live)|set(u)|set(strict[0])|set(broad[0])):
        qty=expected.get(a,ZERO)
        actual=live.get(a,ZERO)
        p=u.get(a)
        if a!="USDT":
            require((p.qty if p else ZERO)==qty,"USDT quantity mismatch: "+a)
        basis=None if a=="USDT" or p is None or p.unknown else p.known
        average=basis/qty if basis is not None and qty>0 else None
        funding={}
        for label,scenario in (("delay_excluded",strict),("all_candidates",broad)):
            pool=scenario[0].get(a)
            require((pool.qty if pool else ZERO)==qty,"RUB quantity mismatch: "+a)
            traced=pool.rub if pool else ZERO
            uncertain=pool.uncertain_qty if pool else ZERO
            funding[label]={
                "traced_rub":decimal_string(traced),
                "modeled_unknown_quantity_fraction":decimal_string(uncertain/qty if qty else None),
                "complete_allocated_funding_rub":decimal_string(traced if uncertain==0 else None),
            }
        result.append({
            "asset":a,"archive_quantity":decimal_string(qty),
            "live_spot_quantity":decimal_string(actual),
            "delta":decimal_string(actual-qty),
            "quantity_match":abs(actual-qty)<=TOL,
            "open_usdt_basis":decimal_string(basis),
            "average_usdt_basis":decimal_string(average),
            "known_sales_pnl_usdt":decimal_string(pnl.get(a,ZERO)) if sales.get(a,0)>unknown_sales.get(a,0) else None,
            "sale_groups":sales.get(a,0),"unknown_basis_sale_groups":unknown_sales.get(a,0),
            "rub_funding":funding,
            "full_rub_market_basis":None,
        })
    totals={}
    for label,s in (("delay_excluded",strict),("all_candidates",broad)):
        totals[label]=dict(zip(
            ("admitted_rub","withheld_rub","remaining_traced_rub","removed_traced_rub"),
            map(decimal_string,s[3:7])))
    return {
        "format":"cryptopilot.htx.portfolio-review.v1",
        "status":"review_required",
        "archive_sha256":digest,"live_observed_at_utc":observed_at,
        "quantity_tolerance":decimal_string(TOL),
        "quantity_scenario":"conditional_fee_and_movement_review",
        "assets":result,"funding_totals":totals,
        "quantity_mismatches":sum(not r["quantity_match"] for r in result),
        "open_archive_assets":sum(D(r["archive_quantity"])>0 for r in result),
        "open_live_assets":sum(D(r["live_spot_quantity"])>0 for r in result),
        "warnings":[
            "All P2P links provisional; source timezone assumed.",
            "GRAM fee alias and unmatched movements unresolved.",
            "RUB funding carryover is not market-value cost basis or realized profit.",
            "Unknown USDT basis is null, never replaced with zero.",
            "Archive/live quantity agreement does not prove no intervening trades.",
            "Existing production transactions and opening balances are not added.",
        ],
    }

def fmt(v,places=2):
    return "UNKNOWN" if v is None else format(D(v),f".{places}f")

def print_report(report):
    print("===== CONSOLIDATED HTX PORTFOLIO REVIEW =====")
    print("Live observed UTC:",report["live_observed_at_utc"])
    print("Asset | Archive qty | Live qty | Basis USDT | RUB traced strict | RUB traced all | Match")
    for r in report["assets"]:
        f=r["rub_funding"]
        print(r["asset"],r["archive_quantity"],r["live_spot_quantity"],
              fmt(r["open_usdt_basis"],8),fmt(f["delay_excluded"]["traced_rub"]),
              fmt(f["all_candidates"]["traced_rub"]),
              "MATCH" if r["quantity_match"] else "REVIEW",sep=" | ")
    print("===== FUNDING SCENARIO COMPARISON =====")
    for name,t in report["funding_totals"].items():
        print(name)
        for k,v in t.items():
            print(k,fmt(v,8))
    print("Open archive assets:",report["open_archive_assets"])
    print("Open live assets:",report["open_live_assets"])
    print("Quantity mismatches:",report["quantity_mismatches"])
    print("===== COST BASIS COVERAGE =====")
    opened=[r for r in report["assets"] if D(r["archive_quantity"])>0 and r["asset"]!="USDT"]
    print("Non-USDT open positions:",len(opened))
    print("Provisional known USDT basis:",sum(r["open_usdt_basis"] is not None for r in opened))
    print("Unknown USDT basis:",sum(r["open_usdt_basis"] is None for r in opened))
    print("Unknown complete RUB market basis:",report["open_archive_assets"])
    print("===== WARNINGS =====")
    for warning in report["warnings"]:
        print(warning)
    print("No database or exchange writes. No portfolio postings.")
    print("CONSOLIDATED REVIEW COMPLETED; NOT IMPORT APPROVAL")

def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive")
    parser.add_argument("--sha256",required=True)
    parser.add_argument("--json",action="store_true",help="Private JSON output instead of summary")
    args=parser.parse_args()
    with localcontext() as ctx:
        ctx.prec=70
        data,digest=load_archive(args.archive,args.sha256)
        balances=spot_balances()
        observed=datetime.now(timezone.utc).isoformat()
        live={a:sum(v.values(),ZERO) for a,v in balances.items()}
        report=build_report(data,digest,live,observed)
        if args.json:
            print(json.dumps(report,ensure_ascii=False,indent=2))
        else:
            print_report(report)
        if report["quantity_mismatches"]:
            raise SystemExit(2)

if __name__=="__main__":
    main()
