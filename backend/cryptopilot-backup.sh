#!/bin/bash
# Root-only local PostgreSQL backup; no exchange or application writes.
set -euo pipefail
umask 077
export PATH=/usr/sbin:/usr/bin:/sbin:/bin
DIR=/var/backups/cryptopilot
DB=cryptopilot_db
cd /
test "$(id -u)" = 0
test ! -L "$DIR"
install -d -o root -g root -m 0700 "$DIR"
exec 9>"$DIR/.backup.lock"
flock -n 9
db_bytes=$(runuser -u postgres -- psql -X -w -At -v ON_ERROR_STOP=1 -d "$DB" -c 'SELECT pg_database_size(current_database());')
free_bytes=$(df -PB1 "$DIR" | awk 'NR==2 {print $4}')
[[ "$db_bytes" =~ ^[0-9]+$ && "$free_bytes" =~ ^[0-9]+$ ]]
if (( free_bytes < db_bytes + 1073741824 )); then
    echo "STOP: insufficient free space for backup plus 1 GiB reserve" >&2
    exit 1
fi
stamp=$(date -u +%Y%m%dT%H%M%SZ)
final="$DIR/cryptopilot_db-$stamp.dump"
test ! -e "$final"
tmp=$(mktemp "$DIR/.cryptopilot-db.XXXXXXXX")
trap 'rm -f -- "$tmp"' EXIT
runuser -u postgres -- pg_dump -w -Fc -d "$DB" > "$tmp"
test -s "$tmp"
pg_restore --list "$tmp" > /dev/null
# Read and decompress archive data without connecting to any database.
pg_restore --file=/dev/null "$tmp"
mv -T -- "$tmp" "$final"
trap - EXIT
echo "Archive read check: OK"
echo "Backup: $final"
stat -c 'Archive size: %s bytes; permissions: %a' "$final"
# Only our own completed archives in this dedicated directory.
# Retain approximately 14 days; never prune if creation/check failed.
find "$DIR" -maxdepth 1 -type f -name 'cryptopilot_db-????????T??????Z.dump' -mmin +20160 -print -delete
echo "CRYPTOPILOT BACKUP: OK"
