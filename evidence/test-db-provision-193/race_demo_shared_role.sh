#!/bin/bash
# race_demo_shared_role.sh — deterministic demonstration of the #193 race.
#
# OLD pattern (tests/_db_provision.py in cjena-hr, and the cjena_reg usage in
# tests/test_codex_fixes.py before this lane): a CLUSTER-GLOBAL role
# (cjena_rw / cjena_reg) whose password is random PER PROCESS, with every
# provision_scratch() running ALTER ROLE <global> PASSWORD <random>.
#
# This script interleaves the ALTERs of two simulated pytest processes against
# one shared role and shows the second process's ALTER invalidates the first
# process's already-issued DSN (password authentication failed), while the
# per-run role name pattern (cjena_rw_<pid>) is immune by construction.
#
# Run as superuser via sudo -u postgres psql; scratch role dropped at the end.
set -u
PSQL="sudo -n -u postgres psql -v ON_ERROR_STOP=1 -tAc"
ROLE_SHARED="cjena_racedemo_shared"
ROLE_A="cjena_racedemo_a_$$"
ROLE_B="cjena_racedemo_b_$$"
PW_A=$(openssl rand -hex 16)
PW_B=$(openssl rand -hex 16)

cleanup() {
  $PSQL "DROP ROLE IF EXISTS $ROLE_SHARED" >/dev/null 2>&1
  $PSQL "DROP ROLE IF EXISTS $ROLE_A" >/dev/null 2>&1
  $PSQL "DROP ROLE IF EXISTS $ROLE_B" >/dev/null 2>&1
}
trap cleanup EXIT

echo "== OLD pattern: one cluster-global role, two processes, interleaved ALTERs =="
$PSQL "DROP ROLE IF EXISTS $ROLE_SHARED; CREATE ROLE $ROLE_SHARED LOGIN PASSWORD '$PW_A'" >/dev/null
echo "proc A: CREATE ROLE $ROLE_SHARED PASSWORD <random-A>  (provision_scratch, proc A)"
# Proc A establishes its connection/DSN with PW_A — like a pytest run holding a DSN.
if PGPASSWORD="$PW_A" psql "postgresql://$ROLE_SHARED@127.0.0.1:5432/postgres" -tAc "SELECT 1" >/dev/null 2>&1; then
  echo "proc A: connect with its password ............ OK"
else
  echo "proc A: connect with its password ............ UNEXPECTED FAIL"; exit 1
fi
# Proc B starts and runs its own ALTER ROLE against the SAME global role.
$PSQL "ALTER ROLE $ROLE_SHARED PASSWORD '$PW_B'" >/dev/null
echo "proc B: ALTER ROLE $ROLE_SHARED PASSWORD <random-B>  (provision_scratch, proc B)"
# Proc A's DSN still carries PW_A — the ALTER overwrote it mid-run.
if PGPASSWORD="$PW_A" psql "postgresql://$ROLE_SHARED@127.0.0.1:5432/postgres" -tAc "SELECT 1" >/dev/null 2>&1; then
  echo "proc A: reconnect with OLD password .......... OK (unexpected!)"
else
  echo "proc A: reconnect with OLD password .......... FAIL (password authentication failed)"
fi
if PGPASSWORD="$PW_B" psql "postgresql://$ROLE_SHARED@127.0.0.1:5432/postgres" -tAc "SELECT 1" >/dev/null 2>&1; then
  echo "proc B: connect with its password ............ OK"
else
  echo "proc B: connect with its password ............ UNEXPECTED FAIL"; exit 1
fi

echo
echo "== NEW pattern: per-run role names (cjena_racedemo_<pid>), interleaved provisioning =="
$PSQL "CREATE ROLE $ROLE_A LOGIN PASSWORD '$PW_A'" >/dev/null
$PSQL "CREATE ROLE $ROLE_B LOGIN PASSWORD '$PW_B'" >/dev/null
echo "proc A: CREATE ROLE $ROLE_A PASSWORD <random-A>"
echo "proc B: CREATE ROLE $ROLE_B PASSWORD <random-B>   (concurrent, no shared object)"
# B "re-provisions" (its own role only); A's role and DSN are untouched.
$PSQL "ALTER ROLE $ROLE_B PASSWORD '$PW_B'" >/dev/null
echo "proc B: ALTER ROLE $ROLE_B PASSWORD <random-B>     (B's own role only)"
ok=1
for r in "$ROLE_A:$PW_A" "$ROLE_B:$PW_B"; do
  name="${r%%:*}"; pw="${r##*:}"
  if PGPASSWORD="$pw" psql "postgresql://$name@127.0.0.1:5432/postgres" -tAc "SELECT 1" >/dev/null 2>&1; then
    echo "proc ${name##*_racedemo_}: connect with its password ............ OK"
  else
    echo "proc ${name}: connect FAILED"; ok=0
  fi
done
[ "$ok" = 1 ] || exit 1
echo
echo "VERDICT: shared-role ALTER pattern breaks the other process's DSN mid-run;"
echo "per-run role names make concurrent processes immune by construction."