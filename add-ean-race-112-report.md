# add-ean-race-112 report — Fixes bureksirovic-web/cjena-hr#112 (S2)

Lane: `lane/add-ean-race-112`, base `521b32e`. Verdict: DONE (see acceptance
proofs below).

## Problem

`service/db/psql.py` `add_ean` did a bare
`INSERT INTO products (ean) VALUES ($1) RETURNING id` against
`products.ean VARCHAR(50) UNIQUE NOT NULL` (`service/db/psql.sql:85`,
constraint `products_ean_key`). Two importers importing different chains
concurrently both hit the same EAN → one gets `UniqueViolationError`.

### Investigation evidence

- Colliding EANs confirmed in the LIVE cjena DB (read-only query,
  `cjena_ro`, 2026-12-07):
  `SELECT ean, count(*) FROM products WHERE ean IN ('9062300131380','4008600433750') GROUP BY ean;`
  → `4008600433750|1`, `9062300131380|1` — both present, matching the
  issue's measurement (9062300131380 in plodine AND spar products.csv;
  4008600433750 in bipa AND spar).
- Callers: `service/db/import.py:407` (`global_product_id = await
  db.add_ean(barcode)`) and `service/db/enrich.py:119` (fallback when a
  barcode has no existing product row). Both consume only the returned
  id.
- Accepted pattern: `add_many_chain_products` (psql.py, issue #82) uses
  `ON CONFLICT ... DO UPDATE` with a `WHERE ... IS DISTINCT FROM` guard.

## Fix

`add_ean` only (function-level split honoured; `git diff` shows the
add_ean region only — no other psql.py function touched, in particular
`search_products` untouched):

```sql
INSERT INTO products (ean) VALUES ($1)
ON CONFLICT (ean) DO UPDATE SET ean = EXCLUDED.ean
RETURNING id
```

Why not the exact #82 guarded form: the `WHERE products.ean IS DISTINCT
FROM EXCLUDED.ean` guard makes a false-WHERE conflict return **zero
rows** (verified empirically against cjena_api_test: `INSERT 0 0`,
`fetchval` → None), and this caller needs the id back via RETURNING. The
self-assign `SET ean = EXCLUDED.ean` (no guard) returns the existing id
(verified: `INSERT 0 1`, id returned) and is conflict-safe. Postgres
skips the physical row version when no column value changes, so the
self-assign is effectively a no-op on the existing row.

### Caller changes

**None needed.** Both callers keep working unchanged in signature:
- `import.py:407` — on conflict it now receives the *existing* product's
  id, which is exactly the "already imported" semantics it wants
  (previously it would have crashed mid-loop, poisoning the re-run).
- `enrich.py:119` — return value already ignored; the fallback path now
  silently succeeds instead of raising when another importer beat it to
  the EAN.

## Tests (tests/test_add_ean_112.py, NEW)

Real `PostgresDatabase.add_ean` against the seeded test DB
(`cjena_api_test`) via the rw credential (runtime systemd-creds decrypt,
same pattern as `tests/test_fold_visibility.py`; no credential in any
file). Pool `min_size=2` so the concurrency test uses two distinct
backend connections (the production race shape). Test EANs
(`9900000000112`, `9900000000129`) are outside the real GTIN space and
deleted in a finally-cleanup.

- (a) `test_same_ean_twice_returns_same_id` — same EAN twice → same id,
  no error.
- (b) `test_concurrent_same_ean_inserts_both_succeed` —
  `asyncio.gather` of two inserts of the same EAN → both succeed, same id.
- (c) `test_different_ean_still_creates_new_row` — distinct EANs →
  distinct ids, exactly 2 rows.

## Acceptance criteria — proofs

1. **Red→green.**
   - RED (pre-fix, unfixed module):
     `CJENA_REQUIRE_V2_DB=1 uv run --frozen pytest tests/test_add_ean_112.py -v`
     → `2 failed, 1 passed` — both failures
     `asyncpg.exceptions.UniqueViolationError: duplicate key value violates
     unique constraint "products_ean_key"`. Output:
     `evidence/add-ean-race-112/prefix-run.log`.
   - GREEN (post-fix): same command → `3 passed`. Output:
     `evidence/add-ean-race-112/postfix-run.log`.
2. **Concurrent same-EAN insert test passes** — test (b) above, PASSED in
   postfix-run.log (two coroutines, same id).
3. **No regression / diff scope.**
   - `git diff` shows `service/db/psql.py | 22 +++...` confined to the
     `add_ean` region (docstring + SQL literal); no other function.
   - Full suite: `uv run --frozen pytest -q` → green
     (`evidence/add-ean-race-112/full-suite.log`). Existing
     add_ean/import/enrich tests (`tests/service/db/test_import.py` and
     the rest of the suite) included and passing. The known #193 race
     (concurrent ALTERs of the shared cjena_rw role) did not recur; no
     retry needed.
4. **ruff + ty clean.**
   `uv run --frozen ruff check service/db/psql.py tests/test_add_ean_112.py`
   → All checks passed; `ruff format --check` → 2 files already formatted;
   `uv run --frozen ty check service/db/psql.py tests/test_add_ean_112.py`
   → All checks passed.

## Rollback

`git revert` of the single commit (one function body); the pre-fix bare
INSERT is the previous state. No schema change, no data migration.

## Constraints honoured

- :8123 not restarted; live DB touched read-only only (one SELECT).
- Owned files only: `service/db/psql.py` (add_ean only),
  `tests/test_add_ean_112.py` (new), this report, evidence dir.
  import.py / enrich.py needed no change.