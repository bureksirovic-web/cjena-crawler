# fix-371-chain report — PR #371 Luna FIX lane (bureksirovic-web/necesrazbojnice-crawler)

Branch `lane/rc1-osm-313`, worktree `~/worktrees/cjena-crawler/fix-371-chain`
(detached at base `321afca3`, pushed to remote `gh` only).

## Luna VERDICT FIX at head `321afca3` (PR #371)

> service/routers/v2.py — the municipality widening query ignores
> scope.chain_codes then filters rows in Python; adjacent stores of OTHER
> chains can fill NEARBY_STORE_CEILING and push eligible chain stores out
> before filtering, missing the requested chain's price. Fix: apply the
> chain filter IN SQL before ordering/limiting, retain the Python filter
> as a guard.

## Fix — `service/routers/v2.py` (`_municipality_widened_candidates`)

The widening SQL selected ALL adjacent-municipality stores (every chain)
and left the chain filter to Python after the row set was built. The chain
filter is now applied IN SQL, in the WHERE clause before ORDER BY and the
NEARBY_STORE_CEILING cap:

```sql
AND ($4::text[] IS NULL OR c.code = ANY($4::text[]))
```

with `scope.chain_codes` passed as the 4th parameter — the same
optional-filter form `_radius_widen_stores` (#607) already uses, so a
NULL/absent filter (no chain restriction) keeps the old behaviour exactly.
The Python chain filter is RETAINED as a belt-and-braces guard (it still
passes eligible rows and still excludes the town's own scope stores); the
docstring records the SQL-side filter. Only stores of the requested chain
can now reach the distance ordering and the 200-store ceiling, so other-
chain stores in polygon-adjacent municipalities can no longer fill the
ceiling and push the requested chain's stores out.

## Tests — `tests/test_osm_wiring_313.py` (+2, hermetic: no DB/sudo/network)

FakeDb extended: when the widening query text carries the chain-filter
clause AND a non-NULL chain parameter, it simulates the DB-side filter
(other-chain rows never returned) and records the widened query's returned-
row count; `ignore_sql_chain_filter=True` simulates a DB that ignores the
parameter (pre-fix behaviour).

* `test_widening_chain_filter_applied_in_sql_before_ceiling` — the finding's
  scenario: adjacent municipality holds NEARBY_STORE_CEILING+50 OTHER-chain
  stores, all CLOSER than the only requested-chain store. Asserts the SQL
  text carries the chain-filter clause, the parameter carries the chain
  codes, the DB-side filter returned only the eligible row (count == 1),
  and the eligible store's price survives end-to-end.
* `test_widening_python_chain_filter_remains_a_guard` — with a DB that
  ignores the chain parameter, the Python guard still yields a
  chain-correct candidate list and the eligible price is found.

Pin proof (stash-compare): with only the test changes applied and the code
fix stashed, `test_widening_chain_filter_applied_in_sql_before_ceiling`
FAILS at base with
`AssertionError: assert '$4::text[] IS NULL OR c.code = ANY($4::text[])' in ...`
— the test pins the fix. With the fix applied: 12 passed.

## Verification

* `uv run pytest tests/test_osm_wiring_313.py` → `12 passed`.
* Full suite `uv run pytest` → `1 failed, 2399 passed, 386 skipped,
  5 warnings in 129.51s`. The single failure is the KNOWN PRE-EXISTING
  `tests/test_towns_117_fix.py::test_fixed_csv_is_a_pure_reorder_of_the_original`:
  `AssertionError: live register gained unexpected columns ['non_spatial',
  'status'] beyond the known additive 'non_spatial' (cjena-hr#747 /
  ce32b538); re-evaluate the towns-117 snapshot instead of silently
  tolerating them` — proven pre-existing by stash-compare (identical
  failure at base `321afca3` with both touched files stashed). Not fixed
  here, per lane scope.
* The 386 skips are the DB-backed tests: agents on this rig have no
  createdb, so they skip with the documented named reason (existing
  behaviour). CI provisions a postgres service container and runs them
  fail-closed (CJENA_REQUIRE_*_DB=1), per .github/workflows/ci.yml.
* Lint/type: `uv run ruff check` → All checks passed; `uv run ruff format
  --check` → 358 files already formatted; `uv run ty check` → All checks
  passed (whole project, matching CI).