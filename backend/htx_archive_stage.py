"""Store one verified archive in an isolated, postgres-only review schema.

Does not post trades, alter owner_state, infer cost basis or call an exchange.
Run as root on VPS. Requires explicit --apply.
"""
import argparse
import hashlib
import os
import re
import subprocess
from pathlib import Path
from htx_archive_preview import load_archive, require

def build_sql(raw, digest, count):
    require(re.fullmatch(r"[0-9a-f]{64}", digest) is not None, "Invalid SHA256")
    require(hashlib.sha256(raw).hexdigest() == digest, "Raw SHA256 mismatch")
    require(type(count) is int and count > 0, "Invalid record count")
    hx = raw.hex()
    return f"""
BEGIN;
SET LOCAL lock_timeout = '10s';
SET LOCAL statement_timeout = '60s';
SELECT pg_advisory_xact_lock(47694801);
CREATE SCHEMA IF NOT EXISTS cryptopilot_archive AUTHORIZATION postgres;
REVOKE ALL ON SCHEMA cryptopilot_archive FROM PUBLIC, cryptopilot;
CREATE TABLE IF NOT EXISTS cryptopilot_archive.htx_batches (
    sha256 text PRIMARY KEY CHECK (sha256 ~ '^[0-9a-f]{{64}}$'),
    raw_bytes bytea NOT NULL,
    payload jsonb NOT NULL,
    record_count integer NOT NULL CHECK (record_count > 0),
    staged_at timestamptz NOT NULL DEFAULT now(),
    status text NOT NULL DEFAULT 'review_required'
      CHECK (status = 'review_required')
);
REVOKE ALL ON TABLE cryptopilot_archive.htx_batches FROM PUBLIC, cryptopilot;
DO $guard$
BEGIN
    IF EXISTS (SELECT 1 FROM cryptopilot_archive.htx_batches
               WHERE sha256 <> '{digest}') THEN
        RAISE EXCEPTION 'Different archive already staged; cross-batch deduplication required';
    END IF;
END
$guard$;
INSERT INTO cryptopilot_archive.htx_batches
    (sha256, raw_bytes, payload, record_count)
VALUES ('{digest}', decode('{hx}', 'hex'),
        convert_from(decode('{hx}', 'hex'), 'UTF8')::jsonb, {count})
ON CONFLICT (sha256) DO NOTHING;
CREATE OR REPLACE VIEW cryptopilot_archive.htx_records AS
    SELECT b.sha256, e.key AS category,
           r.value->>'source_record_id' AS source_id,
           r.value AS record, b.status
    FROM cryptopilot_archive.htx_batches AS b
    CROSS JOIN LATERAL jsonb_each(b.payload->'records') AS e
    CROSS JOIN LATERAL jsonb_array_elements(e.value) AS r
    UNION ALL
    SELECT b.sha256, 'completed_p2p',
           r.value->>'order_id', r.value, b.status
    FROM cryptopilot_archive.htx_batches AS b
    CROSS JOIN LATERAL jsonb_array_elements(b.payload->'p2p') AS r;
REVOKE ALL ON TABLE cryptopilot_archive.htx_records FROM PUBLIC, cryptopilot;
DO $verify$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM cryptopilot_archive.htx_batches
        WHERE sha256 = '{digest}' AND raw_bytes = decode('{hx}', 'hex')
        AND payload = convert_from(raw_bytes, 'UTF8')::jsonb
        AND record_count = {count} AND status = 'review_required'
    ) THEN
        RAISE EXCEPTION 'Stored archive does not match verified bytes';
    END IF;
    IF (SELECT count(*) FROM cryptopilot_archive.htx_records
        WHERE sha256 = '{digest}') <> {count}
       OR (SELECT count(DISTINCT (category, source_id))
           FROM cryptopilot_archive.htx_records WHERE sha256 = '{digest}') <> {count}
       OR EXISTS (SELECT 1 FROM cryptopilot_archive.htx_records
                  WHERE sha256 = '{digest}' AND (source_id IS NULL OR source_id = ''))
    THEN
        RAISE EXCEPTION 'Staged record identity/count verification failed';
    END IF;
    IF has_schema_privilege('cryptopilot', 'cryptopilot_archive', 'USAGE')
       OR has_table_privilege('cryptopilot', 'cryptopilot_archive.htx_batches', 'SELECT')
       OR has_table_privilege('cryptopilot', 'cryptopilot_archive.htx_records', 'SELECT')
    THEN
        RAISE EXCEPTION 'Application role has archive access';
    END IF;
END
$verify$;
SELECT sha256, record_count, status, staged_at
FROM cryptopilot_archive.htx_batches;
SELECT category, count(*) AS records
FROM cryptopilot_archive.htx_records GROUP BY category ORDER BY category;
COMMIT;
"""

def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive")
    parser.add_argument("--sha256", required=True)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    require(os.geteuid() == 0, "Run as root")
    data, digest = load_archive(args.archive, args.sha256)
    raw = Path(args.archive).read_bytes()
    count = sum(len(v) for v in data["records"].values()) + len(data["p2p"])
    sql = build_sql(raw, digest, count)
    print("Verified archive:", digest, flush=True)
    print("Review records:", count, flush=True)
    if not args.apply:
        print("PREVIEW ONLY: no database writes")
        return
    subprocess.run(["runuser", "-u", "postgres", "--", "psql",
                    "-X", "-w", "-v", "ON_ERROR_STOP=1",
                    "-d", "cryptopilot_db"],
                   input=sql, text=True, check=True)
    print("ARCHIVE STAGED: review_required; no portfolio postings")
    print("No exchange requests. No changes to owner_state.")

if __name__ == "__main__":
    main()
