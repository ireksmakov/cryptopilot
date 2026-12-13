"""Provisional moving-average USDT cost basis, separate from RUB funding.

Read-only. Uses the conditional quantity journal, not production trades.
Unknown cost components remain unknown until the position is fully exhausted.
No tax or account-wide profit calculation.
"""
import argparse
from collections import defaultdict, Counter
from decimal import Decimal as D, localcontext
from dataclasses import dataclass
from htx_archive_preview import load_archive, dec, require, utc
from htx_journal_preview import journal
from htx_p2p_basis_preview import match

@dataclass
class Pool:
    qty: D = D(0)
    known: D = D(0)
    unknown: bool = False

    def credit(self, qty, cost):
        require(qty > 0, "Invalid credit")
        require(cost is None or cost >= 0, "Invalid acquisition cost")
        self.qty += qty
        if cost is None:
            self.unknown = True
        else:
            self.known += cost

    def debit(self, qty):
        require(qty > 0 and qty <= self.qty, "Insufficient inventory")
        if qty == self.qty:
            part = self.known
        else:
            part = self.known * qty / self.qty
        result = None if self.unknown else part
        self.qty -= qty
        self.known -= part
        if self.qty == 0:
            self.known = D(0)
            self.unknown = False
        return result

def calculate(data):
    rows, expected, _ = journal(data, True)
    links = match(data)
    conversion = [(o,m,status) for o,m,_,status in links
                  if o["payment_currency"] == "BTC"]
    require(len(conversion) == 1, "Unexpected crypto P2P count")
    order, credit, status = conversion[0]
    debits = [r for r in rows if r["disposition"] == "p2p_crypto_payment"]
    require(len(debits) == 1 and status == "time_candidate", "P2P conversion requires review")
    debit = debits[0]
    require(len(debit["legs"]) == 1 and debit["legs"][0]["asset"] == "BTC"
            and -dec(debit["legs"][0]["delta"]) == dec(order["total"]),
            "Conversion debit mismatch")
    # Use debit time for disposition and credit time for USDT inventory.
    require(utc(debit["utc"]) <= utc(credit["time_utc"]), "Conversion time order")
    events = defaultdict(lambda: [D(0),D(0),[]])
    for r in rows:
        kind = r["disposition"]
        legs = r["legs"]
        if not legs:
            continue
        if kind in ("spot_buy","spot_sell"):
            base = next(l["asset"] for l in legs if l["purpose"] == "base")
            delta = defaultdict(D)
            for l in legs:
                delta[l["asset"]] += dec(l["delta"])
            require(set(delta) <= {base,"USDT"} and base != "USDT",
                    "Third-currency fee requires review")
            qty = delta[base] if kind == "spot_buy" else -delta[base]
            cash = -delta["USDT"] if kind == "spot_buy" else delta["USDT"]
            require(qty > 0 and cash >= 0, "Invalid net spot amount")
            e = events[r["utc"],base,kind]
            e[0] += qty
            e[1] += cash
            e[2].append(r["source_id"])
        elif kind == "p2p_crypto_payment":
            e = events[r["utc"],"BTC","p2p_conversion"]
            e[0] += dec(order["total"])
            e[1] += dec(order["quantity"])
            e[2].append(r["source_id"])
        elif kind in ("external_deposit","unclassified_credit","p2p_credit"):
            require(len(legs)==1,"Unexpected credit shape")
            l=legs[0]
            if l["asset"]=="USDT":
                continue
            e=events[r["utc"],l["asset"],"unknown_credit"]
            e[0]+=dec(l["delta"])
            e[2].append(r["source_id"])
        elif kind=="external_withdrawal":
            for l in legs:
                if l["asset"]=="USDT":
                    continue
                require(l["purpose"] in ("withdrawal","network_fee"),"Unexpected withdrawal leg")
                e=events[r["utc"],l["asset"],l["purpose"]]
                e[0]-=dec(l["delta"])
                e[2].append(r["source_id"])
        else:
            raise ValueError("Unsupported journal posting: "+kind)
    by_asset_second=defaultdict(set)
    for t,a,k in events:
        by_asset_second[t,a].add(k)
    for (t,a),kinds in by_asset_second.items():
        require(len(kinds)==1 or kinds <= {"withdrawal","network_fee"},
                "Ambiguous same-second inventory order: "+a+" "+t)
    pools=defaultdict(Pool)
    pnl=defaultdict(D)
    unknown_sales=Counter()
    sales=Counter()
    removed=defaultdict(D)
    unknown_removals=Counter()
    for (t,a,k),(qty,cash,ids) in sorted(events.items()):
        p=pools[a]
        if k=="spot_buy":
            p.credit(qty,cash)
        elif k=="unknown_credit":
            p.credit(qty,None)
        else:
            try:
                basis=p.debit(qty)
            except ValueError as exc:
                raise ValueError(str(exc)+": "+a+" "+t+" "+k) from None
            if k in ("spot_sell","p2p_conversion"):
                sales[a]+=1
                if basis is None:
                    unknown_sales[a]+=1
                else:
                    pnl[a]+=cash-basis
            else:
                if basis is None:
                    unknown_removals[a]+=1
                else:
                    removed[a]+=basis
    for a in set(expected)|set(pools):
        if a!="USDT":
            require(pools[a].qty == expected.get(a,D(0)), "Final quantity mismatch: "+a)
    return pools,expected,pnl,unknown_sales,sales,removed,unknown_removals

def self_test():
    p=Pool()
    p.credit(D("2"),D("100"))
    p.credit(D("3"),D("240"))
    require(p.debit(D("2"))==D("136"),"Weighted average")
    require(p.qty==D("3") and p.known==D("204"),"Remaining basis")
    p.credit(D("1"),None)
    require(p.debit(D("2")) is None and p.unknown,"Unknown basis propagation")
    require(p.debit(D("2")) is None and not p.unknown and p.known==0,"Full exit reset")
    p.credit(D("1"),D("50"))
    require(p.debit(D("1"))==D("50"),"Fresh position")
    try:
        p.debit(D("1"))
    except ValueError:
        pass
    else:
        raise ValueError("Oversell not rejected")
    print("POOL SELF TEST: OK")

def fmt(v):
    return "UNKNOWN" if v is None else format(v,".10f")

def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive")
    parser.add_argument("--sha256",required=True)
    args=parser.parse_args()
    with localcontext() as ctx:
        ctx.prec=70
        self_test()
        data,_=load_archive(args.archive,args.sha256)
        pools,expected,pnl,unknown_sales,sales,removed,unknown_removals=calculate(data)
        print("SCENARIO: conditional GRAM fee alias; unmatched XRP/withdrawal excluded")
        print("P2P direct RUB purchases: unknown USDT cost")
        print("Deposits and unclassified credits: unknown acquisition cost")
        print("USDT inventory nominal only; not a RUB funding calculation")
        print("Asset | Qty | Open basis USDT | Average USDT | Known-cost sales P&L | Unknown sales / total")
        for a,p in sorted(pools.items()):
            basis=None if p.unknown else p.known
            avg=basis/p.qty if basis is not None and p.qty else None
            print(a,format(p.qty,"f"),fmt(basis),fmt(avg),fmt(pnl[a]),
                  f"{unknown_sales[a]}/{sales[a]}",sep=" | ")
        print("USDT nominal quantity:",expected.get("USDT",D(0)))
        print("Known cost removed by external withdrawals and fees (not sale P&L):")
        for a in sorted(set(removed)|set(unknown_removals)):
            print(a,fmt(removed[a]),"unknown removal groups:",unknown_removals[a])
        print("Final quantity cross-check: OK (non-USDT assets)")
        print("Known-cost sales P&L is partial, excludes unknown sales and unresolved external flows.")
        print("No portfolio postings. No database or exchange writes.")
        print("USDT BASIS PREVIEW COMPLETED; NOT IMPORT APPROVAL")

if __name__=="__main__":
    main()
