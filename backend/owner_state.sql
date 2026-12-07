BEGIN;
CREATE TABLE IF NOT EXISTS owner_state (
    id smallint PRIMARY KEY CHECK (id = 1),
    revision bigint NOT NULL DEFAULT 0 CHECK (revision >= 0),
    payload jsonb CHECK (payload IS NULL OR jsonb_typeof(payload) = 'object'),
    updated_at timestamptz NOT NULL DEFAULT now()
);
INSERT INTO owner_state(id) VALUES (1) ON CONFLICT (id) DO NOTHING;
REVOKE ALL ON owner_state FROM PUBLIC;
COMMIT;
