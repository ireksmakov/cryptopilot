#!/usr/bin/env bash
# Retry stage 67.4.6.6 tests without altering any Python installation.
# Inputs are local, previously resolved source and a private report directory.
set -Eeuo pipefail
umask 077
if [[ $# != 2 ]]; then
    echo "Usage: bash retry_backend_history_tests_674.sh WORK RESOLUTION_REPORT" >&2
    exit 2
fi
work="$(cd -- "$1" && pwd -P)"
report="$(cd -- "$2" && pwd -P)"
backend="$report/checkout/backend"
prod=/opt/cryptopilot/source/backend
[[ "$report" == "$work"/github-backend-resolved-* ]]
[[ -d "$backend" && -d "$report/resolved" ]]
# The previous run stopped before saving the final manifest. Check its
# original production fingerprints and exact resolved/test source instead.
sha256sum -c "$report/production-before.sha256"
for f in planning_api.py test_planning_api.py; do
    cmp "$report/resolved/$f" "$backend/$f"
done
test "$(git hash-object "$backend/test_planning_history_api.py")" = 4160077e7ef7b3c5480e46f077583925cb10a801
grep -Fq '05 VPS REGRESSION TEST SOURCE PRESERVED: OK' "$report/resolution.log"
if grep -nE '^(<<<<<<< |=======|>>>>>>> )' "$backend/planning_api.py" "$backend/test_planning_api.py"; then
    echo "STOP: merge markers remain" >&2
    exit 1
fi
out="$(mktemp -d "$work/backend-test-retry-XXXXXX")"
mkdir -m 700 "$out/home"
py_ok() {
    [[ -x "$1" ]] && env -i PATH=/usr/bin:/bin HOME="$out/home" PYTHONNOUSERSITE=1 \
        "$1" -c 'import fastapi, pydantic, psycopg; from fastapi.testclient import TestClient; from fastapi import FastAPI; assert TestClient(FastAPI()).get("/missing").status_code == 404' \
        >/dev/null 2>&1
}
py=""
# Prefer a venv from the earlier successful mock test report.
for previous in "$work"/github-backend-history-*; do
    [[ -d "$previous" && -f "$previous/GITHUB-COMMIT.txt" && -f "$previous/backend-history-tests.log" ]] || continue
    [[ "$(cat "$previous/GITHUB-COMMIT.txt")" == 8887ef1c3ace3294386b35cefa975355517af75b ]] || continue
    grep -Eq '^Ran 26 tests? in ' "$previous/backend-history-tests.log" || continue
    grep -Eq '^OK[[:space:]]*$' "$previous/backend-history-tests.log" || continue
    if py_ok "$previous/venv/bin/python"; then
        py="$previous/venv/bin/python"
        break
    fi
done
# The older test venv is allowed only if its actual TestClient smoke test passes.
if [[ -z "$py" ]] && py_ok /var/tmp/cryptopilot-python-673/bin/python; then
    py=/var/tmp/cryptopilot-python-673/bin/python
fi
if [[ -z "$py" ]]; then
    echo "STOP: no compatible existing isolated TestClient environment"
    echo "NO PACKAGES INSTALLED"
    echo "REPORT DIRECTORY: $out"
    exit 3
fi
echo "TESTCLIENT SMOKE TEST: OK"
printf 'TEST PYTHON: %s\n' "$py"
run_python() {
    env -i PATH=/usr/bin:/bin HOME="$out/home" PYTHONNOUSERSITE=1 PYTHONDONTWRITEBYTECODE=1 "$py" "$@"
}
(
    cd "$backend"
    run_python - <<'PY'
import ast
from pathlib import Path
from unittest.mock import patch
import unittest

for name in ("planning_api.py", "test_planning_api.py", "test_planning_history_api.py"):
    ast.parse(Path(name).read_bytes())
print("PYTHON SYNTAX: OK")
with patch("psycopg.connect", side_effect=AssertionError("Unexpected real database connection")):
    suite = unittest.defaultTestLoader.loadTestsFromNames(
        ["test_planning_api", "test_planning_history_api"])
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    if not result.wasSuccessful():
        raise SystemExit(1)
    if result.testsRun < 8:
        raise SystemExit("Unexpected test count")
    from fastapi import FastAPI
    import planning_api
    app = FastAPI()
    app.include_router(planning_api.router)
    params = {p["name"] for p in app.openapi()["paths"]["/plans/{plan_id}"]["get"]["parameters"]}
    required = {"execution", "candidates", "lifecycle", "completion", "archive",
                "history", "history_limit", "after_event_id"}
    if not required <= params:
        raise SystemExit("Missing API parameters: " + str(sorted(required - params)))
    print("ALL REQUIRED API PARAMETERS: 8/8 OK")
PY
) 2>&1 | tee "$out/backend-tests.log"
sha256sum -c "$report/production-before.sha256"
printf '%s\n' "$py" > "$out/TEST-PYTHON.txt"
(
    cd "$out"
    sha256sum backend-tests.log TEST-PYTHON.txt > SHA256SUMS
    sha256sum -c SHA256SUMS
)
echo "PRODUCTION BACKEND UNCHANGED: OK"
echo "NO PACKAGES INSTALLED"
echo "REPORT DIRECTORY: $out"
echo "===== 67.4.6.6.5 BACKEND RETRY TESTS PASSED ====="
