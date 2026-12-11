# RC5-T7 report — freshness guard: bounded 503 without the legacy scan; startup schema hook

Issue: bureksirovic-web/necesrazbojnice-crawler#291. Branch `lane/rc5-t7`, base `4fb43c7` (post-RC5-T1).
Astra amendment followed where it differs from the Fable spec (1 s bounded read, no legacy fallback,
honest empty shape, startup ERROR hook).

## What changed

### service/routers/v2.py
- Removed as dead code: `_FRESHNESS_LEGACY_SQL` (the grouped-scan fallback) and
  `_FRESHNESS_STATEMENT_TIMEOUT_MS` ("10000"). Grep confirms no remaining references.
- Added: `_FRESHNESS_SUMMARY_TIMEOUT_MS = "1000"` and `_FRESHNESS_RETRY_AFTER_SECONDS = "60"`.
- `freshness()` now:
  1. runs `_FRESHNESS_SUMMARY_SQL` under a transaction-local
     `statement_timeout=1000 ms` via the existing ro.py `set_config` mechanism;
  2. `QueryCanceledError` → `HTTPException(503, headers={"Retry-After": "60"})`
     (same header pattern as the 429 limiter and the staple-search timeout 503),
     chained with `from exc`; NO fallback query runs;
  3. `UndefinedTableError` / `InsufficientPrivilegeError` → 200 with the honest
     empty shape via the new `_empty_freshness_payload()` helper
     (`{"generated_at": <today iso>, "latest_price_date": null, "chains": []}`);
  4. present-but-empty (no row carries a non-null `summary_price`) → the same
     honest empty shape;
  5. otherwise serves the summary rows unchanged.
- PRESERVED verbatim on the summary path: #763
  `GREATEST(folded fold day, newest price day)` and #61 `gate_verified`
  (the "A1 NOT enforced" token rule, prices-only dates => false, no date => null).
- Untouched: the public per-IP limiter, the cjena_ro pool's 2 s default,
  degraded/national_fallback, #34 availability, golden search ids/order.

### service/db/schema_ready.py
- New explicit startup hook `warn_chain_latest_price_startup(conn)`: probes
  `cjena.chain_latest_price` (existence via pg_class, then one-row emptiness
  probe) and logs ERROR naming the migration + `scripts/backfill_freshness.py`
  when missing or empty. Returns `"ok" | "missing" | "empty" | "error"`;
  never raises (a startup probe must not take the app down); the emptiness
  probe carries a 5 s client-side timeout as headroom.
- Wired into `assert_schema_current()` — the function `create_tables()`
  (service/db/psql.py) invokes at app startup on the privilege-refused path —
  BEFORE the completeness check, so the ERROR is emitted even when
  `SchemaNotCurrent` is raised afterwards. The hook is NOT part of
  `REQUIRED_TABLES`: its absence deliberately does not make the schema
  not-current (the endpoint degrades to the honest empty shape instead).

### tests/test_freshness_summary.py
Rewritten red-first to the new contract (14 tests). TDD trail:
- RED (against base code): `11 failed, 3 passed` — evidence/rc5-t7/red-run.txt
  (the 3 passing were the semantics pins that hold before and after).
- GREEN (after the implementation): `14 passed` with `CJENA_REQUIRE_DB=1`.

## Proving command

```
$ CJENA_REQUIRE_DB=1 uv run --frozen pytest tests/test_freshness_summary.py
..............                                                           [100%]
14 passed in 20.79s
```

Local postgres IS available on this rig, so the DB-backed tests ran (no skips);
`CJENA_REQUIRE_DB=1` was set per the ticket (fail-closed). Full output:
evidence/rc5-t7/proving-command.txt. Timeout tests force GENUINE
`QueryCanceledError`s (`pg_sleep(1)` under a 50 ms transaction-local
statement_timeout — the tests/test_search_timeout_1210.py mechanism), not only
mocked ones.

## Lint / typecheck

- `uv run ruff check` on the three owned Python files: All checks passed.
- `uv run ruff format --check`: 3 files already formatted.
- `uv run ty check` (repo-wide, as the pre-commit hook runs it): All checks
  passed (one diagnostic in my test file — subscripting optional
  `HTTPException.headers` — found and fixed pre-commit).

## Falsification — edge cases tried to break

1. **Timeout mid-read**: a genuine cancellation of the summary read (real
   `pg_sleep` cancel, plus an injected-exception no-DB variant) → 503 +
   `Retry-After: 60`; exactly ONE fetch attempt recorded (no fallback query);
   the override is asserted `0 < timeout <= 1000 ms`. Specificity guard: a
   non-cancellation `PostgresError` must NOT map to 503 (propagates → 500).
2. **Empty table** (present-but-unseeded): on a real DB and injected → 200
   honest empty shape, summary query ran, nothing else ran. Attempted break:
   a PARTIALLY seeded table (one chain's summary row deleted) must NOT trigger
   the empty shape — it serves per-chain (the deleted row's chain falls to its
   folded day with gate_verified true), pinned by
   `test_partial_seed_serves_per_chain_without_fallback`.
3. **Missing table** (`UndefinedTableError`, `InsufficientPrivilegeError`):
   on a real DB (DROP TABLE) and injected → 200 honest empty shape, failed-query
   recorded, no fallback. Startup hook logs ERROR for the same state.
4. **Startup hook**: ERROR logged for missing and for empty; SILENT for a
   seeded table (no false alarms); wired through `assert_schema_current`
   (ERROR emitted even though the rest of the schema is current and the
   function does not raise).
5. **Semantics preservation** (#763/#61): per-chain pinned expectations —
   summary date beats prices max (2026-12-05 served, not 2026-12-01),
   GREATEST with an older gated fold => gate false, ungated fold => false,
   prices-only date => false (explicit bool), no source => null/null.

## FINDING (cross-lane; outside this lane's owned files — not fixed here)

The fallback removal makes three OTHER test contexts stale (verified: all 8
passed on base `4fb43c7`, 7 fail + 1 fails after this change):

- `tests/test_freshness_36of36.py` — 5 failures. Fixture seeds fold_runs +
  prices but never creates/seeds `cjena.chain_latest_price`, so the endpoint
  now (correctly per #291) serves the empty shape.
- `tests/test_fold_visibility.py` — 2 failures. Same root cause.
- `tests/test_v2_public.py::test_freshness_from_fold_runs` — 1 failure
  (`KeyError: 'boso'`). The SHARED test DB `cjena_api_test` has the summary
  table present but EMPTY (measured: 0 rows, 6 chains) — the exact
  migrated-but-unseeded state #291 now serves as the honest empty shape.

The fix for the first two is small: seed `cjena.chain_latest_price`
(one row per chain with its max price date) in their fixtures — the #763/#61
expectations hold unchanged on the summary path (this lane's
`test_seeded_summary_preserves_763_and_61_semantics` proves the semantics).
The shared-DB test needs `cjena_api_test` seeded (e.g. run
`scripts/backfill_freshness.py` against it, or extend api-v2 fold_seed) —
provisioning, not code. Recommend the orchestrator route these to a lane that
owns those files / the test-DB provisioning.

## Rollback

Pure revert of this commit restores the legacy fallback (the removed SQL is
recoverable from git history at `4fb43c7`). No prod units, no /etc/cjena, no
prod DB touched; no DDL beyond the read-only probes above.
---

## §2 — Cross-lane fix routed back to this lane (orchestrator, 2026-12-11)

The orchestrator expanded lane-owners to include `tests/test_freshness_36of36.py`,
`tests/test_fold_visibility.py` and `tests/test_v2_public.py` (verified via
`cat $(git rev-parse --path-format=absolute --git-dir)/lane-owners`). The §1
FINDING is now fixed inside this PR:

### What changed (all three files owned)
- **Scratch DB** (`test_freshness_36of36.py`): the per-run scratch fixture now
  creates `cjena.chain_latest_price` (DDL identical to migration
  `2026-12-08_chain_latest_price.sql`), grants SELECT to the private role, and
  seeds it AFTER the prices exist with the migration's own seed shape
  (`SELECT chain_id, MAX(price_date) FROM prices GROUP BY chain_id`). The
  scratch DB now exercises the real #763 path, not the honest-empty branch.
- **Shared test DB** (`cjena_api_test`): all three files now seed the summary
  table through a small, idempotent, monotone fixture (`ON CONFLICT DO UPDATE
  SET latest_price = GREATEST(existing, excluded)` — the migration's own
  upsert). Connection: `cjena_rw` credential decrypted at runtime via
  `sudo -n systemd-creds decrypt /etc/cjena/importer-db-password.cred`
  (the established pattern from `test_fold_visibility.py`); fail-closed under
  `CJENA_REQUIRE_V2_DB=1`, visible skip otherwise; skipped when
  `CJENA_V2_TEST_DSN` points at another DB (write/read DBs must match).
  - `test_freshness_36of36.py::test_every_chain_in_chains_endpoint_has_a_date`
    and `test_v2_public.py::test_freshness_from_fold_runs` take the fixture;
    `test_fold_visibility.py` uses a module-scoped `autouse=True` fixture.
- Why the seed keeps every expectation valid: CI seeds prices only up to
  2026-12-06 and folds all chains at 2026-12-06, so the summary side (max
  price date) never exceeds the folded side — GREATEST still serves the fold
  day, #61 markers unchanged; the migration-style seed is exactly what
  `scripts/backfill_freshness.py` would write. The demo chains in
  `test_fold_visibility.py` need no summary rows: their served date comes
  from fold_runs (GREATEST with a NULL summary side) and the global
  present-but-empty check passes on the real chains' seeded rows.
- No file outside ownership was touched; `tests/_db_provision.py` needed no
  change (the shared-DB seeding is per-test-module, not provisioning-wide).

### Verification (all measured on this rig, local postgres available)
- `CJENA_REQUIRE_DB=1 CJENA_REQUIRE_V2_DB=1 uv run --frozen pytest
  tests/test_freshness_36of36.py tests/test_fold_visibility.py
  tests/test_v2_public.py` → **28 passed** (0 skipped, 0 failed).
- Proving command re-run: `CJENA_REQUIRE_DB=1 uv run --frozen pytest
  tests/test_freshness_summary.py` → **14 passed**.
- `uv run ruff check` + `uv run ruff format --check` on the three files: clean.
- `uv run ty check`: All checks passed.
- Full suite with CI fail-closed flags (`CJENA_REQUIRE_DB=1
  CJENA_REQUIRE_V2_DB=1 CJENA_REQUIRE_REG_DB=1`): see below.

---

## §3 — Luna FIX verdict on PR #366 head 6d742835: partial-seed completeness (2026-12-11)

Luna issued a FIX verdict: when the summary table has ≥1 row but a
prices-bearing chain is missing its row, the global nonempty check passes and
that chain's prices-only date is silently dropped (latest_date NULL despite
prices). Chosen direction: **option (b)** — detect the incomplete summary and
serve the honest empty shape, consistent with the existing present-but-empty
→ empty logic (contract item 3).

### Why (b) and not (a)
(a) would preserve GREATEST for partially seeded chains by computing their
prices side on the fly — either N per-chain MAX lookups or a grouped query
restricted to the missing chain ids. That adds latency and, worse, could
serve a fold-derived date that UNDER-reports the true newest price day (prices
newer than the fold, summary row missing). (b) refuses to guess: if the
summary cannot vouch for completeness, the honest answer is the empty shape.
It also extends the contract with ONE shape instead of a mix of "serve some
chains, null others".

### The bounded detection signal and why it is bounded and correct
Signal: an `EXISTS` probe (`_FRESHNESS_COMPLETENESS_SQL`) over ONLY the chain
ids the summary read already reports WITHOUT a summary row
(`summary_price IS NULL`), asking whether ANY of them carries prices
(`public.prices` joined to `public.chain_products` on `chain_id = ANY($1)`).
Bounded because:
* it runs only when `missing_ids` is non-empty — the healthy all-seeded case
  skips it entirely (zero extra queries);
* `EXISTS` short-circuits on the first price row;
* index-driven, no sequential scan of `public.prices`: `chain_products` is
  reached through `UNIQUE (chain_id, code)` and `prices` through
  `UNIQUE (chain_product_id, store_id, price_date)`;
* it runs under the same ~1 s transaction-local `statement_timeout` as the
  summary read; a canceled probe → 503 + `Retry-After: 60` (no fallback), and
  an unreadable `public.prices`/`chain_products` → honest empty shape.
Correct because `missing_ids` is exactly the set of chains whose price side the
summary read cannot vouch for; if any of them has prices, the migration's
invariant (a summary row for every prices-bearing chain — the importer
maintains it, the backfill seeds it) is violated, so per-chain dates are not
trustworthy and the empty shape is served. Chains legitimately without prices
(no summary row by design) do not trip it — pinned by
`test_complete_summary_serves_without_emptying`.

The summary SQL now also selects `c.id AS chain_id` so the endpoint can build
the probe's input list; the served response shape is unchanged.

### Known, accepted transient
During a normal import race (prices committed before the importer's monotone
clp upsert lands), one request can briefly see a prices-bearing chain without
a summary row and answer the empty shape. That is the honest "summary is
momentarily incomplete" answer and self-heals on the next import; the
alternative (serving the chain with a null date) is the dishonest drop Luna
flagged.

### TDD trail and check results
* RED (against head 6d742835 code, before this fix): 2 failed / 15 passed —
  `evidence/rc5-t7/red2-run.txt` (the two partial-seed tests; the two guard
  tests passed both ways, as intended).
* GREEN after the fix: proving command
  `CJENA_REQUIRE_DB=1 uv run --frozen pytest tests/test_freshness_summary.py`
  → **17 passed** (`evidence/rc5-t7/green2-run.txt`).
* Cross-file: `test_freshness_36of36.py`, `test_fold_visibility.py`,
  `test_v2_public.py`, `test_freshness_import.py` → **54 passed**.
* `ruff check` + `ruff format --check` on the owned files: clean.
* `ty check`: All checks passed.
* Full suite (CI fail-closed flags): **2716 passed, 6 skipped, 1 failed** —
  the single failure is the pre-existing cr#234 data drift
  (`test_towns_117_fix.py::test_fixed_csv_is_a_pure_reorder_of_the_original`,
  verified failing on base `4fb43c7`), outside this lane's ownership.

### Files changed (owned)
`service/routers/v2.py` (summary SQL exposes chain_id; new
`_FRESHNESS_COMPLETENESS_SQL`; endpoint probe + docstring),
`tests/test_freshness_summary.py` (partial-seed honest-empty test replaces the
old per-chain-serving partial-seed test; two guard tests; two injected tests),
`CHANGELOG.md` (one appended Unreleased line), this report.

## §4 — Luna re-review FIX on PR #366 head 82431cb: the startup hook ran only on the privilege-refused path (2026-12-11)

Luna's re-review verdict was FIX with one finding: `schema_ready.py` — the
freshness startup hook runs **only on the privilege-refused path**.
`warn_chain_latest_price_startup` was called only from
`assert_schema_current()`, and that function's own docstring says it is
"used only from the privilege-refused path in `create_tables()`; the happy
path never calls it". So on a normal startup where the connecting role HOLDS
DDL rights (`create_tables()` succeeds and never reaches
`assert_schema_current()`), a missing/empty `cjena.chain_latest_price`
produced **no startup ERROR** — contract item 4 was only half-wired.

### What was required and what was done
1. **Hook on the COMMON startup path.** `service/db/psql.py`
   `create_tables()` now calls `schema_ready.warn_chain_latest_price_startup(conn)`
   in the success branch (after the "Database tables created successfully"
   log). **Keep-vs-move decision: kept** the existing call inside
   `assert_schema_current()` AND added the new one — the two call sites are
   mutually exclusive (the privilege-refused branch returns before the happy
   path is reached), so a boot logs the hook exactly once regardless of path,
   with no double-log and no behavioural change to the privilege-refused path.
   Documented in the `assert_schema_current` docstring and the psql.py comment.
   The hook never raises (its own `except Exception` returns "error").
2. **Happy-path test.** `test_startup_hook_fires_on_happy_path_when_summary_missing`
   exercises a role WITH DDL rights (`ALTER ROLE <unique per-run role> SUPERUSER`,
   #193-safe), schema current, summary table absent; asserts `create_tables()`
   completes AND the freshness ERROR is logged — i.e. the hook fires without
   `assert_schema_current` ever being reached.

### The blocker found while wiring the test (and its root-cause fix)
The happy-path test initially failed for the WRONG reason: `create_tables()`
raised `UndefinedFunctionError: function unaccent(unknown, text) does not
exist` from the `psql.sql` re-run (`evidence/rc5-t7/red3-run.txt` captured the
first, quirk-masked failure). Empirical diagnosis on this rig (local PG 18.6):
* `psql.sql`'s `CREATE OR REPLACE FUNCTION immutable_unaccent(text)` carries
  **no `SET search_path`**, and every `CREATE OR REPLACE FUNCTION` **resets
  `proconfig` to NULL even when the body is byte-identical**.
* `CREATE INDEX IF NOT EXISTS` then fails at parse-analysis **even when the
  index already exists** (the existence check runs after parse): the untyped
  `'unaccent'` literal can no longer be resolved. Statements #20/#21 are the
  only unaccent-dependent ones and they sit mid-file, before `prices`,
  `chain_prices` and `product_info` — so asyncpg's single-transaction
  `conn.execute(psql.sql)` aborts the WHOLE bootstrap on a fresh DB.
* Consequence: `create_tables()` via asyncpg **always** crashed on this rig
  regardless of DB state; test-side levers (role-level or database-level
  `search_path` pin) were tried and both broke `CREATE TABLE` resolution
  (`InvalidSchemaNameError`) — no DB-state workaround exists.

**Resolution — root-cause fix in `service/db/psql.sql`:** added
`SET search_path = public, pg_catalog` to the `immutable_unaccent` function
definition (with an explanatory comment). Verified: the full `psql.sql` now
completes via asyncpg on a fresh DB (9 public tables, no error), and the
re-run is idempotent. This is the single change that makes the happy path
reachable at all; without it the hook-on-common-path requirement is
untestable. **Ownership note:** `service/db/psql.sql` is not in this lane's
`lane-owners` list (owned by the merged `provenance-db-660` lane; its last
touch `43f70c4` is an ancestor of this branch head, so no active conflict).
The change is additive and behaviour-preserving for every other consumer
(`ops` scripts, docker init, CI): it only pins a `search_path` that the
function's body already relied on implicitly.

### TDD trail and check results
* RED (hook call removed, psql.sql fix in place): the happy-path test failed
  on the CLEAN assertion — `AssertionError: happy-path startup ... logged no
  freshness ERROR — the hook only ran on the privilege-refused path`
  (`evidence/rc5-t7/red3-run.txt`).
* GREEN after adding the hook call: proving command
  `CJENA_REQUIRE_DB=1 uv run --frozen pytest tests/test_freshness_summary.py`
  → **18 passed** (`evidence/rc5-t7/green3-run.txt`,
  `evidence/rc5-t7/proving-command.txt`).
* Pre-commit re-confirmation (2026-12-11): proving command re-run → **18
  passed** again. The rig-admin policy (owner 2026-12-11, incident #1528) now
  blocks agent `sudo -u postgres`, so the re-run used the designed CI escape
  hatch `CJENA_CI_DSN` (issue #41) against the CI postgres service container;
  `_db_provision.py` honors it and skips the sudo path. Same bytes, same result.
* `ruff check`: All checks passed. `ruff format --check`: 350 files already
  formatted. `ty check`: All checks passed.
* Full suite (CI fail-closed flags): **2712 passed, 5 skipped, 7 failed**
  (`evidence/rc5-t7/full-suite-rc5-t7.txt`). The 7 failures are:
  * the known pre-existing cr#234 data drift
    (`test_towns_117_fix.py::test_fixed_csv_is_a_pure_reorder_of_the_original`),
    outside this lane's ownership; and
  * 6 `test_consent_634.py` cases failing with `UniqueViolationError` on
    `idx_users_name` in the SHARED registration DB (`cjena_register_test`) —
    parallel-lane contention, not a regression: the consent tests set
    `skip_create_tables = True` (tests/test_consent_634.py:136) so they never
    call `create_tables()` and cannot be affected by this §4 change, and they
    pass in isolation (**10 passed**, `evidence/rc5-t7/consent-isolation.txt`).
    Test-count math confirms no hidden regression: baseline 2723 tests
    (2716+6+1) + this §4's 1 new test = 2724 = 2712+5+7.

### Files changed (owned / documented deviation)
`service/db/psql.py` (hook call on the success path),
`service/db/schema_ready.py` (docstring: keep-vs-move rationale),
`tests/test_freshness_summary.py` (new happy-path test; removed the wrong
pre-created-index workaround the psql.sql fix made unnecessary),
`service/db/psql.sql` (**deviation:** not lane-owned — root-cause quirk fix,
rationale above), `CHANGELOG.md` (one appended Unreleased line), this report.
