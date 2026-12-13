"""Historical RUB funding allocation, NOT market-value cost basis or realized P&L.

Carry original RUB funding across crypto swaps using moving-average pools.
Report incomplete funding separately. No database or exchange writes.
"""
import argparse
from collections import defaultdict
from dataclasses import dataclass
from decimal import Decimal as D, localcontext
from htx_archive_preview import load_archive, dec, require, utc
from htx_journal_preview import journal
from htx_p2p_basis_preview import match

ZERO = D(0)
EPS = D("1e-45")

@dataclass
class Pool:
    qty: D = ZERO
    rub: D = ZERO
    uncertain_qty: D = ZERO

    def add(self, qty, rub, uncertain_fraction):
        require(qty > 0 and rub >= 0 and 0 <= uncertain_fraction <= 1,
                "Invalid funding credit")
        self.qty += qty
        self.rub += rub
        self.uncertain_qty += qty * uncertain_fraction

    def take(self, qty):
        require(qty > 0 and qty <= self.qty, "Insufficient funding inventory")
        fraction = min(D(1), max(ZERO, self.uncertain_qty / self.qty))
        if qty == self.qty:
            rub = self.rub
            self.qty = self.rub = self.uncertain_qty = ZERO
        else:
            remaining = self.qty - qty
            rub = self.rub * qty / self.qty
            self.rub -= rub
            self.uncertain_qty = remaining * fraction
            self.qty = remaining
        return rub, fraction

def calculate(data, accept_delayed):
    rows, expected, _ = journal(data, True)
    links = match(data)
    linked = {m["source_record_id"]: (o,status) for o,m,_,status in links}
    require(len(linked) == len(links), "Duplicate P2P link")
    conversion = [(o,m,status) for o,m,_,status in links
                  if o["payment_currency"] == "BTC"]
    debit_rows = [r for r in rows if r["disposition"] == "p2p_crypto_payment"]
    require(len(conversion) == len(debit_rows) == 1, "Conversion count mismatch")
    order, movement, status = conversion[0]
    debit = debit_rows[0]
    require(status == "time_candidate" and len(debit["legs"]) == 1
            and debit["legs"][0]["asset"] == "BTC"
            and -dec(debit["legs"][0]["delta"]) == dec(order["total"]),
            "Conversion payment mismatch")
    ct = utc(movement["time_utc"]).isoformat()
    dt = debit["utc"]
    require(dt <= ct, "Conversion credit precedes debit")
    transit = "@P2P_TRANSIT"
    # event = (source asset or None, debit qty, destination asset or None,
    #          credit qty, external known RUB, external uncertainty, source id)
    events = defaultdict(list)
    admitted = ZERO
    withheld = ZERO
    used = set()

    def emit(t, src, out, dst, inc, rub, uncertain, sid):
        require((src is None and out == 0) or (src is not None and out > 0),
                "Invalid event debit")
        require((dst is None and inc == 0) or (dst is not None and inc > 0),
                "Invalid event credit")
        require(src != dst, "Self transfer or empty event")
        events[t].append((src,out,dst,inc,rub,uncertain,sid))

    for r in rows:
        k, legs, t, sid = (r["disposition"],r["legs"],r["utc"],r["source_id"])
        if not legs:
            continue
        if k in ("spot_buy","spot_sell"):
            base = next(l["asset"] for l in legs if l["purpose"] == "base")
            delta = defaultdict(D)
            for l in legs:
                delta[l["asset"]] += dec(l["delta"])
            require(set(delta) <= {base,"USDT"} and base != "USDT",
                    "Unsupported fee asset")
            src,dst = ("USDT",base) if k == "spot_buy" else (base,"USDT")
            emit(t,src,-delta[src],dst,delta[dst],ZERO,ZERO,sid)
        elif k == "p2p_credit":
            require(sid in linked and sid not in used and len(legs)==1,"Invalid P2P credit")
            used.add(sid)
            o,s = linked[sid]
            a,qty = legs[0]["asset"],dec(legs[0]["delta"])
            require(a == o["asset"].upper() and qty == dec(o["quantity"]),
                    "P2P credit mismatch")
            if o["payment_currency"] == "BTC":
                require(sid == movement["source_record_id"],"Unexpected crypto credit")
                if dt != ct:
                    emit(t,transit,dec(order["total"]),a,qty,ZERO,ZERO,sid)
                # Same-second conversion is emitted once at its debit.
            else:
                require(o["payment_currency"] == "RUB","Unsupported P2P currency")
                paid=dec(o["total"])
                require(paid>0,"Invalid RUB payment")
                ok = s == "time_candidate" or accept_delayed
                admitted += paid if ok else ZERO
                withheld += ZERO if ok else paid
                emit(t,None,ZERO,a,qty,paid if ok else ZERO,
                     ZERO if ok else D(1),sid)
        elif k == "p2p_crypto_payment":
            require(sid == debit["source_id"],"Unexpected crypto debit")
            q=dec(order["total"])
            emit(t,"BTC",q,"USDT" if dt==ct else transit,
                 dec(order["quantity"]) if dt==ct else q,ZERO,ZERO,sid)
        elif k in ("external_deposit","unclassified_credit"):
            require(len(legs)==1,"Unexpected external credit")
            l=legs[0]
            emit(t,None,ZERO,l["asset"],dec(l["delta"]),ZERO,D(1),sid)
        elif k=="external_withdrawal":
            for l in legs:
                require(l["purpose"] in ("withdrawal","network_fee"),"Unexpected withdrawal leg")
                emit(t,l["asset"],-dec(l["delta"]),None,ZERO,ZERO,ZERO,
                     sid+":"+l["purpose"])
        else:
            raise ValueError("Unsupported journal posting: "+k)

    require(used==set(linked),"Incomplete P2P credit coverage")
    expected_rub=sum((dec(o["total"]) for o,_,_,_ in links
                      if o["payment_currency"]=="RUB"),ZERO)
    require(admitted+withheld==expected_rub,"RUB funding source mismatch")
    pools=defaultdict(Pool)
    removed=defaultdict(D)
    removal_unknown=defaultdict(D)
    for t, group in sorted(events.items()):
        incoming={e[2] for e in group if e[2] is not None}
        outgoing={e[0] for e in group if e[0] is not None}
        # Simultaneous pure debits from the same pool use its moving average.
        # If both inflow and outflow occur in one second, sequence is not proven.
        require(not incoming.intersection(outgoing),
                "Ambiguous same-second RUB allocation: "+t+" "+str(sorted(incoming&outgoing)))
        for src,out,dst,inc,rub,uncertain,sid in sorted(group,key=lambda e:e[-1]):
            if src is not None:
                try:
                    rub,uncertain=pools[src].take(out)
                except ValueError as exc:
                    raise ValueError(str(exc)+": "+t+" "+src+" "+sid) from None
            if dst is not None:
                pools[dst].add(inc,rub,uncertain)
            else:
                removed[src]+=rub
                removal_unknown[src]+=out*uncertain
    for a in set(expected)|set(pools):
        require(pools[a].qty==expected.get(a,ZERO),"Final quantity mismatch: "+a)
    current=sum((p.rub for p in pools.values()),ZERO)
    exported=sum(removed.values(),ZERO)
    require(abs(current+exported-admitted)<=EPS,"Known RUB funding conservation failed")
    return pools,removed,removal_unknown,admitted,withheld,current,exported

def self_test():
    p=Pool()
    p.add(D(2),D(100),ZERO)
    p.add(D(3),D(240),ZERO)
    require(p.take(D(2))==(D(136),ZERO),"Moving average")
    p.add(D(1),ZERO,D(1))
    rub,f=p.take(D(2))
    require(rub==D(102) and f==D("0.25"),"Mixed unknown provenance")
    dest=Pool()
    dest.add(D(10),rub,f)
    require(dest.rub==D(102) and dest.uncertain_qty==D("2.5"),"Swap carryover")
    require(p.take(D(2))==(D(102),D("0.25")) and p.qty==p.rub==p.uncertain_qty==0,
            "Full exit")
    try:
        p.take(D(1))
    except ValueError:
        pass
    else:
        raise ValueError("Oversell not rejected")
    print("RUB FUNDING SELF TEST: OK")

def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive")
    parser.add_argument("--sha256",required=True)
    args=parser.parse_args()
    with localcontext() as ctx:
        ctx.prec=70
        self_test()
        data,_=load_archive(args.archive,args.sha256)
        for accept in (False,True):
            pools,removed,unknown,admitted,withheld,current,exported=calculate(data,accept)
            print("===== "+("ALL P2P CANDIDATES" if accept else "DELAYED P2P BASIS UNKNOWN")+" =====")
            print("Asset | Qty | Traced RUB component | Unknown qty % | Complete allocated RUB")
            for a,p in sorted(pools.items()):
                if not p.qty:
                    continue
                f=p.uncertain_qty/p.qty
                full="UNKNOWN" if p.uncertain_qty>0 else format(p.rub,".8f")
                print(a,format(p.qty,"f"),format(p.rub,".8f"),
                      format(f*100,".8f"),full,sep=" | ")
            print("Accepted RUB funding:",admitted)
            print("Withheld RUB funding:",withheld)
            print("Traced RUB remaining:",format(current,".8f"))
            print("Traced RUB removed externally:",format(exported,".8f"))
            for a,v in sorted(removed.items()):
                print("External removal",a,format(v,".8f"),"unknown qty",format(unknown[a],"f"))
            print("Funding conservation: OK")
            print("Final quantity cross-check: OK")
        print("All P2P links provisional. Conditional quantity scenario used.")
        print("Unknown quantity share is modeled by proportional mixing, not specific lot tracing.")
        print("RUB amounts carry historical funding through swaps; not RUB market proceeds or P&L.")
        print("No CBR rate used. No database or exchange writes.")
        print("RUB FUNDING PREVIEW COMPLETED; NOT IMPORT APPROVAL")

if __name__=="__main__":
    main()
