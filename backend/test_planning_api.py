"""Synthetic tests: no database, network, or exchange writes."""
import unittest
import asyncio
import json
from starlette.requests import Request
from copy import deepcopy
from decimal import Decimal
from unittest.mock import patch, MagicMock
from fastapi import HTTPException
from pydantic import ValidationError
from planning_api import (Plan, amounts, same_plan, get_plan, ExecutionConfirmation,
                          post_execution_confirmation, save_execution_confirmation,
                          PlanCancellation, save_plan_cancellation,
                          PlanTerminalAction, save_terminal_action)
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

    def test_execution_candidates(self):
        plan_id = UUID(example()["plan_id"])
        page = {"scope": "stored_verified_unlinked_fills_only", "candidates": []}
        with patch("planning_api.authorize") as auth, patch("planning_api.psycopg.connect") as db, patch("planning_api.select_one", return_value={"plan_id": plan_id}):
            cur = db.return_value.__enter__.return_value.cursor.return_value.__enter__.return_value
            cur.fetchone.return_value = {"candidates": page}
            request = MagicMock()
            result = get_plan(plan_id, request, Response(), candidates=True, limit=20, offset=0)
            auth.assert_called_once_with(request)
            self.assertEqual(result["execution_candidates"], page)
            cur.execute.assert_any_call("SET TRANSACTION READ ONLY")
            cur.execute.assert_any_call("SELECT cryptopilot_planning.execution_candidates(%s,%s,%s) AS candidates",
                                        (plan_id, 20, 0))

    def test_confirmation_validation(self):
        valid = {"execution_id": "123", "reason": " explicit ", "confirm": True}
        self.assertEqual(ExecutionConfirmation.model_validate(valid).reason, "explicit")
        for change in ({"confirm": False}, {"confirm": "true"}, {"confirm": 1},
                       {"reason": " "}, {"execution_id": 123}, {"execution_id": "1;2"},
                       {"price_usdt": "100"}):
            with self.subTest(change=change), self.assertRaises(ValidationError):
                ExecutionConfirmation.model_validate({**valid, **change})

    def test_confirmation_database_call(self):
        plan_id = UUID(example()["plan_id"])
        data = ExecutionConfirmation(execution_id="123", reason="explicit", confirm=True)
        with patch("planning_api.psycopg.connect") as db:
            cur = db.return_value.__enter__.return_value.cursor.return_value.__enter__.return_value
            for status in ("OWNER_CONFIRMED", "ALREADY_CONFIRMED"):
                cur.fetchone.return_value = {"result": status}
                self.assertEqual(save_execution_confirmation(plan_id, data)["result"], status)
                cur.execute.assert_any_call("SELECT cryptopilot_planning.owner_confirm_execution(%s,%s,%s) AS result",
                                            (plan_id, "123", "explicit"))

    def test_confirmation_http_authorization_and_body(self):
        plan_id = UUID(example()["plan_id"])
        async def invoke(payload, response):
            async def receive():
                return {"type": "http.request", "body": json.dumps(payload).encode(), "more_body": False}
            return await post_execution_confirmation(plan_id, Request({"type":"http"}, receive), response)
        valid = {"execution_id": "123", "reason": "explicit", "confirm": True}
        with patch("planning_api.authorize", side_effect=HTTPException(403)), patch("planning_api.save_execution_confirmation") as save:
            with self.assertRaises(HTTPException) as exc:
                asyncio.run(invoke(valid, Response()))
            self.assertEqual(exc.exception.status_code, 403)
            save.assert_not_called()
        with patch("planning_api.authorize") as auth, patch("planning_api.save_execution_confirmation", return_value={"result":"OWNER_CONFIRMED"}) as save:
            response = Response()
            with self.assertRaises(HTTPException) as exc:
                asyncio.run(invoke({**valid, "confirm":False}, response))
            self.assertEqual(exc.exception.status_code, 422)
            save.assert_not_called()
            self.assertEqual(asyncio.run(invoke(valid, response))["result"], "OWNER_CONFIRMED")
            self.assertEqual(auth.call_args.kwargs, {"write":True})
            self.assertEqual(response.headers["cache-control"], "no-store")
            save.assert_called_once()

    def test_cancellation_validation(self):
        valid = {"action":"cancel","reason":" explicit ","confirm":True}
        self.assertEqual(PlanCancellation.model_validate(valid).reason, "explicit")
        for change in ({"action":"delete"}, {"confirm":False}, {"confirm":"true"},
                       {"reason":" \t "}, {"reason":"x"*1001}, {"execution_id":"123"},
                       {"reason":"a\x00b"}):
            with self.subTest(change=change), self.assertRaises(ValidationError):
                PlanCancellation.model_validate({**valid, **change})

    def test_cancellation_db(self):
        plan_id = UUID(example()["plan_id"])
        data = PlanCancellation(action="cancel",reason="explicit",confirm=True)
        with patch("planning_api.psycopg.connect") as db:
            cur = db.return_value.__enter__.return_value.cursor.return_value.__enter__.return_value
            for status in ("CANCELLED","ALREADY_CANCELLED"):
                result = {"result":status,"plan_id":str(plan_id),"reason":"explicit"}
                cur.fetchone.return_value = {"result":result}
                self.assertEqual(save_plan_cancellation(plan_id,data), result)
                cur.execute.assert_any_call("SELECT cryptopilot_planning.owner_cancel_plan(%s,%s) AS result",
                                            (plan_id,"explicit"))

    def test_cancellation_http(self):
        plan_id = UUID(example()["plan_id"])
        valid = {"action":"cancel","reason":"explicit","confirm":True}
        async def invoke(payload, response):
            async def receive():
                return {"type":"http.request","body":json.dumps(payload).encode(),"more_body":False}
            return await post_execution_confirmation(plan_id,Request({"type":"http"},receive),response)
        with patch("planning_api.authorize",side_effect=HTTPException(403)), patch("planning_api.save_plan_cancellation") as save:
            with self.assertRaises(HTTPException) as exc:
                asyncio.run(invoke(valid,Response()))
            self.assertEqual(exc.exception.status_code,403)
            save.assert_not_called()
        with patch("planning_api.authorize") as auth, patch("planning_api.save_plan_cancellation",return_value={"result":"CANCELLED"}) as save, patch("planning_api.save_execution_confirmation") as link:
            for bad in ({**valid,"confirm":False},{**valid,"execution_id":"123"}):
                with self.assertRaises(HTTPException) as exc:
                    asyncio.run(invoke(bad,Response()))
                self.assertEqual(exc.exception.status_code,422)
            save.assert_not_called()
            response = Response()
            self.assertEqual(asyncio.run(invoke(valid,response))["result"],"CANCELLED")
            self.assertEqual(auth.call_args.kwargs,{"write":True})
            self.assertEqual(response.headers["cache-control"],"no-store")
            save.assert_called_once()
            link.assert_not_called()

    def test_lifecycle_opt_in(self):
        plan_id = UUID(example()["plan_id"])
        state = {"scope":"owner_confirmed_links_only","status":"CANCELLED"}
        cancellation = {"reason":"explicit","cancelled_at":"2026-01-01T00:00:00Z"}
        with patch("planning_api.authorize"), patch("planning_api.psycopg.connect") as db, patch("planning_api.select_one",side_effect=lambda *a: {"plan_id":plan_id}):
            cur = db.return_value.__enter__.return_value.cursor.return_value.__enter__.return_value
            cur.fetchone.return_value = {"lifecycle":state,"cancellation":cancellation,"terminal":{}}
            result = get_plan(plan_id,MagicMock(),Response(),lifecycle=True)
            self.assertEqual(result["lifecycle"],state)
            self.assertEqual(result["cancellation"],cancellation)
            self.assertEqual(result["terminal"],{})
            self.assertNotIn("lifecycle",get_plan(plan_id,MagicMock(),Response()))

    def test_terminal_validation(self):
        for action in ("complete","archive"):
            valid = {"action":action,"reason":" explicit ","confirm":True}
            self.assertEqual(PlanTerminalAction.model_validate(valid).reason,"explicit")
            for bad in ({"confirm":False},{"confirm":"true"},{"reason":" "},
                        {"action":"cancel"},{"action":"delete"},{"price_usdt":"10"}):
                with self.subTest(bad=bad), self.assertRaises(ValidationError):
                    PlanTerminalAction.model_validate({**valid,**bad})

    def test_terminal_db(self):
        plan_id = UUID(example()["plan_id"])
        with patch("planning_api.psycopg.connect") as db:
            cur = db.return_value.__enter__.return_value.cursor.return_value.__enter__.return_value
            for action, statuses in (("complete",("COMPLETED","ALREADY_COMPLETED")),
                                     ("archive",("ARCHIVED","ALREADY_ARCHIVED"))):
                data = PlanTerminalAction(action=action,reason="explicit",confirm=True)
                for status in statuses:
                    result = {"result":status}
                    cur.fetchone.return_value = {"result":result}
                    self.assertEqual(save_terminal_action(plan_id,data),result)
                    cur.execute.assert_any_call("SELECT cryptopilot_planning.owner_terminal_action(%s,%s,%s) AS result",
                                                (plan_id,action,"explicit"))

    def test_terminal_http(self):
        plan_id = UUID(example()["plan_id"])
        async def invoke(payload, response):
            async def receive():
                return {"type":"http.request","body":json.dumps(payload).encode(),"more_body":False}
            return await post_execution_confirmation(plan_id,Request({"type":"http"},receive),response)
        for action,status in (("complete","COMPLETED"),("archive","ARCHIVED")):
            valid = {"action":action,"reason":"explicit","confirm":True}
            with patch("planning_api.authorize",side_effect=HTTPException(403)), patch("planning_api.save_terminal_action") as save:
                with self.assertRaises(HTTPException) as exc:
                    asyncio.run(invoke(valid,Response()))
                self.assertEqual(exc.exception.status_code,403)
                save.assert_not_called()
            with patch("planning_api.authorize") as auth, patch("planning_api.save_terminal_action",return_value={"result":status}) as save, patch("planning_api.save_plan_cancellation") as cancel, patch("planning_api.save_execution_confirmation") as link:
                for bad in ({**valid,"confirm":False},{**valid,"execution_id":"123"}):
                    with self.assertRaises(HTTPException) as exc:
                        asyncio.run(invoke(bad,Response()))
                    self.assertEqual(exc.exception.status_code,422)
                save.assert_not_called()
                response = Response()
                self.assertEqual(asyncio.run(invoke(valid,response))["result"],status)
                self.assertEqual(auth.call_args.kwargs,{"write":True})
                self.assertEqual(response.headers["cache-control"],"no-store")
                save.assert_called_once()
                cancel.assert_not_called()
                link.assert_not_called()

    def test_routes(self):
        # Use the public OpenAPI builder, including lazily included routers.
        # openapi_url=None disables the HTTP endpoint, not schema generation.
        paths = app.openapi()["paths"]
        routes = {(path, method.upper()) for path, operations in paths.items()
                  for method in operations if method in ("get", "post", "put", "patch", "delete", "head", "options", "trace")}
        for path, method in (("/plans","GET"),("/plans","POST"),("/plans/{plan_id}","GET"),("/plans/{plan_id}","POST"),("/health","GET")):
            self.assertIn((path, method), routes)

if __name__ == "__main__":
    unittest.main()
