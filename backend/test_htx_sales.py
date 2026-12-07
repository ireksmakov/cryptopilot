"""Synthetic tests for the read-only HTX sale accounting gate.
Run with python -B -m unittest -v test_htx_sales in backend.
No network or database access.
"""
import unittest
from decimal import Decimal as D
from unittest.mock import Mock, patch

from htx_sync import assess_sale_plan, persist_plan, read_opening_assets
from htx_private import HTXError
from state_api import Trade


def trade(oid, side, date, qty, amount, fee="0", coin="USDT"):
    return Trade(id=oid, type=side, exchange="HTX", asset="BTC",
                 date=date, qty=qty, amount=amount, fee=fee, feeCoin=coin)


class SaleGateTests(unittest.TestCase):
    def setUp(self):
        self.buy = trade("1", "buy", "2026-01-01T10:00:00",
                         "0.01", "100", "0.001", "BTC")
        self.sell = trade("2", "sell", "2026-01-02T10:00:00",
                          "0.004", "60", "1")
        self.spans = {"1": (1000, 1100), "2": (2000, 2100)}

    def assess(self, rows=None, actual="0.005", verified=None, spans=None, opening_assets=frozenset()):
        return assess_sale_plan(
            rows if rows is not None else [self.buy, self.sell],
            {"2"}, verified if verified is not None else {"1", "2"},
            spans if spans is not None else self.spans,
            {"BTC": {"trade": D(actual)}}, opening_assets=opening_assets)

    def test_partial_sale_with_quote_fee(self):
        rows, reviews = self.assess()
        self.assertEqual(reviews, [])
        self.assertEqual(len(rows), 1)
        p = rows[0]
        self.assertEqual(p["out"], D("0.004"))
        self.assertEqual(p["proceeds"], D("59"))
        self.assertEqual(p["remaining"], D("0.005"))
        self.assertEqual(p["cost"].quantize(D("0.00000001")), D("44.44444444"))
        self.assertEqual(p["pnl"].quantize(D("0.00000001")), D("14.55555556"))
        self.assertEqual(p["remaining_cost"].quantize(D("0.00000001")), D("55.55555556"))

    def test_base_asset_sale_fee(self):
        sell = trade("2", "sell", self.sell.date, "0.004", "60", "0.001", "BTC")
        rows, reviews = self.assess([self.buy, sell], actual="0.004")
        self.assertEqual(reviews, [])
        self.assertEqual(rows[0]["out"], D("0.005"))
        self.assertEqual(rows[0]["proceeds"], D("60"))
        self.assertEqual(rows[0]["cost"].quantize(D("0.00000001")), D("55.55555556"))

    def test_full_exit(self):
        sell = trade("2", "sell", self.sell.date, "0.009", "120", "2")
        rows, reviews = self.assess([self.buy, sell], actual="0")
        self.assertEqual(reviews, [])
        self.assertEqual(rows[0]["remaining"], D(0))
        self.assertEqual(rows[0]["remaining_cost"], D(0))
        self.assertEqual(rows[0]["pnl"], D("18"))

    def test_unknown_opening_difference_blocks_sale(self):
        rows, reviews = self.assess(actual="0.0050000001")
        self.assertEqual(rows, [])
        self.assertTrue(any("balance reconciliation" in x for x in reviews))

    def test_registered_opening_blocks_even_exact_balance(self):
        rows, reviews = self.assess(opening_assets={"BTC"})
        self.assertEqual(rows, [])
        self.assertTrue(any("Staged opening balance" in x for x in reviews))

    def test_other_asset_opening_does_not_block(self):
        rows, reviews = self.assess(opening_assets={"ETH"})
        self.assertEqual(reviews, [])
        self.assertEqual(len(rows), 1)

    def test_missing_opening_evidence_blocks_sale(self):
        rows, reviews = self.assess(opening_assets=None)
        self.assertEqual(rows, [])
        self.assertTrue(any("evidence unavailable" in x for x in reviews))

    def test_read_opening_assets(self):
        cur = Mock()
        cur.fetchall.return_value = [("BTC",), ("ETH",)]
        self.assertEqual(read_opening_assets(cur), frozenset({"BTC", "ETH"}))
        cur.execute.assert_called_once_with(
            "SELECT asset FROM opening_balances WHERE exchange = %s", ("HTX",))
        cur.execute.side_effect = RuntimeError("Unavailable")
        with self.assertRaises(RuntimeError):
            read_opening_assets(cur)

    def test_missing_verified_history_blocks_sale(self):
        rows, reviews = self.assess(verified={"2"})
        self.assertEqual(rows, [])
        self.assertTrue(reviews)

    def test_overlapping_orders_block_sale(self):
        rows, reviews = self.assess(spans={"1": (1000, 2200), "2": (2000, 2100)})
        self.assertEqual(rows, [])
        self.assertTrue(reviews)

    def test_sale_exceeds_inventory(self):
        sell = trade("2", "sell", self.sell.date, "0.01", "120")
        rows, reviews = self.assess([self.buy, sell], actual="0")
        self.assertEqual(rows, [])
        self.assertTrue(reviews)

    def test_preview_and_review_do_not_write(self):
        def forbidden(*args, **kwargs):
            self.fail("Unexpected database connection")
        with patch("htx_sync.psycopg.connect", side_effect=forbidden):
            self.assertEqual(persist_plan(0, {"tx": []}, [self.sell], [], apply=False), 0)
            self.assertEqual(persist_plan(0, {"tx": []}, [self.sell], ["review"], apply=True), 2)
            with self.assertRaises(HTXError):
                persist_plan(0, {"tx": []}, [self.sell], [], apply=True)


if __name__ == "__main__":
    unittest.main()
