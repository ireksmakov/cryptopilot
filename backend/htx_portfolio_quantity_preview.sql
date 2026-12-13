-- Read-only integration preview for the saved HTX journal.
-- This deliberately supports only the current fully linked BUY-only working ledger.
-- It is not a migration, cost calculation, or approval of either scenario.
BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY;
SET LOCAL statement_timeout = '30s';
SET LOCAL lock_timeout = '5s';

DO $check$
DECLARE
    rid bigint;
    other_id bigint;
    t record;
    q record;
    op record;
    prefix numeric;
    n integer;
BEGIN
    IF (SELECT count(*) FROM cryptopilot_journal_review.runs) <> 2 THEN
        RAISE EXCEPTION 'Expected exactly two isolated review runs';
    END IF;
    SELECT run_id INTO STRICT rid FROM cryptopilot_journal_review.runs
    WHERE exchange='HTX' AND scenario='conditional' AND status='review_only';
    SELECT run_id INTO STRICT other_id FROM cryptopilot_journal_review.runs
    WHERE exchange='HTX' AND scenario='reported_fee_currency' AND status='review_only';
    IF EXISTS (
        SELECT 1 FROM cryptopilot_journal_review.runs a
        CROSS JOIN cryptopilot_journal_review.runs b
        WHERE a.run_id=rid AND b.run_id=other_id
          AND (a.archive_sha256,a.algorithm_version,a.owner_revision)
              IS DISTINCT FROM (b.archive_sha256,b.algorithm_version,b.owner_revision)
    ) THEN RAISE EXCEPTION 'Scenario provenance mismatch'; END IF;
    IF EXISTS (
        SELECT category,source_id FROM cryptopilot_journal_review.events WHERE run_id=rid
        EXCEPT
        SELECT category,source_id FROM cryptopilot_journal_review.events WHERE run_id=other_id
    ) OR EXISTS (
        SELECT category,source_id FROM cryptopilot_journal_review.events WHERE run_id=other_id
        EXCEPT
        SELECT category,source_id FROM cryptopilot_journal_review.events WHERE run_id=rid
    ) THEN RAISE EXCEPTION 'Scenario source coverage differs'; END IF;

    IF EXISTS (
        SELECT category,source_id,order_id FROM cryptopilot_journal_review.order_links WHERE run_id=rid
        EXCEPT
        SELECT category,source_id,order_id FROM cryptopilot_journal_review.order_links WHERE run_id=other_id
    ) OR EXISTS (
        SELECT category,source_id,order_id FROM cryptopilot_journal_review.order_links WHERE run_id=other_id
        EXCEPT
        SELECT category,source_id,order_id FROM cryptopilot_journal_review.order_links WHERE run_id=rid
    ) THEN RAISE EXCEPTION 'Scenario order links differ'; END IF;

    IF NOT EXISTS (SELECT 1 FROM owner_state WHERE id=1) THEN
        RAISE EXCEPTION 'Working state missing';
    END IF;
    IF EXISTS (
        SELECT 1 FROM owner_state o CROSS JOIN LATERAL jsonb_array_elements(o.payload->'tx') x
        WHERE o.id=1 AND x->>'exchange'='HTX'
          AND (x->>'type' IS DISTINCT FROM 'buy' OR x->>'asset'='USDT'
               OR x->>'feeCoin' IS DISTINCT FROM x->>'asset')
    ) THEN RAISE EXCEPTION 'HTX ledger shape changed; new integration logic needed'; END IF;

    n := 0;
    FOR t IN
        SELECT x->>'id' AS order_id,x->>'asset' AS asset,
               (x->>'qty')::numeric AS qty,(x->>'fee')::numeric AS fee,
               (x->>'amount')::numeric AS amount
        FROM owner_state o CROSS JOIN LATERAL jsonb_array_elements(o.payload->'tx') x
        WHERE o.id=1 AND x->>'exchange'='HTX'
    LOOP
        n := n+1;
        SELECT count(DISTINCT l.source_id) AS fills,
            coalesce(sum(l.delta) FILTER (WHERE l.purpose='base' AND l.asset=t.asset),0) AS base,
            coalesce(sum(l.delta) FILTER (WHERE l.purpose='fee' AND l.asset=t.asset),0) AS fee,
            coalesce(sum(l.delta) FILTER (WHERE l.purpose='quote' AND l.asset='USDT'),0) AS quote,
            count(*) FILTER (WHERE NOT (
                (l.purpose IN ('base','fee') AND l.asset=t.asset)
                OR (l.purpose='quote' AND l.asset='USDT')
            )) AS other_legs
        INTO q
        FROM cryptopilot_journal_review.order_links k
        JOIN cryptopilot_journal_review.quantity_legs l USING(run_id,category,source_id)
        WHERE k.run_id=rid AND k.order_id=t.order_id;

        IF q.fills=0 OR q.base<>t.qty OR q.fee<>-t.fee
           OR abs(q.quote+t.amount)>0.000000000001 OR q.other_legs<>0
           OR NOT EXISTS (
               SELECT 1 FROM cryptopilot_journal_review.order_evidence e
               WHERE e.run_id=rid AND e.order_id=t.order_id AND e.api_fill_count=q.fills
           )
        THEN RAISE EXCEPTION 'Working order not covered by saved quantity legs'; END IF;
    END LOOP;
    IF n=0 OR n<>(SELECT count(*) FROM cryptopilot_journal_review.order_evidence WHERE run_id=rid)
       OR EXISTS (
        SELECT 1 FROM cryptopilot_journal_review.order_evidence e
        WHERE e.run_id=rid AND NOT EXISTS (
            SELECT 1 FROM owner_state o CROSS JOIN LATERAL jsonb_array_elements(o.payload->'tx') x
            WHERE o.id=1 AND x->>'exchange'='HTX' AND x->>'id'=e.order_id
        )
    ) THEN RAISE EXCEPTION 'Stale or missing order evidence'; END IF;

    FOR op IN SELECT * FROM opening_balances WHERE exchange='HTX' LOOP
        SELECT coalesce(sum(l.delta),0) INTO prefix
        FROM cryptopilot_journal_review.quantity_legs l
        JOIN cryptopilot_journal_review.events e USING(run_id,category,source_id)
        WHERE l.run_id=rid AND l.asset=op.asset AND e.event_utc<op.before_trade_at;
        IF abs(prefix-op.quantity)>0.000000000000001
           OR op.cost_usdt IS NOT NULL OR op.cost_rub IS NOT NULL
           OR EXISTS (
               SELECT 1 FROM cryptopilot_journal_review.order_links k
               JOIN cryptopilot_journal_review.events e USING(run_id,category,source_id)
               JOIN cryptopilot_journal_review.quantity_legs l USING(run_id,category,source_id)
               WHERE k.run_id=rid AND l.asset=op.asset AND e.event_utc<op.before_trade_at
           )
        THEN RAISE EXCEPTION 'Opening overlap requires review'; END IF;
    END LOOP;
    IF EXISTS (
        WITH changes AS (
            SELECT l.asset,e.event_utc,sum(l.delta) AS delta
            FROM cryptopilot_journal_review.quantity_legs l
            JOIN cryptopilot_journal_review.events e USING(run_id,category,source_id)
            WHERE l.run_id=rid GROUP BY l.asset,e.event_utc
        ), running AS (
            SELECT sum(delta) OVER(PARTITION BY asset ORDER BY event_utc) AS balance FROM changes
        ) SELECT 1 FROM running WHERE balance<0
    ) THEN RAISE EXCEPTION 'Conditional journal contains negative balances'; END IF;
    IF has_schema_privilege('cryptopilot','cryptopilot_journal_review','USAGE') THEN
        RAISE EXCEPTION 'Review schema must remain private';
    END IF;
    RAISE NOTICE 'Working HTX orders covered: % (provisional)',n;
    RAISE NOTICE 'Source coverage, saved links, opening overlap and quantity checks: OK';
END
$check$;

-- Decompose the single selected scenario; never add the working ledger to it.
WITH selected AS (
    SELECT run_id FROM cryptopilot_journal_review.runs
    WHERE exchange='HTX' AND scenario='conditional' AND status='review_only'
), qty AS (
    SELECT l.asset,sum(l.delta) AS candidate_quantity,
           coalesce(sum(l.delta) FILTER (WHERE k.order_id IS NOT NULL),0) AS linked_change
    FROM selected s JOIN cryptopilot_journal_review.quantity_legs l USING(run_id)
    LEFT JOIN cryptopilot_journal_review.order_links k USING(run_id,category,source_id)
    GROUP BY l.asset
), openings AS (
    SELECT asset,quantity FROM opening_balances WHERE exchange='HTX'
)
SELECT q.asset,q.candidate_quantity,q.linked_change,
       q.candidate_quantity-q.linked_change AS other_archive_change,
       coalesce(o.quantity,0) AS opening_already_in_archive
FROM qty q LEFT JOIN openings o USING(asset)
WHERE q.candidate_quantity<>0 OR q.linked_change<>0
ORDER BY q.asset;

SELECT r.scenario,count(*) AS events
FROM cryptopilot_journal_review.runs r
JOIN cryptopilot_journal_review.events e USING(run_id)
GROUP BY r.scenario ORDER BY 1;

SELECT count(*) AS unresolved_review_rows
FROM cryptopilot_journal_review.review_items;
SELECT count(*) AS basis_rows
FROM cryptopilot_journal_review.position_basis;
SELECT revision,jsonb_array_length(payload->'tx') AS transactions
FROM owner_state WHERE id=1;

ROLLBACK;
-- No production changes. An overlap check cannot resolve uncertain source data.
