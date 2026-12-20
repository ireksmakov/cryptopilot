#!/usr/bin/env bash
# Backup and release/restore rehearsal ONLY. Never installs into production.
set -Eeuo pipefail
umask 077
export PATH=/usr/sbin:/usr/bin:/sbin:/bin
export LC_ALL=C
unset PGHOST PGPORT PGDATABASE PGUSER PGPASSWORD PGSERVICE PGOPTIONS PGHOSTADDR PGSSLMODE PGPASSFILE PGCLUSTER
cd /tmp

WORK=/root/cryptopilot-stage-67.4
PROD=/opt/cryptopilot/source/backend
PROD_DB=cryptopilot_db
CLONE=cryptopilot_release_rehearsal_674
RELEASE=66b7e6a8417f31c7a1ca9c0e1f52bc9712f8615e
BASELINE="$WORK/github-backend-resolved-QZQp3q/production-before.sha256"
REPO="$(realpath -- "$1")"
test "$(id -u)" = 0
test -d "$WORK"
test "$CLONE" != "$PROD_DB"
exec 9>"$WORK/release-rehearsal.lock"
flock -n 9

OUT="$(mktemp -d "$WORK/release-rehearsal-XXXXXX")"
echo "PRIVATE REPORT: $OUT"
mkdir "$OUT/old-backend" "$OUT/new-backend" "$OUT/simulated-backend" "$OUT/migrations"
created=0
cleanup() {
    local rc=$?
    trap - EXIT
    if test "$created" = 1; then
        if ! pg -d postgres -c "DROP DATABASE $CLONE" >"$OUT/cleanup.log" 2>&1; then
            echo "STOP: isolated rehearsal database cleanup failed; inspect privately"
            rc=1
        fi
    fi
    if test "$rc" != 0; then
        echo "STOP: rehearsal incomplete; private evidence: $OUT"
    fi
    exit "$rc"
}
trap cleanup EXIT

pg() {
    sudo -u postgres env -i PATH=/usr/bin:/bin \
        PGOPTIONS="-c timezone=UTC -c lock_timeout=5000 -c statement_timeout=60000" \
        psql -X -h /var/run/postgresql -v ON_ERROR_STOP=1 -P pager=off "$@"
}
readpg() {
    sudo -u postgres env -i PATH=/usr/bin:/bin \
        PGOPTIONS="-c timezone=UTC -c default_transaction_read_only=on -c statement_timeout=60000" \
        psql -X -h /var/run/postgresql -v ON_ERROR_STOP=1 -At -P pager=off "$@"
}
production_guard() {
    test "$(readpg -d "$PROD_DB" -c "
      SELECT current_database()='cryptopilot_db'
        AND current_user='postgres'
        AND to_regclass('cryptopilot_execution.plan_status_events') IS NULL
        AND to_regprocedure('cryptopilot_planning.plan_history(uuid,integer,bigint)') IS NULL
    ")" = t
    sha256sum -c "$BASELINE"
}
clone_guard() {
    test "$(readpg -d "$CLONE" -c "
      SELECT current_database()='cryptopilot_release_rehearsal_674'
        AND current_user='postgres'
        AND (SELECT datconnlimit=0 AND datdba='postgres'::regrole
             FROM pg_database WHERE datname=current_database())
    ")" = t
}
no_clone() {
    test "$(readpg -d postgres -c "SELECT count(*) FROM pg_database WHERE datname='$CLONE'")" = 0
}
create_restore() {
    no_clone
    pg -d postgres -c "CREATE DATABASE $CLONE WITH TEMPLATE template0 CONNECTION LIMIT 0"
    created=1
    clone_guard
    # The archive is opened by the root shell, not made accessible to other users.
    timeout 300 sudo -u postgres env -i PATH=/usr/bin:/bin \
        PGOPTIONS="-c timezone=UTC -c lock_timeout=5000" \
        pg_restore -h /var/run/postgresql -d "$CLONE" \
        --exit-on-error --single-transaction \
        <"$OUT/database.dump" >"$OUT/restore-$1.log" 2>&1
    clone_guard
}
drop_clone() {
    clone_guard
    pg -d postgres -c "DROP DATABASE $CLONE"
    created=0
    no_clone
}
fingerprint() {
    clone_guard
    local table
    for table in cryptopilot_planning.topup_plans \
        cryptopilot_execution.fills \
        cryptopilot_execution.plan_fill_links \
        cryptopilot_execution.plan_cancellations \
        cryptopilot_execution.plan_completions \
        cryptopilot_execution.plan_archives \
        public.owner_state; do
        printf '%s ' "$table"
        readpg -d "$CLONE" -c "SELECT to_jsonb(t)::text FROM $table t ORDER BY to_jsonb(t)::text COLLATE \"C\"" \
            | sha256sum | awk '{print $1}'
    done
}

echo "===== 01 VERIFY BASELINE AND GITHUB RELEASE ====="
production_guard
no_clone
git -C "$REPO" cat-file -e "$RELEASE^{commit}"
git -C "$REPO" merge-base --is-ancestor "$RELEASE" HEAD
for name in planning_api.py test_planning_api.py; do
    install -m 600 "$PROD/$name" "$OUT/old-backend/$name"
    git -C "$REPO" show "$RELEASE:backend/$name" >"$OUT/new-backend/$name"
    cmp "$PROD/$name" "$OUT/old-backend/$name"
done
for name in schema record triggers backfill read; do
    file="planning_history_$name.sql"
    git -C "$REPO" show "$RELEASE:backend/$file" >"$OUT/migrations/$file"
    test -s "$OUT/migrations/$file"
done
printf '%s\n' "$RELEASE" >"$OUT/RELEASE-COMMIT.txt"
echo "BASELINE AND RELEASE: OK"

echo "===== 02 PRIVATE DATABASE BACKUP ====="
# Fail closed on incompatible locale or insufficient ordinary filesystem space.
test "$(readpg -d postgres -c "
  SELECT (p.encoding,p.datcollate,p.datctype,
          coalesce(to_jsonb(p)->>'datlocprovider',''),
          coalesce(to_jsonb(p)->>'daticulocale',''),
          coalesce(to_jsonb(p)->>'datlocale',''))
       = (t.encoding,t.datcollate,t.datctype,
          coalesce(to_jsonb(t)->>'datlocprovider',''),
          coalesce(to_jsonb(t)->>'daticulocale',''),
          coalesce(to_jsonb(t)->>'datlocale',''))
  FROM pg_database p CROSS JOIN pg_database t
  WHERE p.datname='cryptopilot_db' AND t.datname='template0'
")" = t
# Do not replay foreign/custom extension or subscription infrastructure.
test "$(readpg -d "$PROD_DB" -c "
  SELECT NOT EXISTS (SELECT 1 FROM pg_extension
    WHERE extname NOT IN ('plpgsql','pgcrypto','uuid-ossp','btree_gin','btree_gist','citext'))
    AND NOT EXISTS (SELECT 1 FROM pg_foreign_table)
    AND NOT EXISTS (SELECT 1 FROM pg_subscription WHERE subdbid=(SELECT oid FROM pg_database WHERE datname=current_database()))
")" = t
bytes="$(readpg -d "$PROD_DB" -c 'SELECT pg_database_size(current_database())')"
data_dir="$(readpg -d "$PROD_DB" -c 'SHOW data_directory')"
need=$((bytes / 1024 * 4 + 262144))
for dir in "$OUT" "$data_dir"; do
    free="$(df -Pk "$dir" | awk 'END {print $4}')"
    test "$free" -ge "$need"
done
timeout 300 sudo -u postgres env -i PATH=/usr/bin:/bin \
    PGOPTIONS="-c default_transaction_read_only=on -c lock_timeout=5000" \
    pg_dump -h /var/run/postgresql -d "$PROD_DB" \
    --format=custom --lock-wait-timeout=5s \
    >"$OUT/database.dump" 2>"$OUT/backup.log"
test -s "$OUT/database.dump"
pg_restore --list "$OUT/database.dump" >"$OUT/archive-catalog.txt"
(
    cd "$OUT"
    sha256sum database.dump old-backend/*.py new-backend/*.py migrations/*.sql RELEASE-COMMIT.txt > SHA256SUMS
    sha256sum -c SHA256SUMS
)
echo "PRIVATE DATABASE AND CHANGED BACKEND FILE BACKUPS: OK"

echo "===== 03 RESTORE BACKUP TO ISOLATED DATABASE ====="
create_restore initial
test "$(readpg -d "$CLONE" -c "SELECT to_regclass('cryptopilot_execution.plan_status_events') IS NULL")" = t
fingerprint >"$OUT/source-before.sha256"
echo "ISOLATED BACKUP RESTORE: OK"

echo "===== 04 APPLY ALL FIVE MIGRATIONS IN ONE TRANSACTION ====="
{
    for name in schema record triggers backfill read; do
        cat "$OUT/migrations/planning_history_$name.sql"
        printf '\n'
    done
    cat <<'SQL'
DO $verify$
DECLARE
    p record;
    n bigint;
BEGIN
    IF current_database() <> 'cryptopilot_release_rehearsal_674' THEN
        RAISE EXCEPTION 'Wrong rehearsal database';
    END IF;
    FOR p IN SELECT plan_id FROM cryptopilot_planning.topup_plans ORDER BY plan_id LOOP
        IF cryptopilot_execution.backfill_plan_history(p.plan_id) IS DISTINCT FROM 'BACKFILLED' THEN
            RAISE EXCEPTION 'Unexpected backfill result';
        END IF;
        IF cryptopilot_execution.backfill_plan_history(p.plan_id) IS DISTINCT FROM 'ALREADY_PRESENT' THEN
            RAISE EXCEPTION 'Backfill retry failed';
        END IF;
    END LOOP;
    SELECT count(*) INTO n FROM cryptopilot_planning.topup_plans;
    IF n <> (SELECT count(*) FROM cryptopilot_execution.plan_status_events)
       OR EXISTS (
           SELECT 1 FROM cryptopilot_planning.topup_plans tp
           LEFT JOIN cryptopilot_execution.plan_status_events h ON h.plan_id=tp.plan_id
           WHERE h.event_type IS DISTINCT FROM 'PLAN_CREATED'
              OR h.source IS DISTINCT FROM 'RECONSTRUCTED'
              OR h.occurred_at IS DISTINCT FROM tp.created_at
              OR h.new_status IS DISTINCT FROM 'AWAITING_CONFIRMATION'
       ) THEN
        RAISE EXCEPTION 'History baseline mismatch';
    END IF;
    IF has_table_privilege('cryptopilot','cryptopilot_execution.plan_status_events','SELECT')
       OR has_table_privilege('cryptopilot','cryptopilot_execution.plan_status_events','INSERT')
       OR has_function_privilege('cryptopilot','cryptopilot_execution.backfill_plan_history(uuid)','EXECUTE') THEN
        RAISE EXCEPTION 'Unexpected private history access';
    END IF;
    RAISE NOTICE 'Reconstructed plan count: %', n;
END
$verify$;
SET LOCAL ROLE cryptopilot;
DO $reader$
DECLARE
    p record;
    page jsonb;
BEGIN
    FOR p IN SELECT plan_id FROM cryptopilot_planning.topup_plans LOOP
        page := cryptopilot_planning.plan_history(p.plan_id,50,0);
        IF page->>'scope' IS DISTINCT FROM 'stored_plan_status_events_only'
           OR jsonb_array_length(page->'events') IS DISTINCT FROM 1
           OR page->'events'->0->>'source' IS DISTINCT FROM 'RECONSTRUCTED'
           OR (page->'events'->0) ? 'metadata' THEN
            RAISE EXCEPTION 'Application reader contract mismatch';
        END IF;
    END LOOP;
END
$reader$;
RESET ROLE;
SQL
} | pg -d "$CLONE" -1 -f - >"$OUT/migration.log" 2>&1
test "$(readpg -d "$CLONE" -c "
 SELECT to_regclass('cryptopilot_execution.plan_status_events') IS NOT NULL
 AND to_regprocedure('cryptopilot_planning.plan_history(uuid,integer,bigint)') IS NOT NULL
")" = t
fingerprint >"$OUT/source-after-install.sha256"
cmp "$OUT/source-before.sha256" "$OUT/source-after-install.sha256"
echo "COMMITTED MIGRATIONS, BACKFILL, APPLICATION READER AND SOURCE DATA: OK"

echo "===== 05 BACKEND FILE SWITCH AND ROLLBACK SIMULATION ====="
cp "$OUT/old-backend/"*.py "$OUT/simulated-backend/"
cp "$OUT/new-backend/"*.py "$OUT/simulated-backend/"
python3 - "$OUT/simulated-backend" <<'PY'
import ast
import sys
from pathlib import Path
for f in Path(sys.argv[1]).glob("*.py"):
    ast.parse(f.read_bytes())
PY
for f in planning_api.py test_planning_api.py; do
    cmp "$OUT/new-backend/$f" "$OUT/simulated-backend/$f"
    cp "$OUT/old-backend/$f" "$OUT/simulated-backend/$f"
    cmp "$OUT/old-backend/$f" "$OUT/simulated-backend/$f"
done
echo "BACKEND FILE SWITCH AND RESTORE: OK"

echo "===== 06 DATABASE RECOVERY REHEARSAL ====="
drop_clone
(
    cd "$OUT"
    sha256sum -c SHA256SUMS >/dev/null
)
create_restore rollback
test "$(readpg -d "$CLONE" -c "
 SELECT to_regclass('cryptopilot_execution.plan_status_events') IS NULL
 AND to_regprocedure('cryptopilot_planning.plan_history(uuid,integer,bigint)') IS NULL
")" = t
fingerprint >"$OUT/source-after-restore.sha256"
cmp "$OUT/source-before.sha256" "$OUT/source-after-restore.sha256"
drop_clone
echo "DATABASE BACKUP RECOVERY AND SOURCE FINGERPRINT: OK"

echo "===== 07 FINAL PRODUCTION GUARDS ====="
production_guard
systemctl is-active nginx cryptopilot-api.service cryptopilot-market.service postgresql
(
    cd "$OUT"
    sha256sum -c SHA256SUMS >/dev/null
    sha256sum source-*.sha256 migration.log restore-initial.log restore-rollback.log > EVIDENCE-SHA256SUMS
    sha256sum -c EVIDENCE-SHA256SUMS
)
echo "PRIVATE BACKUP RETAINED ON VPS: $OUT"
echo "NO PRODUCTION DATABASE WRITES OR BACKEND REPLACEMENTS"
echo "NO SERVICE RESTARTS OR EXCHANGE CALLS"
echo "NOT AUTHORIZATION TO DEPLOY; EXTERNAL NETWORK AUDIT UNRESOLVED"
echo "===== 67.4.7.6 RELEASE REHEARSAL COMPLETED ====="
