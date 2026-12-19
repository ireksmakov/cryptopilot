"""Exercise the completion path through ASGI against the disposable history clone.
Synthetic executions only; never contact an exchange or use production credentials.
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
from history_http_674 import connection, guarded_connect, snapshot, require, DSN

def fixtures():
    with connection() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                CREATE TEMP TABLE cp_purchases ON COMMIT DROP AS
                SELECT item->>'asset' AS asset, (item->>'amount_usdt')::numeric AS amount, ord
                FROM cryptopilot_planning.topup_plans p
                CROSS JOIN LATERAL jsonb_array_elements(p.snapshot->'purchases')
                    WITH ORDINALITY AS j(item,ord)
            """)
            cur.execute("""
                SELECT EXISTS (SELECT 1 FROM cp_purchases WHERE amount>0)
                AND NOT EXISTS (SELECT 1 FROM cp_purchases WHERE asset IS NULL
                    OR amount IS NULL OR amount<0 OR amount::text IN ('NaN','Infinity','-Infinity'))
                AND NOT EXISTS (SELECT asset FROM cp_purchases WHERE amount>0 GROUP BY asset HAVING count(*)>1)
            """)
            require(cur.fetchone()[0] is True, "Unsupported synthetic fixture baseline")
            cur.execute("""
                CREATE TEMP TABLE cp_fixtures ON COMMIT DROP AS
                WITH p AS (
                    SELECT asset,amount,row_number() OVER (ORDER BY ord) AS n
                    FROM cp_purchases WHERE amount>0
                ), legs AS (
                    SELECT asset,n,1 AS leg,CASE WHEN n=1 THEN amount/2 ELSE amount END AS amount FROM p
                    UNION ALL SELECT asset,n,2,amount-amount/2 FROM p WHERE n=1
                ), numbered AS (
                    SELECT asset,amount,row_number() OVER (ORDER BY n,leg) AS idx FROM legs
                )
                SELECT idx,asset,amount,'67469'||lpad(idx::text,5,'0')||repeat('0',20) AS execution_id
                FROM numbered
            """)
            cur.execute("""
                SELECT count(*) BETWEEN 2 AND 1000
                AND NOT EXISTS (SELECT 1 FROM cp_fixtures WHERE amount<=0)
                AND NOT EXISTS (SELECT 1 FROM cp_fixtures f JOIN cryptopilot_execution.fills x USING (execution_id))
                FROM cp_fixtures
            """)
            require(cur.fetchone()[0] is True, "Unsafe synthetic fixture")
            cur.execute("""
                INSERT INTO cryptopilot_execution.fills
                (execution_id,order_id,asset,executed_at,gross_qty,price_usdt,quote_amount_usdt,fee_qty,fee_asset,source)
                SELECT execution_id,execution_id,asset,clock_timestamp(),amount,1,amount,0,asset,'authenticated_htx_api'
                FROM cp_fixtures ORDER BY idx
            """)
            cur.execute("SELECT execution_id FROM cp_fixtures ORDER BY idx")
            return [r[0] for r in cur.fetchall()]

def main():
    require(os.geteuid() != 0, "Do not run as root")
    baseline = snapshot()
    require(len(baseline) == 1, "Expected one plan")
    original, events = baseline[0]
    require(len(events) == 1, "Expected one historical event")
    first = events[0]
    require(first["event_id"] == 35 and first["source"] == "RECONSTRUCTED"
            and first["new_status"] == "AWAITING_CONFIRMATION", "Baseline mismatch")
    plan = UUID(original["plan_id"])
    with connection() as conn:
        require(conn.execute("""
            SELECT NOT EXISTS (SELECT 1 FROM cryptopilot_execution.plan_fill_links)
            AND NOT EXISTS (SELECT 1 FROM cryptopilot_execution.plan_completions)
            AND NOT EXISTS (SELECT 1 FROM cryptopilot_execution.plan_archives)
            AND NOT EXISTS (SELECT 1 FROM cryptopilot_execution.plan_cancellations)
        """).fetchone()[0] is True, "Unexpected terminal records")
    ids = fixtures()
    print("01 ISOLATED SYNTHETIC EXECUTIONS PREPARED: OK")
    with tempfile.TemporaryDirectory(prefix="completion-token-") as directory:
        token = secrets.token_hex(32)
        path = Path(directory) / "proxy-token"
        path.write_text(token, encoding="ascii")
        path.chmod(0o600)
        headers = {"x-cryptopilot-proxy": token, "origin": state_api.ORIGIN}
        app = FastAPI()
        app.include_router(planning_api.router)
        url = "/plans/" + str(plan)
        with patch.object(state_api, "TOKEN", path), patch.object(planning_api, "DSN", DSN), \
                patch.object(psycopg, "connect", side_effect=guarded_connect), TestClient(app) as client:
            def get(params):
                r = client.get(url, params=params, headers=headers)
                require(r.status_code == 200 and r.headers.get("cache-control") == "no-store",
                        "Read failed: " + str(r.status_code))
                return r.json()

            def post(payload):
                r = client.post(url, json=payload, headers=headers)
                require(r.status_code == 200 and r.headers.get("cache-control") == "no-store",
                        "Write failed: " + str(r.status_code))
                return r.json()["result"]

            for action in ("complete", "archive"):
                require(client.post(url, json={"action": action, "confirm": True}).status_code == 403,
                        "Unauthorized terminal operation accepted")
                require(client.post(url, json={"action": action, "confirm": False}, headers=headers).status_code == 422,
                        "Unconfirmed terminal operation accepted")
            require(get({"lifecycle": True})["lifecycle"]["status"] == "AWAITING_CONFIRMATION",
                    "Initial lifecycle changed")
            print("02 TERMINAL AUTHORIZATION AND VALIDATION: OK")

            for i, execution_id in enumerate(ids):
                payload = {"execution_id": execution_id, "confirm": True, "reason": "Synthetic completion integration"}
                require(post(payload) == "OWNER_CONFIRMED", "Confirmation failed")
                if i == 0:
                    require(post(payload) == "ALREADY_CONFIRMED", "Confirmation retry failed")
                expected = "AMOUNTS_COVERED" if i == len(ids)-1 else "PARTIAL"
                require(get({"lifecycle": True})["lifecycle"]["status"] == expected, "Coverage mismatch")
            print("03 PARTIAL AND FULL COVERAGE WITH RETRY: OK")

            require(post({"action": "complete", "confirm": True}) == "COMPLETED", "Completion failed")
            require(post({"action": "complete", "confirm": True}) == "ALREADY_COMPLETED", "Completion retry failed")
            completed = get({"lifecycle": True, "completion": True, "archive": True})
            require(completed["lifecycle"]["status"] == "COMPLETED"
                    and isinstance(completed["completion"]["financial_snapshot"], dict)
                    and completed["archive"] is None, "Completion summary mismatch")
            require(post({"action": "archive", "confirm": True}) == "ARCHIVED", "Archive failed")
            require(post({"action": "archive", "confirm": True}) == "ALREADY_ARCHIVED", "Archive retry failed")
            archived = get({"lifecycle": True, "completion": True, "archive": True})
            require(archived["lifecycle"]["status"] == "ARCHIVED"
                    and archived["completion"] == completed["completion"]
                    and archived["archive"]["terminal_status"] == "COMPLETED"
                    and isinstance(archived["archive"]["archive_snapshot"], dict), "Archive summary mismatch")
            print("04 COMPLETION AND ARCHIVE WITH RETRIES: OK")

            cursor = 0
            seen = []
            while True:
                page = get({"history": True, "history_limit": 2, "after_event_id": cursor})["history"]
                require(page["scope"] == "stored_plan_status_events_only" and page["plan_id"] == str(plan),
                        "History page scope mismatch")
                for event in page["events"]:
                    require(event["event_id"] > cursor and "metadata" not in event, "History order or projection mismatch")
                    cursor = event["event_id"]
                    seen.append(event)
                require(len(seen) <= len(ids)+3, "Duplicate history")
                if not page["has_more"]:
                    require(page["next_after_event_id"] is None, "Unexpected final cursor")
                    break
                require(len(page["events"]) == 2 and page["next_after_event_id"] == cursor, "Invalid cursor")
            expected = ["AWAITING_CONFIRMATION"] + ["PARTIAL"]*(len(ids)-1) + ["AMOUNTS_COVERED","COMPLETED","ARCHIVED"]
            require([e["new_status"] for e in seen] == expected
                    and [e["previous_status"] for e in seen] == [None]+expected[:-1]
                    and [e["source"] for e in seen] == ["RECONSTRUCTED"]+["LIVE"]*(len(ids)+2)
                    and [e["event_type"] for e in seen] ==
                        ["PLAN_CREATED"]+["EXECUTION_CONFIRMED"]*len(ids)+["PLAN_COMPLETED","PLAN_ARCHIVED"]
                    and [e["execution_id"] for e in seen[1:-2]] == ids, "History chain mismatch")
            print("05 COMPLETE MIXED HISTORY WITHOUT DUPLICATES: OK")

    after = snapshot()
    require(len(after) == 1 and after[0][0] == original
            and len(after[0][1]) == len(ids)+3 and after[0][1][0] == first,
            "Original plan or event modified")
    with connection() as conn:
        row = conn.execute("""
            SELECT (SELECT count(*) FROM cryptopilot_execution.plan_fill_links),
                   (SELECT count(*) FROM cryptopilot_execution.plan_completions),
                   (SELECT count(*) FROM cryptopilot_execution.plan_archives),
                   (SELECT count(*) FROM cryptopilot_execution.plan_cancellations)
        """).fetchone()
        require(row == (len(ids), 1, 1, 0), "Unexpected lifecycle records")
    print("06 ORIGINAL PLAN AND EVENT PRESERVED: OK")
    print("===== 67.4.6.6.9 COMPLETION HTTP INTEGRATION PASSED =====")

if __name__ == "__main__":
    main()
