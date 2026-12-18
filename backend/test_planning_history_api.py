"""History API contract tests; no database, network or exchange access."""
import unittest
from unittest.mock import patch, MagicMock
from uuid import UUID
from fastapi import FastAPI, HTTPException, Response
from fastapi.testclient import TestClient
import psycopg
import planning_api as api

PLAN = UUID("00000000-0000-4000-8000-000000000001")

def page():
    return {"scope": "stored_plan_status_events_only", "plan_id": str(PLAN),
            "events": [{"event_id": 1, "event_type": "PLAN_CREATED",
                        "source": "RECONSTRUCTED"}],
            "has_more": False, "next_after_event_id": None}

class HistoryTests(unittest.TestCase):
    def setUp(self):
        for name, kwargs in [
            ("authorize", {}),
            ("psycopg.connect", {}),
            ("select_one", {"side_effect": lambda *a: {"plan_id": PLAN}}),
        ]:
            p = patch("planning_api." + name, **kwargs)
            setattr(self, name.replace(".", "_"), p.start())
            self.addCleanup(p.stop)
        self.cur = self.psycopg_connect.return_value.__enter__.return_value.cursor.return_value.__enter__.return_value
        self.cur.fetchone.return_value = {"history": page()}
        self.app = FastAPI()
        self.app.include_router(api.router)
        self.client = TestClient(self.app)
        self.url = "/plans/" + str(PLAN)

    def test_opt_in_and_sql_parameters(self):
        response = self.client.get(self.url, params={"history": "true", "history_limit": 1, "after_event_id": 0})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["cache-control"], "no-store")
        self.assertEqual(response.json()["history"], page())
        # The deployed baseline uses a stronger consistent-snapshot read.
        # Both forms must establish a read-only transaction before history SQL.
        sql_calls = [c.args[0] for c in self.cur.execute.call_args_list if c.args]
        self.assertIn(sql_calls[0], (
            "SET TRANSACTION READ ONLY",
            "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY",
        ))
        self.cur.execute.assert_any_call("SET LOCAL statement_timeout = '5s'")
        self.cur.execute.assert_any_call("SELECT cryptopilot_planning.plan_history(%s,%s,%s) AS history", (PLAN, 1, 0))

    def test_default_compatibility(self):
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200)
        self.assertNotIn("history", response.json())
        self.assertFalse(any("plan_history" in str(c) for c in self.cur.execute.call_args_list))

    def test_unauthorized(self):
        self.authorize.side_effect = HTTPException(403, "Forbidden")
        self.assertEqual(self.client.get(self.url + "?history=true").status_code, 403)
        self.psycopg_connect.assert_not_called()

    def test_missing_plan(self):
        self.select_one.side_effect = None
        self.select_one.return_value = None
        self.assertEqual(self.client.get(self.url + "?history=true").status_code, 404)
        self.assertFalse(any("plan_history" in str(c) for c in self.cur.execute.call_args_list))

    def test_invalid_queries(self):
        for q in ["history_limit=0", "history_limit=101", "after_event_id=-1",
                  "after_event_id=9223372036854775808", "after_event_id=no"]:
            with self.subTest(q=q):
                self.assertEqual(self.client.get(self.url + "?history=true&" + q).status_code, 422)
        self.psycopg_connect.assert_not_called()

    def test_pagination(self):
        result = page()
        result.update(has_more=True, next_after_event_id=7)
        result["events"][0]["event_id"] = 7
        self.cur.fetchone.return_value = {"history": result}
        response = self.client.get(self.url + "?history=true&history_limit=1&after_event_id=6")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["history"], result)
        self.cur.execute.assert_any_call("SELECT cryptopilot_planning.plan_history(%s,%s,%s) AS history", (PLAN, 1, 6))

    def test_invalid_reader_response(self):
        for bad in [None, {}, {**page(), "plan_id": "wrong"},
                    {**page(), "events": None}, {**page(), "has_more": True},
                    {**page(), "next_after_event_id": 1}]:
            with self.subTest(bad=bad):
                self.cur.fetchone.return_value = {"history": bad}
                response = self.client.get(self.url + "?history=true")
                self.assertEqual(response.status_code, 503)

    def test_database_failure(self):
        self.cur.execute.side_effect = psycopg.OperationalError("synthetic private detail")
        response = self.client.get(self.url + "?history=true")
        self.assertEqual(response.status_code, 503)
        self.assertNotIn("synthetic private detail", response.text)

if __name__ == "__main__":
    unittest.main()
