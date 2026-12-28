# P2P storage rehearsal — draft, 2026-12-28

The live purchase API still reads the validated historical JSON archive. This branch does not switch the API or enable synchronization.

## Observed VPS tests
- Backup checksum verification and restore into a separate staging database succeeded.
- Schema expansion from 9 to 17 columns and rollback succeeded.
- Manual archive import, repeated import with zero new rows, exact aggregate reconciliation and rollback succeeded.
- The owner_state row remained present. The relational users and portfolios tables were empty before and after the rehearsal.

The new repository script is a reconstruction of the manual rehearsal, not yet tested on VPS. It accepts a locally supplied archive and SHA256; no private financial values, order IDs, credentials or backup files belong in Git.

## Run only on staging
From the repository root, run `python3 scripts/rehearse_p2p_storage.py /path/to/local/archive.json --sha256 <verified-local-sha256>` with the existing PostgreSQL administrative access. The script targets only cryptopilot_p2p_stage, validates the archive using the existing API validator, and rolls back. The SQL fragment is not a standalone production migration.

## Production blockers
- Establish real owner/portfolio mapping without inventing identities.
- Verify identity generation in the deployed schema and application permissions.
- Preserve original local timestamps; do not infer UTC. Confirm API timestamp semantics.
- Define reported fee versus verified net receipt and status acceptance; rehearsal leaves fee and status null.
- Verify API compatibility, durable import, backup freshness, conflict handling and recovery before switching the source.
- Do not enable the five-minute timer until the durable storage and read path are verified.
