"""Private archive preflight. Read-only DB and HTX API; never imports or trades."""
import argparse
import hashlib
import json
from collections import defaultdict, Counter
from datetime import datetime, timezone, timedelta
from decimal import Decimal, localcontext
from pathlib import Path

D = Decimal
MSK = timezone(timedelta(hours=3))
CST = timezone(timedelta(hours=8))
QTY_TOL = D("0.000000000001")
CASH_TOL = D("0.00000001")
BAL_TOL = D("0.000000000001")


def require(ok, msg):
    if not ok:
        raise ValueError(msg)


def dec(v):
    x = D(str(v))
    require(x.is_finite(), "Nonfinite decimal")
    return x


def utc(s, default=None):
    t = datetime.fromisoformat(s)
    if t.tzinfo is None:
        require(default is not None, "Timestamp without timezone")
        t = t.replace(tzinfo=default)
    return t.astimezone(timezone.utc).replace(microsecond=0)


def load_archive(path, expected):
    raw = Path(path).read_bytes()
    require(len(raw) <= 10_000_000, "Archive too large")
    digest = hashlib.sha256(raw).hexdigest()
    require(digest == expected.lower(), "Archive SHA256 mismatch")
    data = json.loads(raw, parse_float=D)
    require(data["format"] == "cryptopilot.htx.archive-review.v1"
            and data["mode"] == "review_only" and data["not_portfolio_import"] is True,
            "Unsupported archive")
    require(set(data["records"]) == {"withdraw", "transfer", "exchange", "deposit"},
            "Unexpected record categories")
    sources = {s["file"] for s in data["sources"]}
    require(len(sources) == len(data["sources"]), "Duplicate sources")
    ids = set()
    for kind, rows in data["records"].items():
        require(len(rows) == data["counts"][kind], "Record count mismatch")
        for r in rows:
            key = r["source_record_id"]
            require(key not in ids and r["_file"] in sources, "Duplicate or unknown source row")
            require(key == f'htx-archive:{r["_file"]}:{kind}:{r["_row"]}', "Invalid source ID")
            ids.add(key)
            field = {"withdraw":"withdraw_time", "transfer":"transfer_time",
                     "exchange":"deal_time", "deposit":"deposit_time"}[kind]
            require(utc(r[field], CST) == utc(r["time_utc"]), "Timestamp mismatch")
    p2p = data["p2p"]
    require(len(p2p) == data["counts"]["completed_p2p"], "P2P count mismatch")
    require(len({r["order_id"] for r in p2p}) == len(p2p), "Duplicate P2P order")
    for r in p2p:
        require(r["status"] == "Complete" and r["source_file"] in sources,
                "Invalid P2P record")
    return data, digest


def fill_groups(data):
    groups = defaultdict(list)
    for r in data["records"]["exchange"]:
        asset, quote = r["symbol_name"].upper().split("/")
        side = r["deal_type"].lower()
        require(quote == "USDT" and side in ("buy", "sell")
                and r["account_type"].lower() == "spot", "Unsupported execution")
        for field in ("volume", "amount", "price"):
            require(dec(r[field]) > 0, "Invalid fill value")
        require(dec(r["fee_amount"]) >= 0, "Invalid fee")
        groups[(asset, side, utc(r["time_utc"]))].append(r)
    return groups


def compare_orders(data, trades):
    groups = fill_groups(data)
    stored = defaultdict(list)
    for t in trades:
        if t.exchange == "HTX" and t.type in ("buy", "sell"):
            stored[(t.asset, t.type, utc(t.date, MSK))].append(t)
    matched = 0
    used = set()
    reviews = 0
    for key, ts in sorted(stored.items()):
        rows = groups.get(key, [])
        if not rows:
            print("NO ARCHIVE MATCH:", key[0], key[1], key[2].isoformat())
            reviews += 1
            continue
        if len(ts) != 1:
            print("AMBIGUOUS STORED ORDERS:", key[0], key[2].isoformat())
            reviews += len(ts)
            continue
        t = ts[0]
        qty = sum((dec(r["volume"]) for r in rows), D(0))
        cash = sum((dec(r["amount"]) for r in rows), D(0))
        fee = sum((dec(r["fee_amount"]) for r in rows), D(0))
        coins = {r["fee_currency"].upper() for r in rows}
        ok = (abs(qty-t.qty) <= QTY_TOL and abs(cash-t.amount) <= CASH_TOL
              and abs(fee-t.fee) <= QTY_TOL and coins == {t.feeCoin}
              and all(not r.get("fee_discount_currency") and
                      dec(r.get("fee_point_volume") or 0) == 0 for r in rows))
        print("CANDIDATE MATCH:" if ok else "REVIEW:",
              t.asset, t.type, key[2].isoformat(), "fills", len(rows))
        if ok:
            matched += 1
            used.update(r["source_record_id"] for r in rows)
        else:
            reviews += 1
    print("Stored orders matched provisionally:", matched)
    print("Archive executions covered by matches:", len(used))
    print("Other archive executions:", len(data["records"]["exchange"])-len(used))
    print("Stored orders requiring review:", reviews)
    print("Matches are not execution-ID proof; no rows removed.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive")
    parser.add_argument("--sha256", required=True)
    args = parser.parse_args()
    with localcontext() as ctx:
        ctx.prec = 70
        data, digest = load_archive(args.archive, args.sha256)
        groups = fill_groups(data)
        print("ARCHIVE SHA256:", digest)
        for k, v in data["counts"].items():
            print(k, v)
        print("Archive rows retained:", sum(data["counts"].values()))
        print("Spot time/asset/side groups (not order IDs):", len(groups))
        print("Nonstandard fee currencies:", sum(
            r["fee_currency"].upper() not in (r["symbol_name"].split("/")[0].upper(), "USDT")
            for r in data["records"]["exchange"]))
        print("P2P categories:", dict(Counter(
            r["side"] + " " + r["asset"] + "/" + r["payment_currency"] for r in data["p2p"])))
        import psycopg
        from state_api import DSN, State
        from htx_private import spot_balances
        with psycopg.connect(DSN) as conn:
            conn.read_only = True
            with conn.cursor() as cur:
                cur.execute("SELECT revision, payload FROM owner_state WHERE id=1")
                revision, payload = cur.fetchone()
                state = State.model_validate(payload)
                cur.execute("SELECT count(*) FROM opening_balances WHERE exchange='HTX'")
                opening = cur.fetchone()[0]
        print("DB revision:", revision)
        print("Stored transactions:", len(state.tx))
        print("Staged HTX opening balances:", opening)
        compare_orders(data, state.tx)
        balances = spot_balances()
        print("Live balance observed UTC:", datetime.now(timezone.utc).isoformat())
        print("Asset | Archive candidate | Live total | Delta | Status")
        candidate = data["balance_preview"]
        mismatches = 0
        for asset in sorted(set(candidate) | set(balances)):
            a = dec(candidate.get(asset, {}).get("archive_candidate", 0))
            b = sum(balances.get(asset, {}).values(), D(0))
            delta = b-a
            ok = abs(delta) <= BAL_TOL
            mismatches += not ok
            print(f"{asset} | {a:f} | {b:f} | {delta:f} | {'MATCH' if ok else 'REVIEW'}")
        print("Live balance mismatches:", mismatches)
        print("Archive balance candidates are precomputed, not independently rebuilt here.")
        print("No RUB basis inferred. No database or exchange writes performed.")
        print("ARCHIVE PREFLIGHT COMPLETED (not import approval)")


if __name__ == "__main__":
    main()
