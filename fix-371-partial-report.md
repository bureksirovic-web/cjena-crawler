# fix-371-partial report — PR #371 Luna FIX lane (bureksirovic-web/necesrazbojnice-crawler)

Branch `lane/rc1-osm-313`, worktree `~/worktrees/cjena-crawler/fix-371-partial`
(detached at base `6790b7db`, pushed to remote `gh` only).

## Luna VERDICT FIX #5 at head `47d613c` (PR #371)

> service/routers/v2.py — Adjacent municipality stores are only scanned when
> the radius scan leaves products unresolved. A product with a radius offer
> keeps that result even if the adjacent store has a lower price, so the
> widened nearby lookup can miss the better nearby price. Scan the merged
> radius and municipality candidates together, then rank them under the
> existing price-selection rules.

### Fix #5 — `service/routers/v2.py` (`_nearby_prices_for_missing`)

The widened scan ran only for still-unresolved listings, so a product that
already carried a radius offer was never compared against adjacent-
municipality prices. Now:

* the widened scan runs for ALL requested listings (`missing`), not just the
  still-unresolved ones;
* the two result sets are MERGED under the EXISTING price-selection rule:
  the #272 rank (distance first, then price, then ids) is extracted as
  `_nearby_row_rank(stores, row)` and used by BOTH the batched scan and the
  merge — per EAN key the better-ranked row wins. No ranking semantics
  change; radius hits are kept unless the widened set ranks better.
* the in-SQL chain filter and the scope.stores/chain_codes pre-registration
  filter (fixes #2/#3 rounds) are retained unchanged.

### Tests #5

* NEW `test_cheaper_adjacent_price_beats_existing_radius_offer`: radius
  store (18 km) sells the EAN at 2.50, adjacent store (5 km) at 1.99; the
  better nearby price is selected under the existing rank rule.
* UPDATED `test_widening_skipped_when_radius_scan_resolved` →
  `test_widening_runs_but_keeps_radius_result_when_no_better_offer`: the
  widening query now runs even when the radius scan resolved everything (to
  compare better prices); with no adjacent store the radius result is kept.
* UPDATED `test_partial_radius_resolution_widens_unresolved_and_merges`: the
  widened price scan now covers ALL missing listings (101 AND 102), the
  radius-resolved 101 re-compared against the widened store.

Pin proof (stash-compare): with only the test file applied and the code fix
stashed, all three FAIL at base `47d613c` — the new test with
`AssertionError: assert [(303, 2.5)] == [(202, 1.99)]` (the radius offer
wins unconditionally — exactly the finding). With the fix applied:
16 passed.

## Luna VERDICT FIX #4 at head `e3fd523` (PR #371)

> service/osm_municipality.py:224 — A valid JSON artifact with a malformed
> assignment row (e.g. `{"assignment":{"store":null}}`) raises
> `AttributeError` at `row.get`; the live lookup does not catch it, so
> nearby requests return 500. Validate the artifact schema or skip invalid
> rows, and add a test for this case.

### Fix #4 — `service/osm_municipality.py`

New private helper `_assignment_rows(art)`: returns the assignment rows as
`(key, row)` pairs, skipping every non-dict row (fail-soft), and treats a
non-dict `assignment` member as empty. All four consumers hardened:

* `adjacent_store_keys` (the live lookup's widening input — the finding's
  line 224) iterates the helper;
* `stores_in_municipality` and `municipality_store_groups` likewise;
* `store_municipality` checks `isinstance(row, dict)` before `row.get`.

A malformed row can no longer raise `AttributeError` (which v2's fail-open
catch does not include) — the nearby request degrades gracefully instead of
500ing; valid rows keep working.

### Test #4 — 3 tests

* `test_malformed_assignment_rows_are_skipped_not_raised`
  (tests/test_osm_municipality_313.py): `null`/string/list rows + a
  non-dict `assignment` member; asserts no raise, valid rows still resolve,
  malformed rows skipped, across all four readers.
* `test_non_dict_assignment_member_is_treated_as_empty` (same file): the
  whole `assignment` member malformed (list/string/int/None) → empty.
* `test_malformed_assignment_row_does_not_500_the_nearby_lookup`
  (tests/test_osm_wiring_313.py): end-to-end through
  `v2._nearby_prices_for_missing` — a `null` assignment row in the artifact;
  asserts no exception, the valid adjacent store still resolves, and the
  malformed row does not leak into the widened candidates.

Pin proof (stash-compare): with only the test files applied and the code
fix stashed, all three FAIL at base `e3fd523` with
`AttributeError: 'NoneType' object has no attribute 'get'` at
`service/osm_municipality.py:226` — exactly the finding. With the fix
applied: 27 passed across the two touched test files.

## Luna VERDICT FIX #3 at head `9629f5a` (PR #371)

> scripts/osm_municipality_assign.py:166 — Adjacency is generated only for
> municipalities that have assigned stores. A town in a municipality with no
> assigned store therefore gets no adjacency entries, so the live lookup
> misses stores in neighboring municipalities. Generate adjacency for all
> municipality polygons, including those without stores.

### Fix #3 — `scripts/osm_municipality_assign.py`

The adjacency was computed only over `present_polys` (municipalities that
stores actually fall into). It now runs over ALL municipality polygons from
the extract (`osm_geo.polygon_adjacency(polygons, ...)`); `polygon_adjacency`
is bbox pre-filtered and scales to the ~556 admin_level=7 polygons, so the
full set is cheap. `present` is kept for the `municipalities_present` count.
A store-less municipality now appears in the artifact's adjacency list, so a
town there resolves neighbouring-municipality store keys through the reader
(`adjacent_store_keys` — store-less neighbours simply contribute no keys).
The reader's docstring design note is updated to the new contract (doc-only).

### Test #3 — `test_adjacency_covers_storeless_municipalities`

Three admin_level=7 polygons: A and B each hold one store; C is
polygon-adjacent to B (shared edge) and has NO store. Asserts the artifact's
adjacency contains the {B, C} pair and that
`osm_municipality.adjacent_store_keys("C", artifact) == {"sA", "sB"}`.

Pin proof (stash-compare): with only the test file applied and the fix
stashed, the test FAILS at base `9629f5a` with
`AssertionError: the store-less municipality must appear in the adjacency
list — assert frozenset({'B', 'C'}) in {frozenset({'A', 'B'})}`. With the
fix applied: 61 passed across the four #313 test files.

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

* `pytest tests/test_osm_wiring_313.py` → `16 passed in 0.30s` (after fix #5;
  prior rounds: `14 passed` after #2, `61 passed` across the four #313 files
  after #3, `27 passed` across the two reader/wiring files after #4).
* Full suite `pytest` → `1 failed, 2406 passed, 386 skipped, 5 warnings in
  84.02s (0:01:24)` (after fix #5). The single failure is the KNOWN PRE-EXISTING
  `tests/test_towns_117_fix.py::test_fixed_csv_is_a_pure_reorder_of_the_original`:
  `AssertionError: live register gained unexpected columns ['non_spatial',
  'status'] beyond the known additive 'non_spatial' (cjena-hr#747 /
  ce32b538); re-evaluate the towns-117 snapshot instead of silently
  tolerating them` — proven pre-existing by stash-compare (identical
  failure at base `e3fd523` with all touched files stashed). Not fixed
  here, per lane scope.
* The 386 skips are the DB-backed tests: agents on this rig have no
  createdb, so they skip with the documented named reason (existing
  behaviour). CI provisions a postgres service container and runs them
  fail-closed (CJENA_REQUIRE_*_DB=1), per .github/workflows/ci.yml.
* Lint/type (project-wide, matching CI): `ruff check` → All checks passed;
  `ruff format --check` → 358 files already formatted; `ty check` → All
  checks passed.