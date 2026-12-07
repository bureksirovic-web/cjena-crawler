# test-db-provision-193 report — concurrent-suite ALTER ROLE race (issue #193)

Lane: `lane/test-db-provision-193`, base `521b32e`. Worker: db-provision-193b
(finishes the lane whose diagnosis committed nothing; its evidence is in
`evidence/test-db-provision-193/`).

## What was broken (#193, S2 tests)

Two shapes of the same race, both measured by the dead lane:

1. **Shared-role ALTER race.** A cluster-global role (`cjena_rw` /
   `cjena_reg`) with a random password **per process**: every
   `provision_scratch()` ran `ALTER ROLE <global> PASSWORD <random>`.
   Concurrent pytest processes overwrite each other's password mid-run;
   DSNs established before the other ALTER die with
   `password authentication failed`, unattributed. Demonstrated
   deterministically by `race_demo_shared_role.sh`
   (`race_demo_output.txt`).
2. **Fixed scratch-DB-name race.** The old `tests/test_codex_fixes.py`
   used fixed names (`cjena_codexfix_p1_test`); `DROP DATABASE` +
   `createdb` is not atomic, so concurrent runs failed with
   `duplicate key value violates unique constraint
   "pg_database_datname_index"`. Measured: **10 of 20 concurrent
   process-runs failed** (`old_code_concurrent_summary.txt`,
   `old_code_concurrent_failure_sample.txt`).

Note: `tests/_db_provision.py` did not exist in this repo at base `521b32e`
(verified: `git log --all -- tests/_db_provision.py` empty; the issue body
describes it from the back-review of a different checkout). The owned file
list names it, so this lane **creates** it as the concurrency-safe
provisioning module, and refactors the real offender that does exist here —
`tests/test_codex_fixes.py` (owned per `lane-owners`) — onto the same
pattern.

## The fix

- **`tests/_db_provision.py` (new).** `provision_scratch()` creates a
  **per-call unique** scratch database (`cjena_scratchdb_<pid>_<random>`)
  and a **private LOGIN role** (`cjena_scratch_<pid>_<random>`) with its own
  random password, in one `CREATE ROLE ... PASSWORD` statement. **No shared
  object is ever ALTERed** — concurrent processes are immune by
  construction. Returns a `ScratchProvision` (dsn/role/database; password
  redacted from `repr`). `deprovision()` is best-effort (drops DB + role,
  swallows timeouts — a 30 s `dropdb` TimeoutExpired under concurrent load
   was measured making cleanup itself the failure; fixed).
  `reap_stale_scratch_roles()` reaps crash leftovers. Password validated
  lowercase-hex before DDL interpolation. `require_local_postgres()` keeps
  the R6 skip-visibility gate (`CJENA_REQUIRE_DB=1` fails closed).
- **`tests/test_codex_fixes.py` (refactored, owned).** `_provision()` now
  creates a per-call unique DB name and a private per-call role with its
  own password; the provision SQL's `cjena_reg` / `ON DATABASE cjena`
  targets are substituted for the private ones. `RegisterDatabase` is
  constructed with `expected_role=<private role>` so the #66 guard still
  runs (role must match and must not be `cjena_rw`/`postgres`). The
  falsification pin (42501 without the sequence grant) is unchanged and
  still passes. `_reg_password()` (the #191 dead branch + cred-file
  dependency) is gone: the private role makes it unreachable by design.
  Cleanup is autouse + best-effort.
- **`tests/test_db_provision_193.py` (new, owned).** Pins: private DSN
  connects and writes; a second provision does not break the first (the
  #193 regression pin, in-process); role names match
  `cjena_scratch_<pid>_<hex>` and are unique per call; **AST source pin:
  no executed SQL string in `_db_provision.py` contains `ALTER ROLE`**
  (docstrings describing the old pattern are prose and excluded);
  `deprovision` really removes role + database; backward-compatible
  signature.

Backward compatibility: `provision_scratch()` is keyword-only with an
optional database; `_provision(name=None, *, with_sequence_grant)` keeps
its old call shape (positional name still accepted, now optional).

## Proof

- **Concurrency proof (required):** two concurrent pytest processes running
  the scratch-DB tests, 10 iterations = **20 process-runs**:
  `evidence/test-db-provision-193/new_code_race_demo.sh` →
  `evidence/test-db-provision-193/new_code_concurrent_summary.txt`.
  Result: **20/20 passed** (8 tests per run; vs 10/20 failing under the
  old code).
- Full suite (`uv run pytest`, one run, 2026-12-07): **628 passed,
  1 skipped, 0 failed** in 49.53 s. No failure mentioned cjena_rw auth, so
  no retry was needed (the known cross-lane #193 race did not bite this
  run; other lanes' suites were running concurrently).
- ruff (format + check, line-length 88) and ty: green on all changed files.

## Notes / deviations

- `lane-owners` (lane metadata in `.git`, not a repo file) gained one line,
  `tests/test_db_provision_193.py`, because the task owns "only files you
  add/create for this fix" under `tests/test_*.py` and the metadata file
  predates the new test file. No repo file outside the owned globs changed.
- Issue #191 (dead `_reg_password` branch; dev box without
  `reg-db-password.cred` fails instead of skipping): the refactor removes
  the branch and the cred-file dependency entirely — the private per-run
  role needs no credential file. The midnight-`date.today()` part of #191
  is crawler code, outside this lane's owned files; not addressed here
  (stays open in #191).
- No live-DB writes beyond scratch DB/role creation; `:8123` untouched;
  no systemd services restarted.