#!/usr/bin/env bash
# Stage 67.4.6.6: compare the deployed baseline, main and the history branch.
# Only writes to a private report directory. Never deploys, pushes or runs SQL.
set -Eeuo pipefail
umask 077
if [[ $# != 3 ]]; then
    echo "Usage: bash reconcile_backend_674.sh STAGE_WORKSPACE PRODUCTION_BACKEND GIT_CHECKOUT" >&2
    exit 2
fi
work="$(cd -- "$1" && pwd -P)"
prod="$(cd -- "$2" && pwd -P)"
repo="$(cd -- "$3" && pwd -P)"
base=63d2a2e074360037e8fde7409b3b3224dc1e8a82
head=aeead8082bdcbfac9cd1c9b5bbf4223df80f59a0
git -C "$repo" cat-file -e "$base^{commit}"
git -C "$repo" cat-file -e "$head^{commit}"
git -C "$repo" merge-base --is-ancestor "$base" "$head"
out="$(mktemp -d "$work/backend-reconcile-review-XXXXXX")"
mkdir -m 700 "$out"/{main,vps,feature,candidate}
: > "$out/vps-vs-main.patch"
: > "$out/candidate-vs-feature.patch"
patch_between() {
    local old="$1" new="$2" file="$3" rc=0
    diff -u --label "a/backend/$file" --label "b/backend/$file" "$old" "$new" || rc=$?
    [[ "$rc" -le 1 ]]
}
conflicts=0
for f in planning_api.py test_planning_api.py; do
    [[ -f "$prod/$f" && ! -L "$prod/$f" ]]
    [[ -f "$work/backend-test/$f" && ! -L "$work/backend-test/$f" ]]
    cmp "$prod/$f" "$work/backend-test/$f"
    install -m 600 -- "$prod/$f" "$out/vps/$f"
    cmp "$prod/$f" "$out/vps/$f"
    git -C "$repo" show "$base:backend/$f" > "$out/main/$f"
    git -C "$repo" show "$head:backend/$f" > "$out/feature/$f"
    patch_between "$out/main/$f" "$out/vps/$f" "$f" >> "$out/vps-vs-main.patch"
    rc=0
    git merge-file -p -L VPS -L MAIN -L HISTORY_FEATURE \
        "$out/vps/$f" "$out/main/$f" "$out/feature/$f" > "$out/candidate/$f" || rc=$?
    if [[ "$rc" -gt 127 ]]; then
        echo "STOP: merge-file failed for $f ($rc)" >&2
        exit 1
    elif [[ "$rc" -ne 0 ]]; then
        conflicts=$((conflicts + 1))
        echo "$f: MERGE CONFLICTS ($rc); MANUAL REVIEW REQUIRED"
    else
        echo "$f: AUTOMATIC MERGE CANDIDATE; SEMANTIC REVIEW REQUIRED"
    fi
    patch_between "$out/feature/$f" "$out/candidate/$f" "$f" >> "$out/candidate-vs-feature.patch"
    cmp "$prod/$f" "$out/vps/$f"
    printf 'VPS BLOB %s: ' "$f"
    git hash-object "$out/vps/$f"
done
printf '%s\n' "$base" > "$out/BASE-COMMIT.txt"
printf '%s\n' "$head" > "$out/FEATURE-COMMIT.txt"
(
    cd -- "$out"
    sha256sum main/*.py vps/*.py feature/*.py candidate/*.py \
        vps-vs-main.patch candidate-vs-feature.patch BASE-COMMIT.txt FEATURE-COMMIT.txt > SHA256SUMS
    sha256sum -c SHA256SUMS
)
echo "VPS DIFF LINES: $(wc -l < "$out/vps-vs-main.patch")"
echo "CANDIDATE DIFF LINES: $(wc -l < "$out/candidate-vs-feature.patch")"
echo "FILES WITH MERGE CONFLICTS: $conflicts"
echo "REPORT DIRECTORY: $out"
echo "REVIEW PATCH: $out/vps-vs-main.patch"
echo "CANDIDATE NOT APPROVED OR DEPLOYED"
echo "NO DATABASE OR SERVICE CHANGES"
echo "NO AUTOMATIC UPLOAD"
echo "===== 67.4.6.6 BACKEND RECONCILIATION REVIEW READY ====="
