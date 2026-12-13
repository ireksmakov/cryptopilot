"""Link P2P orders to crypto credits and preview actual RUB funding.
Read-only; all links are candidates, not transaction-ID proof.
"""
import argparse
from collections import Counter, defaultdict
from datetime import datetime
from decimal import Decimal as D, localcontext
from itertools import permutations
from htx_archive_preview import load_archive, dec, require, utc, CST
from htx_ledger_preview import rebuild

LIMIT = 3600  # review threshold, not an exchange rule

def quantity_key(asset, amount):
    return asset.upper(), dec(amount)

def order_time(r):
    # P2P source timezone is an assumption, not declared by the export.
    return utc(r["source_time"], CST)

def lag(order, movement):
    return int((utc(movement["time_utc"])-order_time(order)).total_seconds())

def match(data):
    rebuild(data, scenario=True)
    orders, movements = defaultdict(list), defaultdict(list)
    for r in data["p2p"]:
        orders[quantity_key(r["asset"],r["quantity"])].append(r)
    for r in data["records"]["transfer"]:
        a=r["currency"].upper()
        k=r["source_detail"]
        if k=="otc-trade-in" or (k is None and a=="USDT"):
            movements[quantity_key(a,r["amount"])].append(r)
    require(set(orders)==set(movements),"Credit keys mismatch")
    links=[]
    for key, group in sorted(orders.items()):
        credits=movements[key]
        require(len(group)==len(credits),"Credit multiplicity mismatch")
        if len(group)==1:
            pairs=list(zip(group,credits))
        else:
            require(len(group)<=8,"Repeated amount group too large")
            possible=[]
            for arrangement in permutations(credits):
                pairs0=list(zip(group,arrangement))
                if all(0<=lag(o,m)<=LIMIT for o,m in pairs0):
                    possible.append(pairs0)
                    if len(possible)>1:
                        break
            require(len(possible)==1,"Ambiguous repeated amount: manual review")
            pairs=possible[0]
        for o,m in pairs:
            seconds=lag(o,m)
            links.append((o,m,seconds,"time_candidate" if 0<=seconds<=LIMIT else "review_time"))
    require(len(links)==len(data["p2p"]),"Incomplete P2P coverage")
    return sorted(links,key=lambda x:utc(x[1]["time_utc"]))

def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive")
    parser.add_argument("--sha256",required=True)
    args=parser.parse_args()
    with localcontext() as ctx:
        ctx.prec=70
        data,_=load_archive(args.archive,args.sha256)
        links=match(data)
        totals=defaultdict(D)
        counts=Counter()
        print("P2P timezone: assumed UTC+8")
        print("Normal delay window: 0 to 3600 seconds (review heuristic)")
        print("Asset | Qty | Paid currency | Paid amount | Credit UTC | Delay seconds | Status")
        for o,m,seconds,status in links:
            a=o["asset"]
            currency=o["payment_currency"]
            qty=dec(o["quantity"])
            paid=dec(o["total"])
            require(qty>0 and paid>0,"Invalid P2P quantity or payment")
            counts[status]+=1
            totals[a,currency,status]+=paid
            print(a,qty,currency,paid,m["time_utc"],seconds,status,sep=" | ")
            if status=="review_time":
                print("REVIEW ORDER:",o["order_id"],"created UTC assumed:",order_time(o).isoformat(),
                      "movement:",m["source_record_id"])
        print("Candidate credit links:",len(links))
        print("Time-window candidates:",counts["time_candidate"])
        print("Delayed or negative-time candidates:",counts["review_time"])
        for (a,c,s),v in sorted(totals.items()):
            print("Payment totals:",a,c,s,v)
        rub=sum((v for (a,c,s),v in totals.items() if c=="RUB"),D(0))
        print("Historical completed P2P RUB payments:",rub)
        crypto=[o for o in data["p2p"] if o["payment_currency"]=="BTC"]
        debits=[m for m in data["records"]["transfer"]
                if m["source_detail"] is None and m["currency"].upper()=="BTC"]
        require(len(crypto)==len(debits)==1,"Unexpected crypto P2P debit count")
        require(dec(crypto[0]["total"])==dec(debits[0]["amount"]),"Crypto debit mismatch")
        print("BTC-funded P2P conversion:",crypto[0]["total"],"BTC ->",crypto[0]["quantity"],"USDT")
        print("Crypto payment lag seconds:",lag(crypto[0],debits[0]))
        print("Fiat deposits are separate; not added to P2P payments.")
        print("No allocation to later trades; no RUB cost basis posted.")
        print("P2P BASIS PREVIEW COMPLETED; NO DB OR EXCHANGE WRITES")

if __name__=="__main__":
    main()
