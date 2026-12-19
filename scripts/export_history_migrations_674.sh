#!/usr/bin/env bash
# Export only reviewed migration source files for manual synchronization.
# No database connection, credentials, uploads, deployments or service changes.
set -Eeuo pipefail
umask 077
if [[ $# != 1 || ! -d "$1" ]]; then
    echo "Usage: bash export_history_migrations_674.sh STAGE_WORKSPACE" >&2
    exit 2
fi
work="$(cd -- "$1" && pwd -P)"
files=(
    planning_history_schema.sql
    planning_history_record.sql
    planning_history_triggers.sql
    planning_history_backfill.sql
)
checks=(
    HISTORY-SCHEMA-SHA256
    HISTORY-RECORD-SHA256
    HISTORY-TRIGGERS-SHA256
    HISTORY-BACKFILL-SHA256
)
out="$(mktemp -d "$work/history-source-export-XXXXXX")"
mkdir -m 700 "$out/migrations"
for i in "${!files[@]}"; do
    f="${files[i]}"
    manifest="${checks[i]}"
    [[ -f "$work/$f" && ! -L "$work/$f" && -s "$work/$f" ]]
    [[ -f "$work/$manifest" && ! -L "$work/$manifest" ]]
    # Match the verified migration's own hash, without following arbitrary paths
    # that might be present in a checksum manifest.
    expected="$(awk -v name="$f" 'NF==2 && ($2==name || $2=="*"name) {print $1}' "$work/$manifest")"
    [[ "$expected" =~ ^[0-9a-f]{64}$ ]]
    actual="$(sha256sum "$work/$f" | awk '{print $1}')"
    [[ "$actual" == "$expected" ]]
    install -m 600 -- "$work/$f" "$out/migrations/$f"
    printf '%s  migrations/%s\n' "$expected" "$f" >> "$out/SHA256SUMS"
    printf 'VERIFIED: %s\n' "$f"
done
(
    cd -- "$out"
    sha256sum -c SHA256SUMS
    tar -czf history-migrations-674.tar.gz SHA256SUMS migrations
    sha256sum history-migrations-674.tar.gz > ARCHIVE-SHA256
    sha256sum -c ARCHIVE-SHA256
    tar -tzf history-migrations-674.tar.gz
)
echo "SOURCE BUNDLE: $out/history-migrations-674.tar.gz"
echo "REVIEW SOURCE BEFORE PUBLICATION"
echo "NO DATABASE OR SERVICE CHANGES"
echo "NO AUTOMATIC UPLOAD"
echo "===== 67.4 MIGRATION SOURCE EXPORT COMPLETED ====="
