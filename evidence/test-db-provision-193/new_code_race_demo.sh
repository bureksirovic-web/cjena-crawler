#!/bin/bash
# new_code_race_demo.sh — the #193 fix proof under concurrency.
#
# Runs the scratch-DB test files (tests/test_db_provision_193.py — the new
# per-run-role provisioning module — and tests/test_codex_fixes.py — the
# file the OLD code actually failed in, now refactored to the same
# per-call-unique database + private role pattern) as TWO concurrent pytest
# processes for 10 iterations = 20 process-runs. Every run must pass:
# per-call unique role names and unique scratch-DB names mean no shared
# object is ever ALTERed or created twice, so the processes cannot race.
# Contrast: old_code_concurrent_summary.txt (10/20 failures under the old
# shared-role pattern) and race_demo_shared_role.sh (the deterministic
# ALTER-race demonstration).
#
# Requires: local postgres via sudo -u postgres (rig only). CJENA_REQUIRE_DB=1
# and CJENA_CODEXFIX_REQUIRE_DB=1 make missing postgres fail closed instead
# of skipping.
set -u
cd "$(dirname "$0")/../.."
ITER=${1:-10}
TESTS="tests/test_db_provision_193.py tests/test_codex_fixes.py"
pass=0
fail=0
for i in $(seq 1 "$ITER"); do
  CJENA_REQUIRE_DB=1 CJENA_CODEXFIX_REQUIRE_DB=1 uv run --frozen pytest -q -o addopts= \
    $TESTS >"/tmp/ncrate_a_$i.log" 2>&1 &
  pa=$!
  CJENA_REQUIRE_DB=1 CJENA_CODEXFIX_REQUIRE_DB=1 uv run --frozen pytest -q -o addopts= \
    $TESTS >"/tmp/ncrate_b_$i.log" 2>&1 &
  pb=$!
  wait "$pa"; ra=$?
  wait "$pb"; rb=$?
  ta=$(tail -1 "/tmp/ncrate_a_$i.log")
  tb=$(tail -1 "/tmp/ncrate_b_$i.log")
  echo "iter $i: A rc=$ra ($ta) | B rc=$rb ($tb)"
  if [ "$ra" -eq 0 ] && [ "$rb" -eq 0 ]; then pass=$((pass+2)); else fail=$((fail+2)); fi
done
echo "NEW CODE: $pass passing process-runs out of $((pass+fail))"
[ "$fail" -eq 0 ] || exit 1