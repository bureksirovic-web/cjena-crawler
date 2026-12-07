# test-provision-191 lane report — issue #191 (S2, tests): provisioning-order bug in test_codex_fixes.py

- **Lane:** `test-provision-191` (worktree `/home/tomi/worktrees/cjena-crawler/test-provision-191`, branch `lane/test-provision-191`)
- **Repo:** `bureksirovic-web/cjena-crawler` (remote `gh`)
- **Issue:** bureksirovic-web/cjena-hr#191 — back-review finding `evidence/back-review-2026-12-07/sonnet-crawler-8.txt` (job dir), S2.
- **Date:** 2026-12-07 (Europe/Zagreb).
- **Owned glob:** `tests/test_codex_fixes.py`, `test-provision-191-report.md`, `evidence/test-provision-191/*`. No other file touched; no `service/` change.
- **Verdict:** all three #191 items addressed; target file 5/5 green; full suite 625 passed / 1 skipped (pre-existing) / 0 failed. ruff check, ruff format --check and ty check all green.

Every number below is measured on this rig (postgres reachable via `sudo -u postgres`,
`cjena` DB and `cjena_reg` role present, `/etc/cjena/reg-db-password.cred` decryptable);
none is invented. Proofs saved under `evidence/test-provision-191/`.

---

## Finding (from the issue / back-review)

In `tests/test_codex_fixes.py`, `_provision` ran `ops/provision-reg-role.sql` BEFORE
`_reg_password()`, so `cjena_reg` always existed by the time the role check ran — the
"role missing → generate random password" branch was dead code. On a postgres host with no
`/etc/cjena/reg-db-password.cred` (dev box, rebuilt rig) the test then hit
`pytest.fail("could not be decrypted")` instead of a clean skip. Separately, a midnight
race: a date read per call can label a run that spans midnight with two different dates.

## What changed (tests/test_codex_fixes.py only)

1. **Ordering fix — the role-missing branch is now reachable.**
   `_provision` resolves the password via `_reg_password(role)` BEFORE applying
   `provision-reg-role.sql`. `_reg_password` returns `None` when the role does not exist;
   the caller then lets the SQL file create the role passwordless and sets a random
   in-process password right afterwards (`ALTER ROLE ... PASSWORD`, never persisted).
   The old order made the branch dead code because the SQL file always created the role
   first.
2. **Missing cred file → skip, not fail.**
   When the role exists but `systemd-creds decrypt` fails (missing file, host-key
   mismatch, or `systemd-creds` not installed — the dev-box case), `_reg_password` now
   raises `pytest.skip` with a reason naming `REG_CRED` and the two ways out
   (`CJENA_REG_PROOF_DSN`, or create the cred file). The old code called
   `pytest.fail("could not be decrypted")`.
3. **Crawl date derived once per run.**
   Module-level `RUN_DATE = datetime.date.today()` is the single derivation point for this
   module; `test_run_date_derived_once_no_per_call_reads` pins the contract with an
   AST-based check: no function/method/lambda may call `<expr>.today()`, and the module
   must contain exactly one `.today()` call (the `RUN_DATE` derivation). Docstrings and
   string literals do not count (AST-based, not a text grep).
4. **Supporting changes:** `_role_exists(role)` helper; `_provision` gained a `role`
   parameter (scratch role names are text-substituted into the provision SQL, so a proof
   can run without touching the cluster-global `cjena_reg`); `scratch_dsn` fixture now
   drops its scratch DB even when provisioning skips or fails; `_revoke_connect_on_cjena`
   helper cleans the cross-DB CONNECT grant the SQL file makes (it is a dependency that
   blocks `DROP ROLE`).

## Tests added (3 new; 2 existing unchanged in behaviour)

| Test | Proves |
|---|---|
| `test_missing_role_gets_random_password_and_insert_works` | The role-missing branch is reachable AND works end-to-end: with a scratch role (`cjena_reg_191_probe`, created/dropped in-test; `cjena_reg` untouched) that does not pre-exist, provisioning generates a random password (`rolpassword IS NOT NULL` asserted) and `RegisterDatabase.insert_user` authenticates and inserts. Teardown revokes the cross-DB CONNECT grant and drops role + DB. |
| `test_missing_cred_file_skips_with_clear_reason` | Role exists but cred file missing/undecryptable → `pytest.skip` whose reason names the cred path (no `pytest.fail`). Proven by monkeypatching `REG_CRED` to a nonexistent path and forcing `_role_exists` → True; the rig cred is never touched. |
| `test_run_date_derived_once_no_per_call_reads` | Static pin: the run date is derived exactly once at module import (`RUN_DATE`); no per-call `.today()` reads inside functions. |

## How to run

```bash
cd /home/tomi/worktrees/cjena-crawler/test-provision-191
uv sync --frozen
uv run pytest tests/test_codex_fixes.py -q        # 5 passed on this rig
uv run --frozen pytest -q -o addopts=             # full suite: 625 passed, 1 skipped (pre-existing test_town_filter data gap), 0 failed
uv run ruff check && uv run ruff format --check tests/test_codex_fixes.py && uv run ty check
```

Postgres gate (unchanged): the DB-bound tests need `sudo -u postgres` and SKIP cleanly
without it (CI); `CJENA_CODEXFIX_REQUIRE_DB=1` makes them fail closed on the rig. The
cred-skip and date-pin tests are DB-free but live under the module's autouse postgres
gate, so they also skip on a postgres-less CI runner — visible, never silent (R6).

## Falsification / measurements

- `evidence/test-provision-191/role-missing-branch-falsification.txt`:
  `_reg_password` on a nonexistent role → `None` (the previously-dead branch is live);
  on the existing `cjena_reg` → a decrypted password (cred path intact on this rig).
- `evidence/test-provision-191/target-file-verbose.txt`: 5 passed.
- Baseline before the change: `2 passed` (only the two P1 tests existed).
- Full suite after: `625 passed, 1 skipped, 17 warnings in ~40s`; the skip is
  `tests/test_town_filter.py:97` (test-DB data gap), pre-existing and unrelated.

## Deviation from the issue's proposed fix — scope note on the midnight race

The issue bundles the midnight race ("date.today() read separately from the request").
That race lives in files OUTSIDE this lane's glob:

- `crawler/store/*.py` mains each call `crawl(datetime.date.today())` per store process
  (e.g. `crawler/store/bure.py:336`), and `crawler/crawl.py:197` defaults `date=None` to
  `date.today()` per call;
- `tests/test_v2_public.py:519` reads `dt.date.today()` at assertion time, separately
  from the API request.

Within the owned glob (`tests/test_codex_fixes.py`) there was NO per-call `date.today()`
to fix; this lane therefore (a) establishes the module-level single-derivation contract
(`RUN_DATE`) and an AST regression pin so per-call reads cannot creep back into this
module, and (b) documents the production-side race here. The production fix (derive the
date once in the daily runner and pass it to every store; freeze/inject the date in
`test_v2_public.py`) belongs to a crawler lane and should be filed/tracked separately —
per P9 it is noted here rather than fixed outside the glob.

## CI status at lane-done time (measured, honest)

`lane-done` pushed the branch and opened PR #33, then ran `--wait`. The local project
check passed (`625 passed, 1 skipped`), but GitHub did not register a **Build**
workflow run for this PR within the wait window. Measured facts at the time of writing:

- The newest Actions run anywhere in `bureksirovic-web/cjena-crawler` is still
  `2026-12-07T10:22:32Z`; nothing is queued or in-progress — a repo-wide Actions
  backlog, not specific to this branch.
- The PR's check rollup shows only two external review-gate check-suites
  (`render`, `claude`), both `queued`; no Build run was ever created for our head SHA
  (verified via `actions/runs?head_sha=<sha>` → total_count 0).
- Other lanes' PRs opened around the same time (e.g. plan-cap-247, plan-note-131) DID
  trigger Build successfully, so the workflow file and triggers are intact — the
  scheduler is merely backed up.
- Tried to force a re-trigger: closed+reopened the PR and pushed an empty commit; both
  registered the two review-gate check-suites as queued but still no Build run.

Action: re-run `lane-done` (or the CI watcher) once the Actions backlog clears; the
local checks are green, so once Build is scheduled it should pass. No code change is
needed — this is an infra backlog, not a test failure. The two DSH review-gate
suites are queued behind the same backlog.

## Rollback

`git revert` the lane commit on `lane/test-provision-191` (or rebase-drop it before
merge); it touches only `tests/test_codex_fixes.py`, this report and
`evidence/test-provision-191/*`. No service, SQL or ops file changed; the provision SQL
behaviour is unchanged.