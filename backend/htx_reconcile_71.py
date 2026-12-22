"""Stage 71.1: conservative reconciliation preview. No writes or exchange trading.
Only complete, verified spot orders are inputs to the pure planner.
A matching order identifier is necessary for an automatic link proposal.
"""
import argparse
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import re

MSK = timezone(timedelta(hours=3))
D = Decimal
SIDES = ("buy", "sell")


def order_key(value):
    m = re.fullmatch(r"(?:htx-)?([0-9]+)", str(value), re.IGNORECASE)
    return m.group(1) if m else None


def when(value):
    d = datetime.fromisoformat(value)
    return d.replace(tzinfo=MSK) if d.tzinfo is None else d.astimezone(MSK)


def economics(row):
    return (row["type"], row["asset"], D(str(row["qty"])),
            D(str(row["amount"])), D(str(row["fee"])), row["feeCoin"])


def close_time(old, new):
    # The existing ledger stores MSK. Minute precision is accepted only
    # alongside an exact order ID and exact economic fields.
    a, b = when(old["date"]), when(new["date"])
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}", old["date"]):
        return a == b.replace(second=0, microsecond=0)
    return a == b


def possible(old, new):
    if old["type"] != new["type"] or old["asset"] != new["asset"]:
        return False
    return (abs(when(old["date"]) - when(new["date"])) <= timedelta(days=1)
            or (D(str(old["qty"])) == D(str(new["qty"]))
                and D(str(old["amount"])) == D(str(new["amount"]))))


def plan(existing, incoming):
    """No mutation. Returns proposed actions; no action is authorization to write."""
    old_by_key = defaultdict(list)
    for old in existing:
        if old["exchange"] == "HTX" and order_key(old["id"]) is not None:
            old_by_key[order_key(old["id"])].append(old)
    ids = set()
    for new in incoming:
        key = order_key(new["id"])
        if (new["exchange"] != "HTX" or new["type"] not in SIDES
                or key is None or new["id"] != key or key in ids):
            raise ValueError("Invalid or repeated verified order")
        ids.add(key)
    unmatched = [old for old in existing if old["exchange"] == "HTX"
                 and old["type"] in SIDES and order_key(old["id"]) not in ids]
    actions = []
    for new in incoming:
        key = new["id"]
        exact = old_by_key.get(key, [])
        near = [old for old in unmatched if possible(old, new)]
        if len(exact) > 1:
            actions.append(("review_alias_collision", key, None))
        elif exact and (economics(exact[0]) != economics(new)
                        or not close_time(exact[0], new)):
            actions.append(("review_id_conflict", key, None))
        elif near:
            # Even an exact-ID row may coexist with a second manual copy.
            # Do not silently choose, delete, or merge a no-ID record.
            actions.append(("review_possible_duplicate", key, None))
        elif exact:
            old = exact[0]
            if old["id"] == key and old["date"] == new["date"]:
                actions.append(("known", key, None))
            else:
                proposed = {**old, "id": key, "date": new["date"]}
                # Preserve manual RUB basis and notes; preview only.
                actions.append(("link_ready", key, proposed))
        else:
            actions.append(("new_" + new["type"], key, dict(new)))
    return actions, unmatched


def self_test():
    from copy import deepcopy
    n = 0

    def check(value):
        nonlocal n
        if not value:
            raise AssertionError("Scenario " + str(n + 1))
        n += 1

    def trade(oid="100", **kw):
        return dict(id=oid, exchange="HTX", type="buy", asset="BTC",
                    date="2026-12-22T13:55:20", qty="0.002", amount="100",
                    fee="0.000002", feeCoin="BTC", fx=None, note="", **{}) | kw

    def action(old, new):
        return plan(old, new)[0][0]

    b = trade()
    check(action([], [b])[0] == "new_buy")
    check(action([], [trade(type="sell")])[0] == "new_sell")
    check(action([b], [b])[0] == "known")
    check(action([trade("100", amount="101")], [b])[0] == "review_id_conflict")
    check(action([trade("100", fee="0")], [b])[0] == "review_id_conflict")
    check(action([trade("100", feeCoin="USDT")], [b])[0] == "review_id_conflict")
    check(action([trade("100", type="sell")], [b])[0] == "review_id_conflict")
    check(action([trade("100", asset="ETH")], [b])[0] == "review_id_conflict")
    check(action([trade("100", date="2026-12-22T12:55")], [b])[0] == "review_id_conflict")
    m = trade("htx-100", date="2026-12-22T13:55", fx="84.123", note="Manual note")
    before = deepcopy(m)
    kind, key, proposal = action([m], [b])
    check(kind == "link_ready" and key == "100")
    check(proposal["id"] == "100" and proposal["date"] == b["date"])
    check(proposal["fx"] == "84.123" and proposal["note"] == "Manual note")
    check(m == before)
    check(action([proposal], [b])[0] == "known")
    check(action([trade("100", date="2026-12-22T10:55:20+00:00")], [b])[0] == "link_ready")
    check(action([trade("uuid")], [b])[0] == "review_possible_duplicate")
    check(action([trade("uuid", date="2026-12-01T10:00")], [b])[0] == "review_possible_duplicate")
    check(action([trade("uuid", amount="99")], [b])[0] == "review_possible_duplicate")
    check(action([b, trade("uuid")], [b])[0] == "review_possible_duplicate")
    check(action([b, m], [b])[0] == "review_alias_collision")
    check(action([trade("100", exchange="Bybit")], [b])[0] == "new_buy")
    check(action([trade("100", type="p2p", asset="USDT")], [b])[0] == "review_id_conflict")
    check(action([trade("uuid", type="p2p", asset="USDT")], [b])[0] == "new_buy")
    check(action([trade("100", qty="0.0020", amount="100.00")], [b])[0] == "known")
    c = trade("101")
    check([x[0] for x in plan([b, c], [b, c])[0]] == ["known", "known"])
    check([x[0] for x in plan([trade("uuid")], [b, c])[0]] ==
          ["review_possible_duplicate", "review_possible_duplicate"])
    check(len(plan([trade("uuid")], [])[1]) == 1)
    check(action([trade("uuid", asset="ETH")], [b])[0] == "new_buy")
    check(action([trade("100", date="2026-12-22T13:55:21")], [b])[0] == "review_id_conflict")
    for invalid in ([b, b], [trade("uuid")], [trade(exchange="Bybit")],
                    [trade(type="p2p")], [trade("htx-100")]):
        try:
            plan([], invalid)
        except ValueError:
            check(True)
        else:
            check(False)
    print("RECONCILIATION SELF-TEST:", n, "/", n, "OK", flush=True)


def audit(days):
    # Runtime-only dependencies: self-test does not access credentials or DB.
    import psycopg
    from state_api import DSN, State
    from htx_private import ACCOUNTS, private_get, spot_balances, discover_orders, match_history
    from htx_sync import build_trade

    with psycopg.connect(DSN) as conn:
        with conn.cursor() as cur:
            cur.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            cur.execute("SELECT revision, payload FROM owner_state WHERE id=1")
            revision, payload = cur.fetchone()
    state = State.model_validate(payload)
    old = [t.model_dump(mode="json") for t in state.tx]
    print("STATE REVISION:", revision, flush=True)
    spot = [str(a["id"]) for a in private_get(ACCOUNTS)
            if a.get("type") == "spot" and a.get("state") == "working"]
    if len(spot) != 1:
        raise ValueError("Expected one spot account")
    assets = (set(spot_balances()) | set(state.targets) |
              {t.asset for t in state.tx if t.exchange == "HTX" and t.type in SIDES}) - {"USDT", "RUB"}
    recent_ids = set()
    problems = Counter()
    for order in discover_orders(1):
        if D(str(order["field-amount"])) <= 0:
            continue
        symbol = str(order["symbol"])
        if not re.fullmatch(r"[a-z0-9]{1,40}usdt", symbol):
            problems["non_usdt_order"] += 1
            continue
        assets.add(symbol[:-4].upper())
        recent_ids.add(str(order["id"]))
    if len(assets) > 40:
        raise ValueError("Pair safety limit")
    incoming, seen = [], set()
    print("SCAN DAYS:", days, "| PAIRS:", len(assets), flush=True)
    for i, asset in enumerate(sorted(assets), 1):
        try:
            groups = defaultdict(list)
            for fill in match_history(asset.lower() + "usdt", days):
                oid = str(fill["order-id"])
                if not re.fullmatch(r"[0-9]+", oid):
                    raise ValueError("Invalid order")
                groups[oid].append(fill)
            for oid, fills in groups.items():
                detail = private_get("/v1/order/orders/" + oid)
                if str(detail.get("account-id")) != spot[0]:
                    continue
                if oid in seen:
                    raise ValueError("Repeated order")
                seen.add(oid)
                try:
                    t = build_trade(oid, asset, fills, detail, spot[0])
                    incoming.append(t.model_dump(mode="json"))
                except Exception:
                    problems["unverified_order"] += 1
        except Exception:
            problems["pair_scan_failed"] += 1
        print("PAIR SCAN:", i, "/", len(assets), flush=True)
    problems["recent_order_not_verified"] += len(recent_ids - {t["id"] for t in incoming})
    actions, unmatched = plan(old, incoming)
    counts = Counter(a[0] for a in actions)
    cutoff = datetime.now(MSK) - timedelta(days=days)
    recent_unmatched = sum(when(t["date"]) >= cutoff for t in unmatched)
    print("VERIFIED EXCHANGE ORDERS:", len(incoming))
    for k in ("known", "link_ready", "new_buy", "new_sell", "review_alias_collision",
              "review_id_conflict", "review_possible_duplicate"):
        print(k.upper() + ":", counts[k])
    print("UNMATCHED HTX SPOT RECORDS IN WINDOW:", recent_unmatched)
    print("HTX P2P RECORDS (OUTSIDE SCOPE):", sum(t["exchange"] == "HTX" and t["type"] == "p2p" for t in old))
    for k, v in sorted(problems.items()):
        print("SCAN " + k.upper() + ":", v)
    with psycopg.connect(DSN) as conn:
        with conn.cursor() as cur:
            cur.execute("SET TRANSACTION READ ONLY")
            cur.execute("SELECT revision FROM owner_state WHERE id=1")
            changed = cur.fetchone()[0] != revision
    print("STATE REVISION CHANGED DURING SCAN:", changed)
    blocked = changed or recent_unmatched or any(problems.values()) or any(k.startswith("review_") for k in counts)
    print("PREVIEW:", "REVIEW REQUIRED" if blocked else "NO CONFLICTS IN SCANNED SCOPE")
    print("NO WRITES; NO AUTO-IMPORT APPROVAL; OLDER / OTHER PAIRS AND P2P NOT VERIFIED")
    print("===== CRYPTOPILOT RECONCILIATION 71.1 AUDIT COMPLETE =====", flush=True)
    return 2 if blocked else 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--audit", action="store_true")
    parser.add_argument("--days", type=int, choices=range(1, 8), default=1)
    args = parser.parse_args()
    self_test()
    if args.audit:
        try:
            return audit(args.days)
        except Exception as exc:
            print("STOP: AUDIT FAILED:", type(exc).__name__)
            print("NO WRITES")
            return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
