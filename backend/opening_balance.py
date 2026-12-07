"""Read-only opening inventory proposal. Never writes or places orders."""
from dataclasses import dataclass
from datetime import datetime, timezone, timedelta
from decimal import Decimal, localcontext
import argparse
import re
import json

D = Decimal
MSK = timezone(timedelta(hours=3))


def require(condition, message):
    if not condition:
        raise ValueError(message)


def dec(value):
    n = D(str(value))
    require(n.is_finite(), "Nonfinite decimal")
    return n


def utc(value):
    dt = datetime.fromisoformat(value)
    return (dt.replace(tzinfo=MSK) if dt.tzinfo is None else dt).astimezone(timezone.utc)


@dataclass(frozen=True)
class OpeningProposal:
    exchange: str
    asset: str
    before: str
    quantity: str
    cost_usdt: None
    cost_rub: None
    historical_estimate: str
    difference: str
    status: str = "review_required"


def propose(asset, trades, actual, anchor, tolerance=D("0.000000000000001")):
    """Infer quantity from current balance only if independently observed
    historical opening estimate agrees. This is a proposal, not provenance
    or a proof of complete history; never infer a zero cost basis.
    Scope is buy-only HTX history until withdrawals/sales are reconciled.
    """
    require(re.fullmatch(r"[A-Z0-9]{1,40}", asset) and asset not in ("USDT", "RUB"),
            "Unsupported asset")
    with localcontext() as ctx:
        ctx.prec = 70
        actual, anchor, tolerance = map(dec, (actual, anchor, tolerance))
        require(actual >= 0 and anchor > 0 and D(0) <= tolerance <= D("0.000000000000001"),
                "Invalid opening evidence")
        require(bool(trades), "No recorded history")
        require(all(t["exchange"] == "HTX" and t["asset"] == asset and t["type"] == "buy"
                    for t in trades), "Only buy-only HTX history supported")
        ids = [t["id"] for t in trades]
        require(len(ids) == len(set(ids)), "Duplicate order")
        net = D(0)
        for t in trades:
            q, fee = dec(t["qty"]), dec(t["fee"])
            require(q > 0 and fee >= 0 and t["feeCoin"] in (asset, "USDT"),
                    "Invalid quantity or fee")
            received = q - (fee if t["feeCoin"] == asset else D(0))
            require(received > 0, "Invalid net quantity")
            net += received
        opening = actual - net
        require(opening > 0, "No positive opening quantity")
        require(abs(opening - anchor) <= tolerance, "Historical opening does not reconcile")
        before = min(utc(t["date"]) for t in trades).isoformat()
        return OpeningProposal("HTX", asset, before, format(opening, "f"),
                               None, None, format(anchor, "f"),
                               format(opening - anchor, "f"))


def self_test():
    rows = [
        dict(exchange="HTX", asset="BTC", type="buy", id="a",
             date="2026-01-01T10:00:00", qty="0.2", fee="0.001", feeCoin="BTC"),
        dict(exchange="HTX", asset="BTC", type="buy", id="b",
             date="2026-01-02T10:00:00", qty="0.3", fee="0.01", feeCoin="USDT"),
    ]
    p = propose("BTC", rows, "0.499000123456789012", "0.000000123456789")
    assert D(p.quantity) == D("0.000000123456789012")
    assert p.cost_usdt is None and p.cost_rub is None
    assert p.before == "2026-01-01T07:00:00+00:00"
    assert p.status == "review_required"
    print("Exact decimal and unknown basis: OK")
    cases = [
        (rows, "0.499000123456789012", "0.0000002"),
        (rows + [rows[0]], "0.6", "0.1"),
        ([{**rows[0], "type": "sell"}], "0.3", "0.1"),
        (rows, "0.499", "0.000000123456789"),
    ]
    for trades, actual, anchor in cases:
        try:
            propose("BTC", trades, actual, anchor)
        except ValueError:
            continue
        raise AssertionError("Unsafe proposal accepted")
    print("Mismatch, duplicate, sale and zero opening rejected: OK")
    print("OPENING SELF TEST: OK")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--self-test", action="store_true")
    args = parser.parse_args()
    if args.self_test:
        self_test()
    else:
        parser.error("Use --self-test or import propose for a read-only reconciliation")


if __name__ == "__main__":
    main()
