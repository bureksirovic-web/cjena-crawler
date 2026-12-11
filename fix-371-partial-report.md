# fix-371-partial report — PR #371 Luna FIX lane (bureksirovic-web/necesrazbojnice-crawler)

Branch `lane/rc1-osm-313`, worktree `~/worktrees/cjena-crawler/fix-371-partial`
(detached at base `6790b7db`, pushed to remote `gh` only).

## Luna VERDICT FIX #2 at head `2310ed6` (PR #371)

> service/routers/v2.py:2635 — Widened rows are added to `stores` before the
> SQL result is filtered in Python. If the DB returns other-chain rows,
> those rows reach `_scan_missing_price_batches` and can supply another
> chain's price; the nearby-cache guard does not protect the price scan.
> Filter widened rows by `scope.stores` and `scope.chain_codes` before
> registering or scanning them.

### Fix #2 — `service/routers/v2.py` (`_nearby_prices_for_missing`)

The widened rows returned by `_municipality_widened_candidates` are now
filtered AGAIN at the call site, by `scope.stores` (town's own scope stores)
AND `scope.chain_codes`, BEFORE the nearby-cache registration loop and
BEFORE `_scan_missing_price_batches` — the same filter form the radius path
applies to its candidates. A row leaking from the candidate query (DB
ignoring the in-SQL chain filter, or the candidate-side guard regressing)
can no longer be registered in `scope.nearby` or supply another chain's
price. The in-SQL chain filter added by the first Luna FIX is untouched and
still applies to the widened query.

### Test #2 — `test_widened_rows_are_filtered_before_registration_and_scan`

Simulates the finding's leak: the widened candidate list carries an
OTHER-chain row (closest, would win the distance-first price rank) and a
TOWN-SCOPE row, alongside the eligible requested-chain row. Asserts the
only widened hit is the eligible store (102@202), that the leaked rows
supply no price, and that they are never registered in `scope.nearby`.

Pin proof (stash-compare): with only the test file applied and the code fix
stashed, the test FAILS at base `2310ed6` with
`AssertionError: assert [(102, 404)] == [(102, 202)]` — the other-chain
store supplies the price. With the fix applied: 14 passed.

## Luna VERDICT FIX at head `6790b7db` (PR #371)

> service/routers/v2.py:2629 — Municipality widening runs only when the
> radius scan finds NO prices at all. If it finds a price for one product
> but leaves other requested products unpriced, those products never get
> the adjacent-municipality scan and remain missing. Run the widened scan
> for still-unresolved listing IDs, and merge its results with the radius
> results.

## Fix — `service/routers/v2.py` (`_nearby_prices_for_missing`)

The widening path triggered ONLY when the radius scan returned zero prices
(`if not nearest:`). A partially-resolved scan (some products priced, others
unpriced) skipped widening entirely, so the unpriced products stayed missing.

The gate is now per-listing, not per-page:

* `resolved_keys` = the EAN keys the radius scan actually priced.
* `still_missing` = the requested listing IDs whose key is NOT in
  `resolved_keys`.
* The widening (`_municipality_widened_candidates`) runs whenever
  `still_missing` is non-empty — including the fully-resolved-nothing case
  (`still_missing == missing`), so no behaviour is lost.
* The widened `_scan_missing_price_batches` runs for `still_missing` ONLY
  (the radius-resolved listings are not re-queried), and its hits are
  MERGED: `nearest + [widened hits whose key is not already resolved]`.
  Radius hits are kept; the widened scan fills the remaining gaps.
* The in-SQL chain filter added by the previous Luna FIX
  (`$4::text[] IS NULL OR c.code = ANY($4::text[])`, before ORDER BY and
  NEARBY_STORE_CEILING) is untouched and still applies to the widened scan;
  the widened stores are still registered in `scope.nearby` for downstream
  consumers.

Fail-open behaviour is unchanged: absent/unreadable/malformed artifact or
unknown town municipality -> empty widened list -> today's behaviour.

## Tests — `tests/test_osm_wiring_313.py` (+1, hermetic: no DB/sudo/network)

* `test_partial_radius_resolution_widens_unresolved_and_merges` — the
  finding's scenario: the radius store sells listing 101 only; listing 102
  is unpriced at radius. The adjacent-municipality store sells 102. Asserts
  BOTH products are priced in the merged result (radius hit 101@303 kept,
  widened hit 102@202 added), the widening query ran despite the radius
  scan having resolved something, the in-SQL chain filter is present in the
  widened query text, and the widened price scan targeted ONLY the
  unresolved listing id (102), not the resolved 101.

Pin proof (stash-compare): with only the test file applied and the code fix
stashed, the new test FAILS at base `6790b7db` with
`AssertionError: assert {101} == {101, 102} ... Extra items in the right
set: 102` — the test pins the fix. With the fix applied: 13 passed.

Module docstring updated: the old "the widening only runs when the radius
scan resolved nothing" contract pin now reads "the widening runs only for
the products the radius scan left unresolved ... and merges the hits,
keeping the radius results".

## Verification

* `pytest tests/test_osm_wiring_313.py` → `14 passed in 0.30s` (after fix #2).
* Full suite `pytest` → `1 failed, 2401 passed, 386 skipped, 5 warnings in
  87.11s (0:01:27)` (after fix #2). The single failure is the KNOWN PRE-EXISTING
  `tests/test_towns_117_fix.py::test_fixed_csv_is_a_pure_reorder_of_the_original`:
  `AssertionError: live register gained unexpected columns ['non_spatial',
  'status'] beyond the known additive 'non_spatial' (cjena-hr#747 /
  ce32b538); re-evaluate the towns-117 snapshot instead of silently
  tolerating them` — proven pre-existing by stash-compare (identical
  failure at base `6790b7db` with both touched files stashed). Not fixed
  here, per lane scope.
* The 386 skips are the DB-backed tests: agents on this rig have no
  createdb, so they skip with the documented named reason (existing
  behaviour). CI provisions a postgres service container and runs them
  fail-closed (CJENA_REQUIRE_*_DB=1), per .github/workflows/ci.yml.
* Lint/type (project-wide, matching CI): `ruff check` → All checks passed;
  `ruff format --check` → 358 files already formatted; `ty check` → All
  checks passed.