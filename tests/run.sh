#!/usr/bin/env bash
# Offline automated test suite for kgb-store-extras.
# Usage: bash tests/run.sh
set -u

root=$(cd "$(dirname "$0")/.." && pwd)
passed=0
failed=0

ok() { passed=$((passed + 1)); echo "ok - $1"; }
bad() { failed=$((failed + 1)); echo "not ok - $1"; [ -z "${2:-}" ] || echo "    $2"; }

run_step() {
  local label=$1
  shift
  local out
  if out=$("$@" 2>&1); then
    ok "$label"
  else
    bad "$label" "$out"
  fi
}

# --- Shell syntax & Python lint ------------------------------------------------------------------

run_step "tests/run.sh is valid bash" bash -n "$root/tests/run.sh"

if command -v ruff > /dev/null 2>&1; then
  run_step "ruff check passes with zero warnings" ruff check "$root/scripts" "$root/tests"
else
  bad "ruff is installed and available on PATH" "ruff not found"
fi

# --- Unit, integration, determinism, malformed-input, fake-out, and hygiene tests ----------------

for suite in test_prepare_3dsdb.py test_shards.py test_desc_pack.py test_ranks_v2.py test_hub.py test_collections.py test_index.py test_hygiene.py; do
  run_step "python3 -I -B tests/$suite" python3 -I -B "$root/tests/$suite"
done

# --- Committed empty collections & audit tables validate cleanly ---------------------------------

run_step "committed collections/ and audit/ pass five-layer validation" \
  python3 -I -B "$root/scripts/validate_collections.py" \
    --collections-dir "$root/collections" \
    --audit-dir "$root/audit"

echo
echo "$passed passed, $failed failed"
[ "$failed" -eq 0 ]
