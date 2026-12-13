"""Emit a PostgreSQL journal test, or explicitly persist an isolated review.

Run as the application OS user. Execute the resulting private SQL as the
database owner in a fresh psql session with ON_ERROR_STOP. No API requests.
Default is ROLLBACK. --persist-review creates review-only records, never postings.
The schema must not exist; duplicate runs fail closed.
"""
import argparse
import json
from decimal import localcontext
from pathlib import Path

from htx_archive_preview import load_archive
from htx_journal_preview import journal
from htx_merge_preflight import snapshot

SQL = r"""
CREATE TEMP TABLE journal_input (payload jsonb NOT NULL) ON COMMIT DROP;
INSERT INTO journal_input VALUES
    (convert_from(decode('__PAYLOAD_HEX__','hex'),'UTF8')::jsonb);

DO $check$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM owner_state o CROSS JOIN journal_input i
        WHERE o.id=1
          AND o.revision=(i.payload->>'revision')::bigint
          AND jsonb_array_length(o.payload->'tx')=(i.payload->>'working_count')::int
    ) THEN
        RAISE EXCEPTION 'Working revision changed; rerun test';
    END IF;
END
$check$;

CREATE TEMP TABLE expected_scenarios ON COMMIT DROP AS
SELECT s.key AS scenario, s.value AS info,
       i.payload->>'archive_sha256' AS digest,
       i.payload->>'algorithm_version' AS version,
       (i.payload->>'revision')::bigint AS revision
FROM journal_input i
CROSS JOIN LATERAL jsonb_each(i.payload->'scenarios') s;

INSERT INTO cryptopilot_journal_review.runs
    (exchange, archive_sha256, scenario, algorithm_version, owner_revision)
SELECT 'HTX',digest,scenario,version,revision FROM expected_scenarios;

CREATE TEMP TABLE expected_events ON COMMIT DROP AS
SELECT r.run_id,
       e->>'category' AS category,
       e->>'source_id' AS source_id,
       (e->>'utc')::timestamptz AS event_utc,
       e->>'disposition' AS disposition,
       e->'metadata' AS metadata,
       e->>'review' AS reason,
       e->'legs' AS legs
FROM expected_scenarios s
JOIN cryptopilot_journal_review.runs r USING (scenario)
CROSS JOIN LATERAL jsonb_array_elements(s.info->'rows') e;

INSERT INTO cryptopilot_journal_review.events
    (run_id,category,source_id,event_utc,disposition,metadata)
SELECT run_id,category,source_id,event_utc,disposition,metadata
FROM expected_events;

CREATE TEMP TABLE expected_legs ON COMMIT DROP AS
SELECT e.run_id,e.category,e.source_id,l.n::int AS leg_no,
       l.v->>'asset' AS asset,(l.v->>'delta')::numeric AS delta,
       l.v->>'purpose' AS purpose
FROM expected_events e
CROSS JOIN LATERAL jsonb_array_elements(e.legs) WITH ORDINALITY l(v,n);

INSERT INTO cryptopilot_journal_review.quantity_legs
    (run_id,category,source_id,leg_no,asset,delta,purpose)
SELECT run_id,category,source_id,leg_no,asset,delta,purpose
FROM expected_legs;

INSERT INTO cryptopilot_journal_review.review_items
    (run_id,category,source_id,reason)
SELECT run_id,category,source_id,reason FROM expected_events WHERE reason IS NOT NULL;

CREATE TEMP TABLE expected_balances ON COMMIT DROP AS
SELECT r.run_id,b.key AS asset,b.value::numeric AS quantity,
       coalesce((s.info->'minima'->>b.key)::numeric,0) AS minimum
FROM expected_scenarios s
JOIN cryptopilot_journal_review.runs r USING (scenario)
CROSS JOIN LATERAL jsonb_each_text(s.info->'balances') b;

CREATE TEMP TABLE actual_balances ON COMMIT DROP AS
WITH grouped AS (
    SELECT l.run_id,l.asset,e.event_utc,sum(l.delta) AS change
    FROM cryptopilot_journal_review.quantity_legs l
    JOIN cryptopilot_journal_review.events e USING(run_id,category,source_id)
    GROUP BY l.run_id,l.asset,e.event_utc
), running AS (
    SELECT *,sum(change) OVER (
        PARTITION BY run_id,asset ORDER BY event_utc
        ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW
    ) AS balance
    FROM grouped
)
SELECT run_id,asset,sum(change) AS quantity,
       least(0,min(balance)) AS minimum
FROM running GROUP BY run_id,asset;

DO $check$
BEGIN
    IF (SELECT count(*) FROM cryptopilot_journal_review.runs) <> 2 THEN
        RAISE EXCEPTION 'Scenario count mismatch';
    END IF;
    IF EXISTS (
        SELECT 1 FROM cryptopilot_journal_review.runs r
        JOIN expected_scenarios s USING(scenario)
        WHERE (SELECT count(*) FROM cryptopilot_journal_review.events e
               WHERE e.run_id=r.run_id) <> jsonb_array_length(s.info->'rows')
    ) THEN RAISE EXCEPTION 'Event count mismatch'; END IF;

    IF EXISTS (
        SELECT run_id,category,source_id,event_utc,disposition,metadata
        FROM expected_events
        EXCEPT
        SELECT run_id,category,source_id,event_utc,disposition,metadata
        FROM cryptopilot_journal_review.events
    ) THEN RAISE EXCEPTION 'Event contents mismatch'; END IF;

    IF (SELECT count(*) FROM expected_legs) <>
       (SELECT count(*) FROM cryptopilot_journal_review.quantity_legs)
       OR EXISTS (
        SELECT * FROM expected_legs
        EXCEPT
        SELECT run_id,category,source_id,leg_no,asset,delta,purpose
        FROM cryptopilot_journal_review.quantity_legs
    ) THEN RAISE EXCEPTION 'Leg contents mismatch'; END IF;

    IF (SELECT count(*) FROM expected_events WHERE reason IS NOT NULL) <>
       (SELECT count(*) FROM cryptopilot_journal_review.review_items)
       OR EXISTS (
        SELECT run_id,category,source_id,reason FROM expected_events WHERE reason IS NOT NULL
        EXCEPT
        SELECT run_id,category,source_id,reason FROM cryptopilot_journal_review.review_items
    ) THEN RAISE EXCEPTION 'Review queue mismatch'; END IF;

    IF EXISTS (
        SELECT 1 FROM expected_balances x FULL JOIN actual_balances y USING(run_id,asset)
        WHERE coalesce(x.quantity,0)<>coalesce(y.quantity,0)
           OR coalesce(x.minimum,0)<>coalesce(y.minimum,0)
    ) THEN RAISE EXCEPTION 'SQL balance or minimum mismatch'; END IF;

    IF has_schema_privilege('cryptopilot','cryptopilot_journal_review','USAGE') THEN
        RAISE EXCEPTION 'Unexpected application access';
    END IF;

    RAISE NOTICE 'Both scenarios: OK';
    RAISE NOTICE 'Source events and exact quantity legs: OK';
    RAISE NOTICE 'Review queue preservation: OK';
    RAISE NOTICE 'SQL balance and minimum cross-check: OK';
    RAISE NOTICE 'Application access blocked: OK';
END
$check$;

SELECT r.scenario,
       (SELECT count(*) FROM cryptopilot_journal_review.events e WHERE e.run_id=r.run_id) AS events,
       (SELECT count(*) FROM cryptopilot_journal_review.quantity_legs l WHERE l.run_id=r.run_id) AS legs,
       (SELECT count(*) FROM cryptopilot_journal_review.review_items q WHERE q.run_id=r.run_id) AS reviews,
       (SELECT count(*) FROM actual_balances b WHERE b.run_id=r.run_id AND b.minimum<0) AS negative_assets
FROM cryptopilot_journal_review.runs r ORDER BY r.scenario;

SELECT r.scenario,b.asset,b.quantity,b.minimum
FROM actual_balances b JOIN cryptopilot_journal_review.runs r USING(run_id)
WHERE b.asset IN ('BTC','GRAM','TON','XRP','USDT')
ORDER BY r.scenario,b.asset;

SELECT count(*) AS order_evidence_not_loaded FROM cryptopilot_journal_review.order_evidence;
SELECT count(*) AS basis_not_loaded FROM cryptopilot_journal_review.position_basis;
ROLLBACK;
"""

def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive")
    parser.add_argument("--sha256", required=True)
    parser.add_argument("--algorithm-version", required=True)
    parser.add_argument("--persist-review", action="store_true",
                        help="Commit the isolated review schema after all checks")
    args = parser.parse_args()
    with localcontext() as ctx:
        ctx.prec = 70
        data, digest = load_archive(args.archive, args.sha256)
        revision, tx, _ = snapshot()
        scenarios = {}
        for conditional, label in ((False,"reported_fee_currency"),(True,"conditional")):
            rows, balances, minima = journal(data, conditional)
            scenarios[label] = {"rows":rows,
                                "balances":{a:str(v) for a,v in balances.items()},
                                "minima":{a:str(v) for a,v in minima.items()}}
        payload = {"archive_sha256":digest,"algorithm_version":args.algorithm_version,
                   "revision":revision,"working_count":len(tx),"scenarios":scenarios}
        encoded = json.dumps(payload,ensure_ascii=False,allow_nan=False).encode("utf-8").hex()
        schema = Path(__file__).with_name("htx_unified_review_schema.sql").read_text()
        print("BEGIN ISOLATION LEVEL REPEATABLE READ;")
        print("SET LOCAL lock_timeout = '5s';")
        print("SET LOCAL statement_timeout = '30s';")
        if args.persist_review:
            # Take the lock before the transaction acquires a data snapshot.
            # Block concurrent owner_state writes only during the short SQL load.
            print("LOCK TABLE owner_state IN SHARE MODE;")
        print(schema)
        body = SQL.replace("__PAYLOAD_HEX__",encoded)
        if args.persist_review:
            if not body.endswith("ROLLBACK;\n") or body.count("ROLLBACK;") != 1:
                raise RuntimeError("Unexpected transaction terminator")
            body = body[:-len("ROLLBACK;\n")] + "COMMIT;\n"
        print(body)

if __name__ == "__main__":
    main()
