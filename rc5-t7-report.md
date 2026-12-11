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