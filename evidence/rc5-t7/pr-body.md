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

Partial-seed fix (Luna FIX verdict on PR #366 head 6d742835, RESOLVED in 41c8c65):
a partially seeded `cjena.chain_latest_price` (≥1 row but a prices-bearing chain
missing its row) passed the global nonempty check and silently dropped that
chain's prices-only date. The endpoint now runs a BOUNDED completeness probe —
an index-driven `EXISTS` over only the chain ids the summary read reports
without a summary row, under the same ~1 s transaction-local
`statement_timeout`, never a grouped scan — and serves the honest empty shape
when any of them carries prices. A canceled probe answers 503 + `Retry-After: 60`
like the summary read.

Startup-hook common-path fix (Luna re-review FIX on PR #366, RESOLVED in a6c1b28):
`create_tables()` now calls `warn_chain_latest_price_startup` in its success
(happy) branch too, so a healthy boot with a missing/empty
`cjena.chain_latest_price` logs the same startup ERROR as the
privilege-refused path; the two call sites are mutually exclusive (no
double-log). Root-cause fix alongside: `service/db/psql.sql`'s
`immutable_unaccent` carries its own `SET search_path = public, pg_catalog`,
so every `CREATE OR REPLACE FUNCTION` no longer resets `proconfig` and the
trigram-index statements stop failing with `function unaccent(unknown, text)
does not exist` on PG 17+/18 fresh databases — `create_tables()` over asyncpg
completes instead of aborting the bootstrap. New happy-path test
(`test_startup_hook_fires_on_happy_path_when_summary_missing`, TDD red-first).

Proving command:
```
CJENA_REQUIRE_DB=1 uv run --frozen pytest tests/test_freshness_summary.py
```
Result: **18 passed** (0 failed, 0 skipped; re-confirmed pre-commit via the
`CJENA_CI_DSN` CI path — agent sudo is policy-blocked since 2026-12-11). TDD
red-first: 2 failed / 15 passed against head 6d742835 before the partial-seed
fix; 11 failed / 3 passed against base `4fb43c7` before the original
implementation; the happy-path test failed on the CLEAN assertion before the
psql.py hook call (evidence/rc5-t7/red3-run.txt).

Full suite (CI fail-closed flags): **2716 passed, 6 skipped, 1 failed** — the
single failure (`tests/test_towns_117_fix.py::test_fixed_csv_is_a_pure_reorder_of_the_original`)
is pre-existing on base `4fb43c7` (verified via `git stash`): the live towns
register gained an unexpected `status` column beyond the known additive
`non_spatial` — data drift in a file outside this lane's ownership (tracked as
cr#234), not caused by this change.

§4 full-suite re-run (head a6c1b28): **2712 passed, 5 skipped, 7 failed** —
cr#234 (pre-existing, above) plus 6 `test_consent_634.py` cases failing with
`UniqueViolationError` on `idx_users_name` in the SHARED `cjena_register_test`
DB. Diagnosed as ENVIRONMENTAL, not a regression (issue #376, tracked;
needs-admin reset filed as #377): the consent tests set
`skip_create_tables = True` (tests/test_consent_634.py:136) so they never call
`create_tables()` and cannot be affected by this §4 change; the stale
`idx_users_name` index is not in repo history; and the consent tests pass in
isolation (**10 passed**, evidence/rc5-t7/consent-isolation.txt). Test-count
math confirms no hidden regression: baseline 2723 (2716+6+1) + 1 new §4 test
= 2724 = 2712+5+7.

Lint/typecheck: `ruff check` + `ruff format --check` clean on all owned files;
`ty check` — All checks passed.

Refuter verdicts (local refuters, against the diff):
- Product diff (`91ddb22`): **SOUND** — 0×S1/S2 findings, 1×S3 filed on epic #267.
- Fixture commit (`1f71053`): **SOUND** — all 6 checks PASS.
- Partial-seed fix (`41c8c65`): **SOUND** — 0×S1/S2, 1×S3 filed on epic #267 (test gap only, no product impact).

Rollback: pure revert of this branch restores the legacy fallback (the removed
SQL is recoverable from git history at `4fb43c7`). No prod units, no
/etc/cjena, no prod DB touched; no DDL beyond read-only startup probes.

Opened by lane-done (DSH orchestrator on local Qwen4). Merge only with CI
green and a review by a lane that did not write this.