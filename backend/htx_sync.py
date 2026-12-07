"""HTX sync: preview by default; explicit apply for verified purchases only. Never trades on HTX."""
import argparse
import re
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from decimal import Decimal, localcontext

import psycopg
from psycopg.types.json import Jsonb
from htx_private import ACCOUNTS, HTXError, discover_orders, match_history, private_get, spot_balances
from state_api import DSN, State, Trade

MSK = timezone(timedelta(hours=3))
D = Decimal


def require(condition, message):
    if not condition:
        raise HTXError(message)


def dec(value):
    n = D(str(value))
    require(n.is_finite(), "Nonfinite decimal")
    return n


def build_trade(oid, asset, fills, detail, spot_id):
    require(str(detail["id"]) == oid and detail["symbol"] == asset.lower() + "usdt"
            and str(detail["account-id"]) == spot_id, "Order identity mismatch")
    require(detail["state"] in ("filled", "partial-canceled"), "Order not terminal")
    side = str(detail["type"]).split("-")[0]
    require(side in ("buy", "sell"), "Unsupported side")
    with localcontext() as ctx:
        ctx.prec = 70
        qty = dec(detail["field-amount"])
        cash = dec(detail["field-cash-amount"])
        require(qty > 0 and cash > 0 and bool(fills), "Empty executed order")
        ids = set()
        coins = set()
        amounts, fees, estimated = [], [], []
        for f in fills:
            fid = str(f["id"])
            require(re.fullmatch(r"[0-9]+", fid) and fid not in ids, "Invalid or duplicate execution ID")
            ids.add(fid)
            require(str(f["order-id"]) == oid and f["symbol"] == detail["symbol"]
                    and str(f["type"]).split("-")[0] == side, "Execution identity mismatch")
            q, price, fee = map(dec, (f["filled-amount"], f["price"], f["filled-fees"]))
            require(q > 0 and price > 0 and fee >= 0, "Invalid execution")
            require(not f.get("fee-deduct-currency") and dec(f.get("filled-points") or 0) == 0,
                    "Fee deduction requires review")
            coins.add(str(f.get("fee-currency", "")).upper())
            amounts.append(q)
            fees.append(fee)
            estimated.append(q * price)
        require(len(coins) == 1 and coins <= {asset, "USDT"}, "Unsupported fee currency")
        fee = sum(fees, D(0))
        require(sum(amounts, D(0)) == qty, "Incomplete executions")
        require(abs(sum(estimated, D(0)) - cash) <= D("0.00000001"), "Cash mismatch")
        require(abs(dec(detail["field-fees"]) - fee) <= D("0.00000001"), "Fee mismatch")
        date = datetime.fromtimestamp(min(int(f["created-at"]) for f in fills) / 1000, MSK)
        note = "HTX API; MSK; Execution IDs: " + ", ".join(sorted(ids))
        return Trade(id=oid, type=side, exchange="HTX", asset=asset,
                     date=date.replace(tzinfo=None, microsecond=0).isoformat(),
                     qty=qty, amount=cash, fee=fee, feeCoin=next(iter(coins)),
                     fx=None, note=note)


def same_trade(a, b):
    return all(getattr(a, k) == getattr(b, k) for k in
               ("exchange", "id", "type", "asset", "date", "qty", "amount", "fee", "feeCoin"))


def local_date(value):
    date = datetime.fromisoformat(value)
    return date.replace(tzinfo=MSK) if date.tzinfo is None else date.astimezone(MSK)


def read_opening_assets(cur):
    # Every staged opening is outside the trade ledger, even if its balance
    # happens to reconcile. Never silently treat it as zero-cost inventory.
    cur.execute("SELECT asset FROM opening_balances WHERE exchange = %s", ("HTX",))
    return frozenset(row[0] for row in cur.fetchall())


def assess_sale_plan(trades, candidate_ids, verified, spans, balances, *, opening_assets):
    """Read-only weighted-average USDT accounting for independently verified orders.
    Exact spot balance and verified recorded history are necessary, not proof of
    complete lifetime account history. Unknown RUB basis is never fabricated.
    """
    plans, reviews = [], []
    sale_assets = {t.asset for t in trades if t.id in candidate_ids and t.type == "sell"}
    for asset in sorted(sale_assets):
        try:
            require(opening_assets is not None, "Opening balance evidence unavailable")
            require(asset not in opening_assets, "Staged opening balance requires cost-basis review")
            rows = [t for t in trades if t.asset == asset and t.type in ("buy", "sell")]
            require(all(t.exchange == "HTX" and t.id in verified and t.id in spans for t in rows),
                    "Recorded history not fully verified in scan")
            require(all(t.date == local_date(t.date).replace(tzinfo=None).isoformat(timespec="seconds")
                        for t in rows), "Noncanonical trade timestamp")
            rows.sort(key=lambda t: (local_date(t.date), t.id))
            previous_end = None
            previous_date = None
            with localcontext() as ctx:
                ctx.prec = 70
                q = cost = D(0)
                staged = []
                for t in rows:
                    start, end = spans[t.id]
                    require(start <= end and (previous_end is None or start > previous_end)
                            and t.date != previous_date, "Overlapping or ambiguous order chronology")
                    previous_end, previous_date = end, t.date
                    require(t.feeCoin in (asset, "USDT"), "Unsupported fee currency")
                    if t.type == "buy":
                        net = t.qty - (t.fee if t.feeCoin == asset else D(0))
                        spend = t.amount + (t.fee if t.feeCoin == "USDT" else D(0))
                        require(net > 0 and spend > 0, "Invalid purchase")
                        q += net
                        cost += spend
                    else:
                        out = t.qty + (t.fee if t.feeCoin == asset else D(0))
                        proceeds = t.amount - (t.fee if t.feeCoin == "USDT" else D(0))
                        require(q > 0 and D(0) < out <= q and proceeds >= 0 and cost > 0,
                                "Sale exceeds known inventory or lacks cost basis")
                        allocated = cost if out == q else cost * out / q
                        q -= out
                        cost -= allocated
                        if t.id in candidate_ids:
                            staged.append({"asset": asset, "id": t.id, "out": out,
                                           "proceeds": proceeds, "cost": allocated,
                                           "pnl": proceeds - allocated,
                                           "remaining": q, "remaining_cost": cost})
                actual = sum(balances.get(asset, {}).values(), D(0))
                require(actual == q, "Exact final balance reconciliation failed")
                plans.extend(staged)
        except HTXError as exc:
            reviews.append("Sale review: " + asset + " / " + str(exc))
    return plans, reviews


def persist_plan(revision, payload, candidates, reviews, apply=False, connect=None):
    """Atomic compare-and-swap. Never overwrite existing operations or save a partial scan."""
    if reviews:
        print("SYNC BLOCKED: review required; no database writes")
        return 2
    if not candidates:
        print("SYNC NOOP: no new orders; revision unchanged")
        return 0
    if not apply:
        print("Preview only; no database writes")
        return 0
    require(all(t.exchange == "HTX" and t.type == "buy" for t in candidates),
            "Only verified HTX purchases can be applied")
    merged = {**payload, "tx": payload["tx"] + [t.model_dump(mode="json") for t in candidates]}
    State.model_validate(merged)
    connector = connect or psycopg.connect
    with connector(DSN) as conn:
        with conn.cursor() as cur:
            cur.execute("""UPDATE owner_state SET payload=%s, revision=revision+1,
                           updated_at=now() WHERE id=1 AND revision=%s RETURNING revision""",
                        (Jsonb(merged), revision))
            result = cur.fetchone()
            require(result is not None, "Concurrent portfolio update; retry from fresh state")
    print("New purchases saved:", len(candidates))
    print("Database revision:", result[0])
    print("SYNC APPLY: OK")
    return 0


def preview(days, apply=False, sales_preview=False):
    require(not (apply and sales_preview), "Sales preview cannot write to database")
    with psycopg.connect(DSN) as conn:
        with conn.cursor() as cur:
            cur.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            cur.execute("SELECT revision, payload FROM owner_state WHERE id=1")
            revision, payload = cur.fetchone()
            opening_assets = read_opening_assets(cur) if sales_preview else None
    if sales_preview:
        print("Staged HTX opening assets:", ", ".join(sorted(opening_assets)) or "none", flush=True)
    require(payload is not None, "Portfolio not initialized")
    state = State.model_validate(payload)
    existing = {t.id: t for t in state.tx if t.exchange == "HTX"}
    accounts = private_get(ACCOUNTS)
    spot = [str(a["id"]) for a in accounts if a.get("type") == "spot" and a.get("state") == "working"]
    require(len(spot) == 1, "Expected one active spot account")
    balances = spot_balances()
    recent = discover_orders(2)
    recent_ids = set()
    reviews = []
    assets = (set(balances) | set(state.targets) |
              {t.asset for t in existing.values() if t.type in ("buy", "sell")}) - {"USDT", "RUB"}
    for row in recent:
        if dec(row["field-amount"]) <= 0:
            continue
        symbol = str(row["symbol"])
        if not re.fullmatch(r"[a-z0-9]{1,40}usdt", symbol):
            reviews.append("Recent non-USDT order")
            continue
        assets.add(symbol[:-4].upper())
        recent_ids.add(str(row["id"]))
    require(len(assets) <= 40, "Pair safety limit reached")
    print("Database revision:", revision, flush=True)
    print("Scope days:", days, "| Selected USDT pairs:", len(assets), flush=True)
    cutoff = datetime.now(MSK) - timedelta(days=days)
    seen = set()
    known = 0
    candidates = []
    verified = set()
    spans = {}
    for asset in sorted(assets):
        try:
            rows = match_history(asset.lower() + "usdt", days)
            groups = defaultdict(list)
            for f in rows:
                oid = str(f["order-id"])
                require(re.fullmatch(r"[0-9]+", oid), "Invalid order ID")
                groups[oid].append(f)
            for oid, fills in groups.items():
                detail = private_get("/v1/order/orders/" + oid)
                if str(detail.get("account-id")) != spot[0]:
                    continue
                require(oid not in seen, "Order repeated across pairs")
                seen.add(oid)
                try:
                    t = build_trade(oid, asset, fills, detail, spot[0])
                    old = existing.get(oid)
                    if old is not None:
                        require(same_trade(old, t), "Stored trade differs")
                        known += 1
                    else:
                        candidates.append(t)
                    verified.add(oid)
                    spans[oid] = (min(int(f['created-at']) for f in fills),
                                  max(int(f['created-at']) for f in fills))
                except Exception:
                    reviews.append("Order requires review: " + asset + " / " + oid)
            print(asset + ": checked", flush=True)
        except Exception as exc:
            reviews.append("Pair scan failed: " + asset + " (" + type(exc).__name__ + ")")
    for oid in sorted(recent_ids - seen):
        reviews.append("Recent executed order not verified: " + oid)
    for t in existing.values():
        if t.type in ("buy", "sell") and local_date(t.date) >= cutoff and t.id not in seen:
            reviews.append("Stored recent trade not matched: " + t.asset + " / " + t.id)
    # Detect ambiguous manual records and sales without recorded inventory.
    # This is deliberately conservative; missing older basis must not be invented.
    for t in candidates:
        for old in existing.values():
            if old.id not in seen and old.type == t.type and old.asset == t.asset:
                if (abs(local_date(old.date) - local_date(t.date)) <= timedelta(days=1)
                    or (old.qty == t.qty and abs(old.amount - t.amount) <= D("0.00000001"))):
                    reviews.append("Possible manual duplicate: " + t.asset + " / " + t.id)
                    break
    with localcontext() as ctx:
        ctx.prec = 70
        inventory = defaultdict(lambda: D(0))
        affected = {t.asset for t in candidates}
        for t in sorted([t for t in existing.values() if t.type in ("buy", "sell")] + candidates,
                        key=lambda t: (local_date(t.date), t.id)):
            if t.type == "buy":
                inventory[t.asset] += t.qty - (t.fee if t.feeCoin == t.asset else D(0))
            else:
                inventory[t.asset] -= t.qty + (t.fee if t.feeCoin == t.asset else D(0))
                if inventory[t.asset] < 0 and t.asset in affected:
                    reviews.append("Insufficient recorded inventory: " + t.asset)
        for t in candidates:
            if t.type == "sell" and not sales_preview:
                reviews.append("Sale requires historical cost-basis review: " + t.asset + " / " + t.id)
        # Validate prospective schema but do not serialize or persist anything.
        State.model_validate({**payload, "tx": payload["tx"] + [t.model_dump(mode="json") for t in candidates]})
        print("===== BALANCE RECONCILIATION =====")
        for asset in sorted(set(inventory) | set(balances)):
            if asset == "USDT":
                continue
            actual = sum(balances.get(asset, {}).values(), D(0))
            print(f"{asset} | recorded+plan={inventory[asset]:f} | actual={actual:f} | delta={actual-inventory[asset]:f}")
            if asset in affected and actual < inventory[asset]:
                reviews.append("Planned inventory exceeds actual balance: " + asset)
    if sales_preview:
        sale_assets = {t.asset for t in candidates if t.type == "sell"}
        plans = []
        if sale_assets:
            final_balances = spot_balances()
            with localcontext() as ctx:
                ctx.prec = 70
                for asset in sorted(sale_assets):
                    if sum(balances.get(asset, {}).values(), D(0)) != sum(final_balances.get(asset, {}).values(), D(0)):
                        reviews.append("Balance changed during scan: " + asset)
            plans, sale_reviews = assess_sale_plan(
                [*existing.values(), *candidates], {t.id for t in candidates},
                verified, spans, final_balances, opening_assets=opening_assets)
            reviews.extend(sale_reviews)
        print("===== SALE ACCOUNTING PREVIEW (USDT ONLY) =====")
        print("New sale candidates:", sum(t.type == "sell" for t in candidates))
        print("Calculated sales:", len(plans))
        for row in plans:
            print(f"{row['asset']} | {row['id']} | out={row['out']:f} | net={row['proceeds']:f} | "
                  f"cost={row['cost']:.12f} | realized={row['pnl']:.12f} | remaining={row['remaining']:f}")
        print("RUB cost basis: not inferred")
        print("No sale will be saved in this mode")
    print("===== SYNCHRONIZATION PLAN =====")
    for t in candidates:
        print(f"{t.asset} | {t.type} | {t.id} | qty={t.qty:f} | USDT={t.amount:f}")
    print("Known verified orders:", known)
    print("New candidates:", len(candidates))
    print("Review items:", len(reviews))
    for item in reviews:
        print("REVIEW:", item)
    print("SYNC PREVIEW:", "REVIEW REQUIRED" if reviews else "OK")
    return persist_plan(revision, payload, candidates, reviews, apply=apply)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--days", type=int, default=7, choices=range(2, 46))
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--apply", action="store_true", help="Save only fully verified new purchases after a clean scan")
    mode.add_argument("--sales-preview", action="store_true", help="Read-only sale accounting; never saves")
    args = parser.parse_args()
    try:
        return preview(args.days, apply=args.apply, sales_preview=args.sales_preview)
    except HTXError as exc:
        # Only messages authored locally by HTXError are printed.
        print("STOP:", str(exc))
    except Exception as exc:
        print("STOP:", type(exc).__name__)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
