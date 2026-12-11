# fix-371-partial report — PR #371 Luna FIX lane (bureksirovic-web/necesrazbojnice-crawler)

Branch `lane/rc1-osm-313`, worktree `~/worktrees/cjena-crawler/fix-371-partial`
(detached at base `6790b7db`, pushed to remote `gh` only).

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

* `pytest tests/test_osm_wiring_313.py` → `13 passed in 0.45s`.
* Full suite `pytest` → `1 failed, 2400 passed, 386 skipped, 5 warnings in
  99.69s (0:01:39)`. The single failure is the KNOWN PRE-EXISTING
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