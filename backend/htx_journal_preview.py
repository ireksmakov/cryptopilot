"""Build a source-linked, provisional crypto quantity journal; no DB writes.

This is not a double-entry monetary ledger or a cost-basis calculation.
Both scenarios retain every source row, including excluded movements.
"""
import argparse
import json
from collections import Counter, defaultdict
from decimal import Decimal as D, localcontext
from htx_archive_preview import load_archive, dec, require, utc
from htx_ledger_preview import rebuild, TOL

def journal(data, scenario):
    records = data["records"]
    rows = []
    deposits = Counter()
    withdrawals = Counter()

    def add(category, r, disposition, legs=(), review=None, meta=None):
        sid = ("p2p:" + str(r["order_id"]) if category == "completed_p2p"
               else r["source_record_id"])
        rows.append({
            "source_id": sid, "category": category,
            "utc": utc(r["time_utc"]).isoformat() if category != "completed_p2p" else None,
            "disposition": disposition, "review": review, "metadata": meta or {},
            "legs": [{"asset": a, "delta": str(v), "purpose": p} for a,v,p in legs if v],
            "cost_usdt": None, "cost_rub": None,
        })

    for r in records["exchange"]:
        a,q = r["symbol_name"].upper().split("/")
        side = r["deal_type"].lower()
        qty,cash,fee = map(dec,(r["volume"],r["amount"],r["fee_amount"]))
        original_fee = r["fee_currency"].upper()
        f = original_fee
        review = None
        if a == "GRAM" and f == "TON":
            review = "fee_currency_unconfirmed"
            if scenario:
                f = a
        sign = 1 if side == "buy" else -1
        add("exchange",r,"spot_"+side,
            [(a,sign*qty,"base"),(q,-sign*cash,"quote"),(f,-fee,"fee")],
            review, {"reported_fee_currency":original_fee,"scenario_fee_currency":f})
    for r in records["deposit"]:
        a,qty = r["currency"].upper(),dec(r["amount"])
        deposits[a,qty] += 1
        add("deposit",r,"external_deposit",[(a,qty,"deposit")],
            "external_cost_basis_unknown")
    for r in records["withdraw"]:
        a,qty = r["currency"].upper(),dec(r["amount"])
        fee=dec(r["fee"])
        withdrawals[a,qty] += 1
        add("withdraw",r,"external_withdrawal",
            [(a,-qty,"withdrawal"),(a,-fee,"network_fee")],
            "external_destination_unknown")
    for r in records["transfer"]:
        a,qty = r["currency"].upper(),dec(r["amount"])
        k=r["source_detail"]
        if k=="otc-trade-in" or (k is None and a=="USDT"):
            add("transfer",r,"p2p_credit",[(a,qty,"p2p_credit")],
                meta={"matching":"quantity_multiset_only"})
        elif k is None and a=="BTC":
            add("transfer",r,"p2p_crypto_payment",[(a,-qty,"p2p_payment")],
                meta={"matching":"quantity_multiset_only"})
        elif k is None and a=="HTX":
            add("transfer",r,"unclassified_credit",[(a,qty,"credit")],
                "source_and_basis_unknown")
        elif k=="deposit-virtual":
            if deposits[a,qty]:
                deposits[a,qty]-=1
                add("transfer",r,"deposit_mirror",meta={"matching":"quantity_multiset_only"})
            else:
                excluded=scenario and a=="XRP"
                add("transfer",r,"unmatched_deposit_excluded" if excluded else "unmatched_deposit",
                    [] if excluded else [(a,qty,"unmatched_deposit")],
                    "unmatched_deposit_movement")
        elif k=="withdraw-virtual":
            if withdrawals[a,qty]:
                withdrawals[a,qty]-=1
                add("transfer",r,"withdrawal_mirror",meta={"matching":"quantity_multiset_only"})
            else:
                add("transfer",r,"unmatched_withdrawal_excluded",
                    review="unmatched_withdrawal_movement")
        elif k in ("otc-to-pro","pro-to-otc"):
            add("transfer",r,"internal_movement",meta={"direction":k})
        elif k=="deposit-fiat" and a=="RUB":
            add("transfer",r,"fiat_outside_crypto_journal",
                review="fiat_funding_link_unknown",meta={"asset":a,"amount":str(qty)})
        else:
            raise ValueError("Unknown movement category")
    for r in data["p2p"]:
        add("completed_p2p",r,"p2p_reference_only",
            meta={"asset":r["asset"],"quantity":str(dec(r["quantity"])),
                  "payment_currency":r["payment_currency"],"total":str(dec(r["total"])),
                  "matching":"quantity_multiset_only"})
    require(not any(deposits.values()) and not any(withdrawals.values()),"Missing mirrors")
    count=sum(map(len,records.values()))+len(data["p2p"])
    require(len(rows)==count and len({(r["category"],r["source_id"]) for r in rows})==count,
            "Journal source coverage failure")
    # Independent prior algorithm validates the archive and supplies cross-check totals.
    expected, expected_min, _, _=rebuild(data,scenario=scenario)
    by_second=defaultdict(D)
    for r in rows:
        for leg in r["legs"]:
            require(r["utc"] is not None,"Posting missing UTC time")
            by_second[r["utc"],leg["asset"]]+=dec(leg["delta"])
    balances=defaultdict(D)
    minima=defaultdict(D)
    for (_,a),v in sorted(by_second.items()):
        balances[a]+=v
        minima[a]=min(minima[a],balances[a])
    for a in set(balances)|set(expected)|set(minima)|set(expected_min):
        require(balances[a]==expected.get(a,D(0)),"Balance cross-check failed: "+a)
        require(minima[a]==expected_min.get(a,D(0)),"Minimum cross-check failed: "+a)
    return rows,dict(balances),dict(minima)

def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive")
    parser.add_argument("--sha256",required=True)
    parser.add_argument("--journal-json",action="store_true",
                        help="Emit private JSON to stdout instead of summary")
    args=parser.parse_args()
    with localcontext() as ctx:
        ctx.prec=70
        data,digest=load_archive(args.archive,args.sha256)
        result={}
        for scenario,label in [(False,"reported_fee_currency"),(True,"conditional")]:
            rows,balances,minima=journal(data,scenario)
            result[label]={"rows":rows,"balances":{a:str(v) for a,v in balances.items()},
                "minima":{a:str(v) for a,v in minima.items()}}
        if args.journal_json:
            print(json.dumps({"format":"cryptopilot.htx.quantity-journal-preview.v1",
                "archive_sha256":digest,"status":"review_required","scenarios":result},
                ensure_ascii=False,indent=2))
            return
        for label,info in result.items():
            rows=info["rows"]
            print("=====",label,"=====")
            print("Source rows:",len(rows))
            print("Quantity legs:",sum(len(r["legs"]) for r in rows))
            for k,v in sorted(Counter(r["disposition"] for r in rows).items()):
                print(k,v)
            print("Review rows:",sum(r["review"] is not None for r in rows))
            for r in rows:
                if r["review"]:
                    print("REVIEW:",r["source_id"],r["review"])
            print("Asset | quantity | minimum grouped balance")
            for a,v in sorted(info["balances"].items()):
                print(a,v,info["minima"].get(a,"0"),sep=" | ")
            print("Negative intermediate balances:",
                  sum(dec(v)<-TOL for v in info["minima"].values()))
            print("Source coverage and previous ledger cross-check: OK")
        print("No stored orders posted; no cost basis inferred.")
        print("No database or exchange writes performed.")
        print("JOURNAL PREVIEW COMPLETED; NOT IMPORT APPROVAL")

if __name__=="__main__":
    main()
