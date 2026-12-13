"""Rebuild consolidated HTX crypto balances from archive rows. No writes."""
import argparse
from collections import Counter, defaultdict
from decimal import Decimal as D, localcontext
from htx_archive_preview import load_archive, dec, require, utc, CST

TOL = D("0.000000000001")

def key(asset, amount):
    return asset.upper(), dec(amount)

def rebuild(data, scenario=False):
    records = data["records"]
    p2p = data["p2p"]
    credits = Counter()
    conversion_debits = Counter()
    for r in p2p:
        require(r["side"] == "Buy" and dec(r["fee"]) == 0
                and dec(r["point_card"]) == 0, "Unsupported P2P operation")
        require(r["payment_currency"] in ("RUB", "BTC"), "Unsupported P2P payment")
        credits[key(r["asset"], r["quantity"])] += 1
        if r["payment_currency"] == "BTC":
            conversion_debits[key("BTC", r["total"])] += 1
    movements = records["transfer"]
    actual_credits = Counter(key(r["currency"], r["amount"]) for r in movements
        if r["source_detail"] == "otc-trade-in"
        or (r["source_detail"] is None and r["currency"].upper() == "USDT"))
    actual_debits = Counter(key(r["currency"], r["amount"]) for r in movements
        if r["source_detail"] is None and r["currency"].upper() == "BTC")
    require(actual_credits == credits and actual_debits == conversion_debits,
            "P2P movements do not match quantity multiset")
    events = defaultdict(D)
    flags = Counter()
    handled = Counter()
    def post(r, asset, amount):
        events[utc(r["time_utc"]), asset] += amount
    for r in records["exchange"]:
        a, q = r["symbol_name"].upper().split("/")
        side = r["deal_type"].lower()
        require(q == "USDT" and side in ("buy", "sell")
                and r["account_type"].lower() == "spot", "Unsupported spot execution")
        qty, cash, fee = map(dec, (r["volume"], r["amount"], r["fee_amount"]))
        require(qty > 0 and cash > 0 and fee >= 0, "Invalid fill values")
        require(not r.get("fee_discount_currency") and dec(r.get("fee_point_volume") or 0) == 0,
                "Fee discount requires review")
        sign = 1 if side == "buy" else -1
        post(r, a, sign*qty)
        post(r, q, -sign*cash)
        f = r["fee_currency"].upper()
        if f == "TON" and a == "GRAM":
            flags["GRAM fee reported as TON"] += 1
            if scenario:
                f = a
        post(r, f, -fee)
    deposits = Counter()
    withdrawals = Counter()
    for r in records["deposit"]:
        a, qty = key(r["currency"], r["amount"])
        require(qty > 0, "Invalid deposit")
        post(r, a, qty)
        deposits[a, qty] += 1
    for r in records["withdraw"]:
        a, qty = key(r["currency"], r["amount"])
        fee = dec(r["fee"])
        require(qty > 0 and fee >= 0, "Invalid withdrawal")
        post(r, a, -qty-fee)
        withdrawals[a, qty] += 1
    for r in movements:
        a, qty = key(r["currency"], r["amount"])
        kind = r["source_detail"]
        require(qty > 0, "Invalid movement quantity")
        if kind == "otc-trade-in" or (kind is None and a == "USDT"):
            post(r, a, qty)
            handled["P2P credit counted once"] += 1
        elif kind is None and a == "BTC":
            post(r, a, -qty)
            handled["P2P crypto payment counted once"] += 1
        elif kind is None and a == "HTX":
            flags["Unclassified HTX credits; unknown basis"] += 1
            post(r, a, qty)
        elif kind == "deposit-virtual":
            if deposits[a, qty]:
                deposits[a, qty] -= 1
                handled["Deposit mirror"] += 1
            else:
                flags["Unmatched deposit movement"] += 1
                if not scenario or a != "XRP":
                    post(r, a, qty)
        elif kind == "withdraw-virtual":
            if withdrawals[a, qty]:
                withdrawals[a, qty] -= 1
                handled["Withdrawal mirror"] += 1
            else:
                flags["Unmatched withdrawal movement; not booked"] += 1
        elif kind in ("otc-to-pro", "pro-to-otc"):
            handled["Internal movement; excluded from consolidated balance"] += 1
        elif kind == "deposit-fiat" and a == "RUB":
            flags["Fiat movement outside crypto ledger"] += 1
        else:
            raise ValueError("Unknown movement category")
    require(not any(deposits.values()) and not any(withdrawals.values()),
            "Missing deposit/withdrawal mirror")
    balances = defaultdict(D)
    minima = defaultdict(D)
    # All movements of one asset in the same second are atomic for this preview.
    # This cannot establish sub-second ordering or per-account balances.
    for (_, asset), delta in sorted(events.items()):
        balances[asset] += delta
        minima[asset] = min(minima[asset], balances[asset])
    return dict(balances), dict(minima), flags, handled

def report(label, result, live):
    balances, minima, flags, handled = result
    print("=====", label, "=====")
    for k,v in sorted(flags.items()):
        print("REVIEW:", k, v)
    for k,v in sorted(handled.items()):
        print(k, v)
    print("Asset | Rebuilt | Live | Delta (live-rebuilt) | Status")
    mismatches = 0
    for a in sorted(set(balances) | set(live)):
        b = balances.get(a,D(0))
        v = live.get(a,D(0))
        diff = v-b
        ok = abs(diff) <= TOL
        mismatches += not ok
        print(f"{a} | {b:f} | {v:f} | {diff:f} | {'MATCH' if ok else 'REVIEW'}")
    print("Balance mismatches:", mismatches)
    negatives = {a:v for a,v in minima.items() if v < -TOL}
    print("Negative intermediate balances:", len(negatives))
    for a,v in sorted(negatives.items()):
        print(a, v)
    return mismatches

def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive")
    parser.add_argument("--sha256", required=True)
    args = parser.parse_args()
    with localcontext() as ctx:
        ctx.prec = 70
        data, _ = load_archive(args.archive, args.sha256)
        literal = rebuild(data)
        candidate = rebuild(data, scenario=True)
        from htx_private import spot_balances
        live = {a:sum(v.values(), D(0)) for a,v in spot_balances().items()}
        report("LITERAL FEES AND DEPOSITS (unclassified HTX credits provisional)", literal, live)
        report("CONDITIONAL SCENARIO (GRAM fee alias; unmatched XRP excluded)", candidate, live)
        print("No use of precomputed archive balances.")
        print("Quantity multiset matching is not transaction-ID evidence.")
        print("No RUB basis inferred. No database or exchange writes performed.")
        print("LEDGER PREVIEW COMPLETED; NOT IMPORT APPROVAL")

if __name__ == "__main__":
    main()
