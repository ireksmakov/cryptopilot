#!/usr/bin/env bash
# Read-only final readiness check. Never deploys, restarts or changes firewall/DB.
# A completed check is NOT release authorization while external audit is unresolved.
set -Eeuo pipefail
umask 077
export PATH=/usr/sbin:/usr/bin:/sbin:/bin LC_ALL=C
cd /tmp
WORK=/root/cryptopilot-stage-67.4
PROD=/opt/cryptopilot/source/backend
RELEASE=66b7e6a8417f31c7a1ca9c0e1f52bc9712f8615e
REPO="$(realpath -- "$1")"
test "$(id -u)" = 0
test -d "$WORK"
OUT="$(mktemp -d "$WORK/release-readiness-XXXXXX")"
echo "PRIVATE REPORT: $OUT"
trap 'echo "STOP: readiness check incomplete; review private report: $OUT" >&2' ERR

readpg() {
    sudo -u postgres env -i PATH=/usr/bin:/bin \
        PGOPTIONS="-c timezone=UTC -c default_transaction_read_only=on -c statement_timeout=15000 -c lock_timeout=5000" \
        psql -X -h /var/run/postgresql -v ON_ERROR_STOP=1 -At -P pager=off "$@"
}
guard() {
    test "$(readpg -d cryptopilot_db -c "
      SELECT current_database()='cryptopilot_db'
        AND current_setting('transaction_read_only')='on'
        AND to_regclass('cryptopilot_execution.plan_status_events') IS NULL
        AND to_regprocedure('cryptopilot_planning.plan_history(uuid,integer,bigint)') IS NULL
    ")" = t
    sha256sum -c "$WORK/github-backend-resolved-QZQp3q/production-before.sha256"
}
manifest() {
    (cd "$1"; sha256sum -c "$2" > /dev/null)
}
same_git() {
    git -C "$REPO" show "$1:$2" | cmp -s - "$3"
}
evidence() {
    local prefix="$1" commit="$2" log="$3" marker="$4" d
    for d in "$WORK"/"$prefix"-*; do
        test -f "$d/GITHUB-COMMIT.txt" && test -f "$d/SHA256SUMS" && test -f "$d/$log" || continue
        test "$(cat "$d/GITHUB-COMMIT.txt")" = "$commit" || continue
        manifest "$d" SHA256SUMS || continue
        grep -Fq "$marker" "$d/$log" || continue
        git -C "$REPO" merge-base --is-ancestor "$commit" "$RELEASE" || continue
        printf '%s\n' "$d"
        return 0
    done
    echo "Missing verified evidence: $prefix" >&2
    return 1
}

echo "===== 01 PRODUCTION GUARDS AND PINNED RELEASE ====="
guard
git -C "$REPO" cat-file -e "$RELEASE^{commit}"
git -C "$REPO" merge-base --is-ancestor "$RELEASE" HEAD
printf '%s\n' "$RELEASE" > "$OUT/RELEASE-COMMIT.txt"
echo "PRODUCTION BASELINE AND GITHUB RELEASE: OK"

echo "===== 02 VERIFIED BACKEND AND INTEGRATION EVIDENCE ====="
REG="$(evidence github-full-regression 43305fc2fe50071f4e048962536f795ba050af90 full-regression.log 'ALL 28 BACKEND TESTS PASSED')"
for name in planning_api.py test_planning_api.py test_planning_history_api.py test_planning_terminal_reconciled.py; do
    same_git "$RELEASE" "backend/$name" "$REG/checkout/backend/$name"
done
HIST="$(evidence github-http-integration ce9a3b4f16a2d798844a8f327f96b6051236009a http-integration.log '67.4.6.6.8 REAL HTTP POSTGRESQL INTEGRATION PASSED')"
COMP="$(evidence github-completion-http f2ba44132df4643681c79be7f29f061505ac803b completion-http.log '67.4.6.6.9 COMPLETION HTTP INTEGRATION PASSED')"
cmp "$HIST/state-before.sha256" "$HIST/state-after.sha256"
cmp "$COMP/state-before.sha256" "$COMP/state-after.sha256"
same_git "$RELEASE" backend/tests/integration/history_http_674.py "$HIST/checkout/backend/tests/integration/history_http_674.py"
same_git "$RELEASE" backend/tests/integration/history_completion_http_674.py "$COMP/checkout/backend/tests/integration/history_completion_http_674.py"
for d in "$HIST" "$COMP"; do
    same_git "$RELEASE" backend/planning_api.py "$d/checkout/backend/planning_api.py"
    same_git "$RELEASE" backend/state_api.py "$d/checkout/backend/state_api.py"
    same_git "$RELEASE" backend/planning_history_read.sql "$d/checkout/backend/planning_history_read.sql"
done
echo "28 REGRESSION AND 12 INTEGRATION CHECKS: VERIFIED EVIDENCE"

echo "===== 03 VERIFIED LOCAL SECURITY EVIDENCE ====="
NG="$(evidence github-nginx-audit d3bf95334cbc6963be8002bbc79ab42a93e1add9 nginx-audit.log '67.4.6.7.1 NGINX READ-ONLY PREFLIGHT PASSED')"
AU="$(evidence github-nginx-auth bafe89f01a3fddc0c4fb94f581141726eb146570 nginx-auth-audit.log '67.4.6.7.2 AUTHENTICATED NGINX PREFLIGHT PASSED')"
NET="$(evidence github-network-fixed bc382aebf8c4029dafd35f9e0296baef3d5d7c3f network-audit.log '67.4.6.7.3 LOCAL NETWORK AUDIT COMPLETED')"
FW="$(evidence github-firewall-audit aecacc534c8c9eebf0d0823fa1ce998b07c54c50 firewall-audit.log '67.4.6.7.4 FIREWALL RULE REVIEW COMPLETED')"
DIAG="$(evidence github-external-diagnostic 5226a184e7271deb7a4bd036ea81558e02b9e142 diagnostic.log '67.4.6.7.5.1 EXTERNAL CONNECTION DIAGNOSTICS COLLECTED')"
echo "LOCAL NGINX, AUTHORIZATION, NETWORK AND FIREWALL EVIDENCE: VERIFIED"
echo "EXTERNAL TCP REACHABILITY: UNRESOLVED (BLOCKING)"

echo "===== 04 VERIFY BACKUP AND RESTORE REHEARSAL ====="
BACKUP=""
for d in "$WORK"/release-rehearsal-*; do
    test -f "$d/RELEASE-COMMIT.txt" && test -f "$d/SHA256SUMS" && test -f "$d/EVIDENCE-SHA256SUMS" || continue
    test "$(cat "$d/RELEASE-COMMIT.txt")" = "$RELEASE" || continue
    manifest "$d" SHA256SUMS && manifest "$d" EVIDENCE-SHA256SUMS || continue
    cmp -s "$d/source-before.sha256" "$d/source-after-install.sha256" || continue
    cmp -s "$d/source-before.sha256" "$d/source-after-restore.sha256" || continue
    BACKUP="$d"
    break
done
test -n "$BACKUP"
test -s "$BACKUP/database.dump"
pg_restore --list "$BACKUP/database.dump" > "$OUT/archive-catalog.txt"
for f in planning_api.py test_planning_api.py; do
    cmp "$PROD/$f" "$BACKUP/old-backend/$f"
    same_git "$RELEASE" "backend/$f" "$BACKUP/new-backend/$f"
done
for n in schema record triggers backfill read; do
    f="planning_history_$n.sql"
    same_git "$RELEASE" "backend/$f" "$BACKUP/migrations/$f"
done
echo "BACKUP, FIVE MIGRATIONS AND RESTORE FINGERPRINTS: VERIFIED"
echo "FRESH BACKUP STILL REQUIRED AT ACTUAL RELEASE"

echo "===== 05 CURRENT PRODUCTION COMPATIBILITY (READ ONLY) ====="
readpg -d cryptopilot_db <<'SQL' | tee "$OUT/production-compatibility.txt"
BEGIN READ ONLY;
DO $check$
DECLARE
    total bigint;
    unsupported bigint;
BEGIN
    SELECT count(*), count(*) FILTER (WHERE
        p.created_at IS NULL OR NOT isfinite(p.created_at)
        OR p.created_at>clock_timestamp()
        OR (cryptopilot_planning.lifecycle_status(p.plan_id)->>'status')
              IS DISTINCT FROM 'AWAITING_CONFIRMATION'
        OR EXISTS (SELECT 1 FROM cryptopilot_execution.plan_fill_links l WHERE l.plan_id=p.plan_id)
        OR EXISTS (SELECT 1 FROM cryptopilot_execution.plan_cancellations l WHERE l.plan_id=p.plan_id)
        OR EXISTS (SELECT 1 FROM cryptopilot_execution.plan_completions l WHERE l.plan_id=p.plan_id)
        OR EXISTS (SELECT 1 FROM cryptopilot_execution.plan_archives l WHERE l.plan_id=p.plan_id)
    ) INTO total, unsupported
    FROM cryptopilot_planning.topup_plans p;
    IF unsupported<>0 THEN
        RAISE EXCEPTION 'Complex historical plans require a separate migration; count=%', unsupported;
    END IF;
    RAISE NOTICE 'Current legacy plans supported by creation-only reconstruction: %', total;
END
$check$;
ROLLBACK;
SQL
test "$(readpg -d postgres -c "
 SELECT count(*) FROM pg_database
 WHERE datname IN ('cryptopilot_release_rehearsal_674','cryptopilot_httpcheck_674')
")" = 0
echo "CURRENT LEGACY PLAN CONTRACT AND DISPOSABLE DATABASE CLEANUP: OK"

echo "===== 06 CURRENT SERVICE AND BACKEND DEPENDENCY CHECK ====="
guard
nginx -t -q
systemctl is-active nginx cryptopilot-api.service cryptopilot-market.service postgresql
dependency_drift=0
for name in main.py state_api.py; do
    if same_git "$RELEASE" "backend/$name" "$PROD/$name"; then
        echo "UNCHANGED RELEASE DEPENDENCY MATCH: $name"
    else
        echo "REVIEW REQUIRED: $name differs from pinned release"
        dependency_drift=1
    fi
done

echo "===== 07 RELEASE DECISION ====="
printf '%s\n' "$REG" "$HIST" "$COMP" "$NG" "$AU" "$NET" "$FW" "$DIAG" "$BACKUP" > "$OUT/evidence-paths.txt"
{
    echo "TECHNICAL EVIDENCE CHECK: COMPLETED"
    echo "DEPENDENCY DRIFT FLAG: $dependency_drift"
    echo "EXTERNAL NETWORK AUDIT: OPEN"
    echo "PRODUCTION DEPLOYMENT: NO-GO"
    echo "Fresh backup, current compatibility checks and explicit deployment approval required."
} | tee "$OUT/decision.txt"
(
    cd "$OUT"
    sha256sum RELEASE-COMMIT.txt evidence-paths.txt production-compatibility.txt archive-catalog.txt decision.txt > SHA256SUMS
    sha256sum -c SHA256SUMS
)
echo "NO PRODUCTION DATABASE WRITES; NO BACKEND REPLACEMENTS; NO SERVICE RESTARTS"
echo "===== 67.4.7.7 RELEASE READINESS REVIEW COMPLETED (NO-GO) ====="
