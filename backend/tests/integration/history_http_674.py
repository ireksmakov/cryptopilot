"""Real PostgreSQL + FastAPI ASGI integration, disposable clone only.
Run as OS postgres with a private test token. No Nginx or exchange access.
"""
import os
import secrets
import tempfile
from pathlib import Path
from unittest.mock import patch
from uuid import UUID

import psycopg
from fastapi import FastAPI
from fastapi.testclient import TestClient
import state_api
import planning_api

DB = "cryptopilot_httpcheck_674"
DSN = "isolated-history-http-test"
REAL_CONNECT = psycopg.connect
MISSING = UUID("ffffffff-0000-4000-8000-000000067468")

def require(condition, message):
    if not condition:
        raise AssertionError(message)

def connection(app_role=False, **kwargs):
    # Explicit connection parameters, no production DSN or credential.
    conn = REAL_CONNECT(dbname=DB, user="postgres", host="/var/run/postgresql",
                        connect_timeout=3, autocommit=True,
                        options="-c statement_timeout=15000 -c lock_timeout=5000" +
                        (" -c role=cryptopilot" if app_role else ""), **kwargs)
    try:
        # The application's connections use dict_row; use a tuple cursor for the guard.
        from psycopg.rows import tuple_row
        with conn.cursor(row_factory=tuple_row) as cur:
            cur.execute("SELECT current_database(), current_user, session_user, "
                        "(SELECT datconnlimit FROM pg_database WHERE datname=current_database())")
            require(cur.fetchone() == (DB, "cryptopilot" if app_role else "postgres",
                                       "postgres", 0), "Database identity or role mismatch")
        conn.autocommit = False
        return conn
    except BaseException:
        conn.close()
        raise

def guarded_connect(dsn, **kwargs):
    require(dsn == DSN, "Unexpected application DSN")
    require(set(kwargs) <= {"row_factory"}, "Unexpected application connection arguments")
    return connection(True, **kwargs)

def snapshot():
    with connection() as conn:
        return conn.execute(
            "SELECT to_jsonb(p), "
            "(SELECT jsonb_agg(to_jsonb(h) ORDER BY event_id) "
            " FROM cryptopilot_execution.plan_status_events h WHERE h.plan_id=p.plan_id) "
            "FROM cryptopilot_planning.topup_plans p"
        ).fetchall()

def main():
    require(os.geteuid() != 0, "Do not run integration Python as root")
    baseline = snapshot()
    require(len(baseline) == 1, "Expected exactly one historical plan")
    original, events = baseline[0]
    plan = UUID(original["plan_id"])
    require(plan != MISSING and len(events) == 1, "Unexpected historical baseline")
    first = events[0]
    require(first["event_id"] == 35 and first["event_type"] == "PLAN_CREATED"
            and first["source"] == "RECONSTRUCTED"
            and first["new_status"] == "AWAITING_CONFIRMATION", "Historical baseline mismatch")
    with connection(True) as conn:
        try:
            conn.execute("SELECT event_id FROM cryptopilot_execution.plan_status_events")
        except psycopg.errors.InsufficientPrivilege:
            conn.rollback()
        else:
            raise AssertionError("Private table readable by application role")
    print("01 ISOLATED DATABASE AND ROLE: OK")

    with tempfile.TemporaryDirectory(prefix="history-token-") as directory:
        token = secrets.token_hex(32)
        path = Path(directory) / "proxy-token"
        path.write_text(token, encoding="ascii")
        path.chmod(0o600)
        headers = {"x-cryptopilot-proxy": token}
        write_headers = {**headers, "origin": state_api.ORIGIN}
        app = FastAPI()
        app.include_router(planning_api.router)
        url = "/plans/" + str(plan)
        with patch.object(state_api, "TOKEN", path), patch.object(planning_api, "DSN", DSN), \
                patch.object(psycopg, "connect", side_effect=guarded_connect), TestClient(app) as client:
            def get(params=None, **kw):
                response = client.get(url, params=params, headers=headers, **kw)
                require(response.status_code == 200, "Authorized plan read failed: " + str(response.status_code))
                require(response.headers.get("cache-control") == "no-store", "Missing no-store")
                return response.json()

            def post(action, h=write_headers):
                payload = {"action": action, "confirm": True}
                if action == "cancel":
                    payload["reason"] = "Synthetic isolated HTTP integration"
                response = client.post(url, json=payload, headers=h)
                require(response.status_code == 200, "Terminal action failed: " + str(response.status_code))
                require(response.headers.get("cache-control") == "no-store", "Missing no-store")
                return response.json()["result"]

            for h in ({}, {"x-cryptopilot-proxy": "invalid"}):
                require(client.get(url, params={"history": True}, headers=h).status_code == 403,
                        "Unauthorized read accepted")
            require(client.post(url, json={"action": "archive", "confirm": True},
                                headers=headers).status_code == 403, "Missing origin accepted")
            require(client.post(url, content="{}", headers=write_headers).status_code == 415,
                    "Non-JSON write accepted")
            for params in ({"history_limit": 0}, {"history_limit": 101}, {"after_event_id": -1}):
                require(client.get(url, params=params, headers=headers).status_code == 422,
                        "Invalid pagination accepted")
            require(client.get("/plans/" + str(MISSING), params={"history": True},
                               headers=headers).status_code == 404, "Missing plan not rejected")
            print("02 REAL AUTHORIZATION AND VALIDATION: OK")

            require("history" not in get(), "History not opt-in")
            initial = get({"history": True, "lifecycle": True, "completion": True, "archive": True})
            h = initial["history"]
            require(h["scope"] == "stored_plan_status_events_only"
                    and h["plan_id"] == str(plan) and len(h["events"]) == 1
                    and h["events"][0]["event_id"] == first["event_id"]
                    and h["events"][0]["source"] == "RECONSTRUCTED"
                    and "metadata" not in h["events"][0]
                    and h["has_more"] is False and h["next_after_event_id"] is None,
                    "Historical response mismatch")
            require(initial["lifecycle"]["status"] == "AWAITING_CONFIRMATION"
                    and initial["completion"] is None and initial["archive"] is None,
                    "Initial lifecycle mismatch")
            print("03 RECONSTRUCTED HISTORY AND OPT-IN: OK")

            require(post("cancel") == "CANCELLED", "Cancellation failed")
            require(post("cancel") == "ALREADY_CANCELLED", "Cancellation retry failed")
            require(post("archive") == "ARCHIVED", "Archive failed")
            require(post("archive") == "ALREADY_ARCHIVED", "Archive retry failed")
            final = get({"history": True, "lifecycle": True, "completion": True, "archive": True})
            require(final["lifecycle"]["status"] == "ARCHIVED"
                    and final["completion"] is None
                    and final["archive"]["terminal_status"] == "CANCELLED",
                    "Archived lifecycle mismatch")
            require(len(final["history"]["events"]) == 3, "Duplicate or missing event")
            print("04 LIVE CANCELLATION AND ARCHIVE WITH RETRIES: OK")

            cursor = 0
            seen = []
            for i in range(3):
                page = get({"history": True, "history_limit": 1, "after_event_id": cursor})["history"]
                require(len(page["events"]) == 1, "Page size mismatch")
                event = page["events"][0]
                require(event["event_id"] > cursor and "metadata" not in event, "Invalid event projection")
                seen.append(event)
                cursor = event["event_id"]
                require(page["has_more"] is (i < 2), "Pagination has_more mismatch")
                require(page["next_after_event_id"] == (cursor if i < 2 else None),
                        "Pagination cursor mismatch")
            require([e["source"] for e in seen] == ["RECONSTRUCTED", "LIVE", "LIVE"]
                    and [e["new_status"] for e in seen] ==
                    ["AWAITING_CONFIRMATION", "CANCELLED", "ARCHIVED"]
                    and [e["previous_status"] for e in seen] ==
                    [None, "AWAITING_CONFIRMATION", "CANCELLED"], "Broken history chain")
            require(seen == final["history"]["events"], "Pagination differs from full read")
            empty = get({"history": True, "after_event_id": cursor})["history"]
            require(empty["events"] == [] and empty["has_more"] is False, "Empty page mismatch")
            print("05 MIXED HISTORY CURSOR PAGINATION: OK")

    after = snapshot()
    require(len(after) == 1 and after[0][0] == original
            and len(after[0][1]) == 3 and after[0][1][0] == first,
            "Original plan or reconstructed event changed")
    print("06 ORIGINAL PLAN AND EVENT PRESERVED: OK")
    print("===== 67.4.6.6.8 REAL HTTP POSTGRESQL INTEGRATION PASSED =====")

if __name__ == "__main__":
    main()
