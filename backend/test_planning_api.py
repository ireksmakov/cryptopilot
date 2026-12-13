"""Synthetic tests: no database, network, or exchange writes."""
import unittest
from copy import deepcopy
from decimal import Decimal
from unittest.mock import patch, MagicMock
from fastapi import HTTPException
from pydantic import ValidationError
from planning_api import Plan, amounts, same_plan, get_plan
from main import app
from uuid import UUID
from fastapi import Response

def example():
    return {
        "plan_id": "00000000-0000-4000-8000-000000000001",
        "source_revision": 0,
        "balance_observed_at": "2026-01-01T00:00:00Z",
        "rules_observed_at": "2026-01-01T00:00:00Z",
        "funding_currency": "RUB",
        "funding_amount": "3000",
        "funding_rate": "83",
        "funding_rate_source": "manual_p2p",
        "fee_percent": "0.2",
        "additional_minimum_usdt": "0",
        "targets": {"BTC": "70", "ETH": "30"},
        "purchases": [
            {"asset": "BTC", "amount_usdt": "10.12345678", "price_usdt": "50000",
             "min_usdt": "1", "max_usdt": "100", "value_precision": 8, "amount_precision": 6},
            {"asset": "ETH", "amount_usdt": "20", "price_usdt": "2000",
             "min_usdt": "1", "max_usdt": "100", "value_precision": 8, "amount_precision": 4}
        ]
    }

class PlanningTests(unittest.TestCase):
    def test_exact_amounts(self):
        plan = Plan.model_validate(example())
        budget, spent, fees, remaining, snap = amounts(plan)
        self.assertEqual(budget, Decimal("36.144578313253"))
        self.assertEqual(spent, Decimal("30.12345678"))
        self.assertEqual(fees, Decimal("0.06024691356"))
        self.assertEqual(spent + remaining, budget)
        self.assertEqual(snap["validation"], "client_calculation_not_exchange_verified")
        self.assertEqual(snap["purchases"][1]["estimated_quantity"], "0.009980000000000000")

    def test_reject_invalid(self):
        for mutation in (
            lambda p: p.update(funding_rate="0"),
            lambda p: p.update(funding_currency="USDT"),
            lambda p: p.update(fee_percent="100"),
            lambda p: p.update(balance_observed_at="2026-01-01T00:00:00"),
            lambda p: p.update(funding_amount="1"),
            lambda p: p.update(targets={"BTC":"70","ETH":"31"}),
            lambda p: p["purchases"].append(deepcopy(p["purchases"][0])),
            lambda p: p["purchases"][0].update(amount_usdt="0.5"),
            lambda p: p["purchases"][0].update(amount_usdt="10.123456789"),
            lambda p: p["purchases"][0].update(price_usdt="0"),
            lambda p: p.update(tx=[]),
        ):
            with self.subTest(mutation=mutation):
                data = example()
                mutation(data)
                with self.assertRaises(ValidationError):
                    Plan.model_validate(data)

    def test_usdt(self):
        data = example()
        data.update(funding_currency="USDT", funding_rate=None,
                    funding_rate_source="not_applicable", funding_amount="35")
        self.assertEqual(amounts(Plan.model_validate(data))[0], Decimal("35"))

    def test_retry(self):
        snap = amounts(Plan.model_validate(example()))[4]
        self.assertEqual(same_plan({"snapshot":snap}, snap), {"snapshot":snap})
        with self.assertRaises(HTTPException) as exc:
            same_plan({"snapshot":snap}, {})
        self.assertEqual(exc.exception.status_code, 409)

    def test_execution_summary_opt_in(self):
        plan_id = UUID(example()["plan_id"])
        summary = {"scope": "owner_confirmed_links_only", "confirmed_fills": 0}
        with patch("planning_api.authorize") as auth, patch("planning_api.psycopg.connect") as db, patch("planning_api.select_one") as select:
            cur = db.return_value.__enter__.return_value.cursor.return_value.__enter__.return_value
            cur.fetchone.return_value = {"summary": summary}
            select.side_effect = lambda *args: {"plan_id": plan_id}
            request = MagicMock()
            response = Response()
            result = get_plan(plan_id, request, response, execution=True)
            auth.assert_called_once_with(request)
            self.assertEqual(response.headers["cache-control"], "no-store")
            self.assertEqual(result["execution"], summary)
            cur.execute.assert_any_call("SELECT cryptopilot_planning.execution_summary(%s) AS summary", (plan_id,))
            cur.reset_mock()
            self.assertNotIn("execution", get_plan(plan_id, request, Response()))
            self.assertFalse(any("execution_summary" in str(c) for c in cur.execute.call_args_list))
            cur.fetchone.return_value = {"summary": None}
            with self.assertRaises(HTTPException) as exc:
                get_plan(plan_id, request, Response(), execution=True)
            self.assertEqual(exc.exception.status_code, 503)

    def test_execution_summary_unauthorized(self):
        with patch("planning_api.authorize", side_effect=HTTPException(403)), patch("planning_api.psycopg.connect") as db:
            with self.assertRaises(HTTPException) as exc:
                get_plan(UUID(example()["plan_id"]), MagicMock(), Response(), execution=True)
            self.assertEqual(exc.exception.status_code, 403)
            db.assert_not_called()

    def test_routes(self):
        # Use the public OpenAPI builder, including lazily included routers.
        # openapi_url=None disables the HTTP endpoint, not schema generation.
        paths = app.openapi()["paths"]
        routes = {(path, method.upper()) for path, operations in paths.items()
                  for method in operations if method in ("get", "post", "put", "patch", "delete", "head", "options", "trace")}
        for path, method in (("/plans","GET"),("/plans","POST"),("/plans/{plan_id}","GET"),("/health","GET")):
            self.assertIn((path, method), routes)

if __name__ == "__main__":
    unittest.main()
