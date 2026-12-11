Fixes #291
Part of bureksirovic-web/necesrazbojnice-crawler#267

GET /v2/freshness/ drops the legacy grouped-scan fallback (RC5-T7, issue #291,
Astra amendment): the `cjena.chain_latest_price` summary read runs under a ~1 s
transaction-local `statement_timeout`; `QueryCanceledError` answers 503 +
`Retry-After: 60` with NO fallback query; a missing/unreadable or
present-but-empty summary table answers 200 with the honest empty shape
(`chains: []`). A startup hook in `service/db/schema_ready.py` logs ERROR when
the table is missing or empty. #763 GREATEST(folded fold day, newest price day)
and #61 gate_verified semantics are preserved verbatim on the summary path;
`_FRESHNESS_LEGACY_SQL` and `_FRESHNESS_STATEMENT_TIMEOUT_MS` removed as dead
code. The three stale test contexts left by the fallback removal are fixed in
this PR (scratch DB + shared `cjena_api_test` seeding, idempotent monotone
upsert as `cjena_rw`).

Proving command:
```
CJENA_REQUIRE_DB=1 uv run --frozen pytest tests/test_freshness_summary.py
```
Result: **14 passed** (0 failed, 0 skipped; local postgres present, DB-backed
tests ran; timeouts force genuine `QueryCanceledError`s). TDD red-first:
11 failed / 3 passed against base `4fb43c7` before implementation
(`evidence/rc5-t7/red-run.txt`).

Full suite (CI fail-closed flags): **2713 passed, 6 skipped, 1 failed** —
the single failure (`tests/test_towns_117_fix.py::test_fixed_csv_is_a_pure_reorder_of_the_original`)
is pre-existing on base `4fb43c7` (verified via `git stash`): the live towns
register gained an unexpected `status` column beyond the known additive
`non_spatial` — data drift in a file outside this lane's ownership (tracked
as cr#234), not caused by this change.

Lint/typecheck: `ruff check` + `ruff format --check` clean on all owned files;
`ty check` — All checks passed.

Refuter verdicts (local refuters, parallel, against the diff):
- Product diff (`91ddb22`): **SOUND** — 0×S1/S2 findings, 1×S3 filed on
  epic #267.
- Fixture commit (`1f71053`): **SOUND** — all 6 checks PASS.

Rollback: pure revert of this branch restores the legacy fallback (the removed
SQL is recoverable from git history at `4fb43c7`). No prod units, no
/etc/cjena, no prod DB touched; no DDL beyond read-only startup probes.

Opened by lane-done (DSH orchestrator on local Qwen4). Merge only with CI
green and a review by a lane that did not write this.