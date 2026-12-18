"""Regression coverage for the deployed terminal-operation contract.
All database calls and authorization are mocked; no exchange or network access.
"""
import unittest
from unittest.mock import patch, MagicMock
from uuid import UUID

from fastapi import FastAPI, HTTPException, Response
from fastapi.testclient import TestClient
from pydantic import ValidationError
import planning_api as api

PLAN = UUID("00000000-0000-4000-8000-000000000001")

class TerminalTests(unittest.TestCase):
    def test_terminal_validation(self):
        for action, model in (("complete", api.PlanCompletion),
                              ("archive", api.PlanArchiving)):
            valid = {"action": action, "confirm": True}
            self.assertIs(model.model_validate(valid).confirm, True)
            for bad in ({"confirm": False}, {"confirm": "true"}, {"confirm": 1},
                        {"action": "cancel"}, {"action": "delete"},
                        {"price_usdt": "10"}, {"reason": "extra"},
                        {"execution_id": "123"}):
                with self.subTest(action=action, bad=bad), self.assertRaises(ValidationError):
                    model.model_validate({**valid, **bad})

    def test_terminal_db(self):
        for action, model, save, fn, statuses in (
            ("complete", api.PlanCompletion, api.save_plan_completion,
             "owner_complete_plan", ("COMPLETED", "ALREADY_COMPLETED")),
            ("archive", api.PlanArchiving, api.save_plan_archiving,
             "owner_archive_plan", ("ARCHIVED", "ALREADY_ARCHIVED")),
        ):
            data = model(action=action, confirm=True)
            for status in statuses:
                with self.subTest(action=action, status=status), patch("planning_api.psycopg.connect") as db:
                    cur = db.return_value.__enter__.return_value.cursor.return_value.__enter__.return_value
                    result = {"result": status}
                    cur.fetchone.return_value = {"result": result}
                    self.assertEqual(save(PLAN, data), result)
                    cur.execute.assert_any_call("SET TRANSACTION ISOLATION LEVEL READ COMMITTED")
                    cur.execute.assert_any_call("SET LOCAL statement_timeout = '5s'")
                    cur.execute.assert_any_call("SET LOCAL lock_timeout = '3s'")
                    cur.execute.assert_any_call(
                        "SELECT cryptopilot_planning." + fn + "(%s,%s) AS result",
                        (PLAN, True))
            with patch("planning_api.psycopg.connect") as db:
                cur = db.return_value.__enter__.return_value.cursor.return_value.__enter__.return_value
                cur.fetchone.return_value = {"result": {"result": "UNEXPECTED"}}
                with self.assertRaises(HTTPException) as exc:
                    save(PLAN, data)
                self.assertEqual(exc.exception.status_code, 503)

    def test_terminal_http(self):
        app = FastAPI()
        app.include_router(api.router)
        url = "/plans/" + str(PLAN)
        with TestClient(app) as client:
            for action, status, target, other in (
                ("complete", "COMPLETED", "save_plan_completion", "save_plan_archiving"),
                ("archive", "ARCHIVED", "save_plan_archiving", "save_plan_completion"),
            ):
                valid = {"action": action, "confirm": True}
                with self.subTest(action=action), patch("planning_api.authorize", side_effect=HTTPException(403)), patch("planning_api." + target) as save:
                    self.assertEqual(client.post(url, json=valid).status_code, 403)
                    save.assert_not_called()
                with patch("planning_api.authorize") as auth, patch("planning_api." + target, return_value={"result": status}) as save, patch("planning_api." + other) as alternate, patch("planning_api.save_plan_cancellation") as cancel, patch("planning_api.save_execution_confirmation") as link:
                    for bad in ({"confirm": False}, {"confirm": "true"}, {"execution_id": "123"}, {"reason": "extra"}):
                        self.assertEqual(client.post(url, json={**valid, **bad}).status_code, 422)
                    save.assert_not_called()
                    response = client.post(url, json=valid)
                    self.assertEqual(response.status_code, 200)
                    self.assertEqual(response.json(), {"result": status})
                    self.assertEqual(response.headers["cache-control"], "no-store")
                    self.assertEqual(auth.call_args.kwargs, {"write": True})
                    save.assert_called_once()
                    self.assertEqual(save.call_args.args[0], PLAN)
                    self.assertIs(save.call_args.args[1].confirm, True)
                    alternate.assert_not_called()
                    cancel.assert_not_called()
                    link.assert_not_called()

    def test_terminal_summaries_and_history_together(self):
        page = {"scope": "stored_plan_status_events_only", "plan_id": str(PLAN),
                "events": [], "has_more": False, "next_after_event_id": None}
        completion = {"financial_snapshot": {}}
        archive = {"archive_snapshot": {}, "terminal_status": "COMPLETED"}
        with patch("planning_api.authorize"), patch("planning_api.psycopg.connect") as db, patch("planning_api.select_one", side_effect=lambda *a: {"plan_id": PLAN}):
            cur = db.return_value.__enter__.return_value.cursor.return_value.__enter__.return_value
            cur.fetchone.side_effect = [{"history": page}, {"completion": completion}, {"archive": archive}]
            result = api.get_plan(PLAN, MagicMock(), Response(), completion=True,
                                  archive=True, history=True)
            self.assertEqual(result["completion"], completion)
            self.assertEqual(result["archive"], archive)
            self.assertEqual(result["history"], page)
            self.assertEqual(cur.execute.call_args_list[0].args[0],
                             "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            cur.execute.assert_any_call("SELECT cryptopilot_planning.completion_summary(%s) AS completion", (PLAN,))
            cur.execute.assert_any_call("SELECT cryptopilot_planning.archive_summary(%s) AS archive", (PLAN,))

    def test_invalid_terminal_summary_rejected(self):
        for flag, payload in (
            ("completion", {"financial_snapshot": None}),
            ("archive", {"archive_snapshot": {}, "terminal_status": "PARTIAL"}),
        ):
            with self.subTest(flag=flag), patch("planning_api.authorize"), patch("planning_api.psycopg.connect") as db, patch("planning_api.select_one", side_effect=lambda *a: {"plan_id": PLAN}):
                cur = db.return_value.__enter__.return_value.cursor.return_value.__enter__.return_value
                cur.fetchone.return_value = {flag: payload}
                with self.assertRaises(HTTPException) as exc:
                    api.get_plan(PLAN, MagicMock(), Response(), **{flag: True})
                self.assertEqual(exc.exception.status_code, 503)

if __name__ == "__main__":
    unittest.main()
