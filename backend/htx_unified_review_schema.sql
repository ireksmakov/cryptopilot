-- Draft schema for an isolated, review-only quantity journal.
-- Run in a caller-controlled transaction. No COMMIT, no production postings.
-- Deliberately fail if the schema already exists; never replace existing data.
CREATE SCHEMA cryptopilot_journal_review;
REVOKE ALL ON SCHEMA cryptopilot_journal_review FROM PUBLIC, cryptopilot;

CREATE TABLE cryptopilot_journal_review.runs (
    run_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    exchange text NOT NULL CHECK (exchange = 'HTX'),
    archive_sha256 text NOT NULL CHECK (archive_sha256 ~ '^[0-9a-f]{64}$'),
    scenario text NOT NULL CHECK (scenario IN ('reported_fee_currency','conditional')),
    algorithm_version text NOT NULL CHECK (length(algorithm_version) > 0),
    owner_revision bigint NOT NULL CHECK (owner_revision >= 0),
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    status text NOT NULL DEFAULT 'review_only' CHECK (status = 'review_only'),
    UNIQUE (exchange, archive_sha256, scenario, algorithm_version, owner_revision)
);

-- Exactly one candidate event per source row per scenario.
-- The raw archive remains in its existing private storage.
CREATE TABLE cryptopilot_journal_review.events (
    run_id bigint NOT NULL REFERENCES cryptopilot_journal_review.runs(run_id),
    category text NOT NULL CHECK (category IN
        ('exchange','deposit','withdraw','transfer','completed_p2p')),
    source_id text NOT NULL CHECK (length(source_id) > 0),
    event_utc timestamptz,
    disposition text NOT NULL CHECK (length(disposition) > 0),
    metadata jsonb NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(metadata) = 'object'),
    PRIMARY KEY (run_id, category, source_id),
    CHECK (event_utc IS NOT NULL OR category = 'completed_p2p')
);

-- Signed quantity changes, not monetary double-entry postings.
-- No rounding and no default zero for missing financial values.
CREATE TABLE cryptopilot_journal_review.quantity_legs (
    run_id bigint NOT NULL,
    category text NOT NULL,
    source_id text NOT NULL,
    leg_no integer NOT NULL CHECK (leg_no > 0),
    asset text NOT NULL CHECK (length(asset) > 0),
    delta numeric NOT NULL CHECK (delta <> 0 AND delta::text NOT IN ('NaN','Infinity','-Infinity')),
    purpose text NOT NULL CHECK (length(purpose) > 0),
    PRIMARY KEY (run_id, category, source_id, leg_no),
    FOREIGN KEY (run_id, category, source_id)
        REFERENCES cryptopilot_journal_review.events(run_id, category, source_id)
);

-- Evidence belongs to the whole verified API order. An archive row does not
-- have an API execution ID, so do not claim a one-to-one execution mapping.
CREATE TABLE cryptopilot_journal_review.order_evidence (
    run_id bigint NOT NULL REFERENCES cryptopilot_journal_review.runs(run_id),
    order_id text NOT NULL CHECK (length(order_id) > 0),
    match_kind text NOT NULL CHECK (match_kind IN ('exact','price_rounding_candidate')),
    api_fill_count integer NOT NULL CHECK (api_fill_count > 0),
    observed_at timestamptz NOT NULL,
    PRIMARY KEY (run_id, order_id)
);

CREATE TABLE cryptopilot_journal_review.order_links (
    run_id bigint NOT NULL,
    category text NOT NULL DEFAULT 'exchange' CHECK (category = 'exchange'),
    source_id text NOT NULL,
    order_id text NOT NULL,
    PRIMARY KEY (run_id, category, source_id),
    FOREIGN KEY (run_id, category, source_id)
        REFERENCES cryptopilot_journal_review.events(run_id, category, source_id),
    FOREIGN KEY (run_id, order_id)
        REFERENCES cryptopilot_journal_review.order_evidence(run_id, order_id)
);

-- Unresolved rows remain visible; an omitted leg is not a resolved issue.
CREATE TABLE cryptopilot_journal_review.review_items (
    run_id bigint NOT NULL,
    category text NOT NULL,
    source_id text NOT NULL,
    reason text NOT NULL CHECK (length(reason) > 0),
    detail jsonb NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(detail) = 'object'),
    PRIMARY KEY (run_id, category, source_id, reason),
    FOREIGN KEY (run_id, category, source_id)
        REFERENCES cryptopilot_journal_review.events(run_id, category, source_id)
);

-- Separate valuation candidates; NULL means unknown, not zero.
CREATE TABLE cryptopilot_journal_review.position_basis (
    run_id bigint NOT NULL REFERENCES cryptopilot_journal_review.runs(run_id),
    asset text NOT NULL CHECK (length(asset) > 0),
    cost_usdt numeric CHECK (cost_usdt >= 0 AND cost_usdt::text NOT IN ('NaN','Infinity','-Infinity')),
    cost_rub numeric CHECK (cost_rub >= 0 AND cost_rub::text NOT IN ('NaN','Infinity','-Infinity')),
    method text NOT NULL CHECK (length(method) > 0),
    PRIMARY KEY (run_id, asset)
);

REVOKE ALL ON ALL TABLES IN SCHEMA cryptopilot_journal_review FROM PUBLIC, cryptopilot;
REVOKE ALL ON ALL SEQUENCES IN SCHEMA cryptopilot_journal_review FROM PUBLIC, cryptopilot;
