# f8-threshold lane report — issues #147 and #130

Branch `lane/f8-threshold`, base `gh/main` 30ff773. Two commits, one per
issue. No push, no PR (orchestrator runs lane-done).

## Issue #147 — basket recommendation fires on trivial savings

### Bug

`POST /v2/basket/plan/` recommended a two-store visit ("pair") whenever
any two-store combination was cheaper than the best single store, even by
a trivial amount. Live case: Virovitica, saving €0.15
(evidence/basket-endpoint/e2e-probe.txt) — the user is told to drive to a
second store for pocket change.

### Rule as implemented (owner ruling)

Recommend `"pair"` only when the saving is **>= max(€2.00, 5 % of the best
single-store total)**; below that recommend `"single"`. A three-store
visit is evaluated too and recommended only when it beats the best
two-store visit by the same threshold (in completion territory — no single
store can finish the basket — the pair/triple claims are completion
claims, recommended ungated with a coverage caveat, mirroring the
pre-#147 trust semantics).

Implementation in `service/basket_opt.py` (`optimize_basket`):

- New optional kwargs `min_pair_saving_eur` (default
  `DEFAULT_MIN_PAIR_SAVING_EUR = Decimal("2.00")`),
  `min_pair_saving_fraction` (default `DEFAULT_MIN_PAIR_SAVING_FRACTION =
  Decimal("0.05")`), `max_triple_stores` (default
  `TRIPLE_SCAN_MAX_STORES = 80`, bounds the O(S³) scan for public-endpoint
  latency). Validation: finite, non-negative, fraction <= 1; bool/str
  rejected; `max_triple_stores` int >= 1.
- Money math in integer cents; the EUR floor rounds HALF_UP, the percentage
  term rounds CEILING (threshold never looser than stated).
- Threshold gates SAVING claims only (`>=` comparison — the boundary
  clears); a zero saving is never recommended even at threshold 0.
  COMPLETION claims (single is None) are exempt, as before.
- Additive result fields: `three_store` (`ThreeStoreOption` or None),
  `three_store_reason`, `min_saving_required_eur`. The pre-#147 contract
  (`single`, `pair`, `recommendation` in {single, pair, none}, `note`,
  `coverage`, `degraded`) is unchanged; `recommendation` may now also be
  `"three_store"`. New dataclass fields all have defaults — positional
  compatibility preserved.
- The three-store scan deduplicates identical price vectors and reuses the
  pair scan's shared reductions; eligibility is
  `(mask_a & mask_b & mask_c) == 0` (no pair-level prune: two stores may
  miss a shared item the third carries); ties break by scan order
  (deterministic).
- Endpoint `service/routers/v2.py` `basket_plan`: response gains the
  additive keys `three_store` (with `_store_ref` sub-objects, `total`,
  `saving_vs_single`, `improvement_vs_pair`, `trustworthy`,
  `untrustworthy_reason`, `split`), `three_store_reason`,
  `min_saving_required_eur`. Docstrings and the module header updated.

### Test evidence

- `tests/test_basket_threshold.py` (new, 16 tests): the owner rule at both
  terms (€2.00 floor and 5 % percentage term, boundary and one-cent-below
  each), the Virovitica €0.15 shape, threshold-zero restoring old
  semantics, threshold validation, three-store recommended only when it
  beats the pair by the threshold, sub-threshold/zero improvement keeping
  the pair, three-store completion path, scan cap, `max_triple_stores`
  validation.
- `tests/test_basket_opt_vendored.py`: 5 tests updated to the new
  expectations (the €1.00-saving fixture now yields `"single"` with the
  pair still computed and reported); the three-single-item test now
  expects the `"three_store"` completion claim.
- `tests/test_api_basket_plan.py`: endpoint test updated — trivial saving
  yields `"single"`, `min_saving_required_eur == 2.0`, note says "below
  the", pair still present in the body.

Commands and results:

```
uv run pytest tests/ -x -q -k "basket or plan"   -> all passed
uv run pytest -x -q                              -> 519 passed, 1 skipped
uv run ruff format --check . && uv run ruff check .  -> clean
```

Baseline before this lane: 499 passed, 1 skipped; +20 tests from this lane.

### Pending upstream diff (NOT applied here)

`service/basket_opt.py` is VENDORED from the job repo
`bureksirovic-web/cjena-hr`, file `cjena_etl/basket_opt.py`. The local
change is authorized by the lane scope; the upstream mirror is pending:

1. Port the #147 delta (threshold kwargs + validation, `ThreeStoreOption`,
   three-store scan, recommendation gates, additive fields) to
   `cjena_etl/basket_opt.py` in `bureksirovic-web/cjena-hr`.
2. Port `tests/test_basket_threshold.py` and the updated expectations in
   the vendored test file to that repo's test suite.
3. Re-vendor and re-run this repo's suite to confirm parity.

Until then the two copies differ by exactly this delta; the vendored
header (provenance note item 4) records it.

## Issue #130 — GET /v2/stores/ returns 0 stores for unmapped towns

### Bug

`GET /v2/stores/?town=X&radius=Y` returned 0 stores for towns with no
`cjena.store_town` mapping rows (live case: Gornji Bogićevci at 40 km)
because the SQL joined `store_town` FIRST and then radius-filtered: no
mapping rows -> no rows, radius irrelevant.

### Fix

`service/routers/v2.py` `stores_by_town`: when — and only when — the
mapping query yields no rows AND the town has coordinates, fall back to a
purely geospatial query: every store within the requested radius of the
town centre (or `MAX_RADIUS_KM` = 50 km when no radius was requested),
selected via `earth_box`/`earth_distance` around the town lat/lon — the
same GiST-compatible form as the primary query, so
`idx_stores_earth_point` is still usable. Response gains additive keys
`source` ("store_town" | "town_radius") and `radius_applied_km`; existing
keys unchanged.

### Test evidence (offline fixture)

`tests/test_api_basket_plan.py` section 9 (4 tests) via the in-memory
FakePool: unmapped town + radius -> fallback runs, `source ==
"town_radius"`, stores returned; unmapped town without radius -> fallback
bounded by 50 km; mapped town -> no fallback (mapping authoritative);
unmapped town without coordinates -> stays empty (no guessing). The
PostGIS geospatial filtering itself needs the live DB; the live-DB e2e
lives in `tests/test_town_filter.py` (skipped offline).

### Notes for the orchestrator

- #130's fallback also applies to any caller of `GET /v2/stores/`; the
  basket-plan endpoint's store scoping (`town -> store_town`) was NOT
  changed — out of scope for this issue, filed nothing (no new issue
  needed; behaviour unchanged there).
- No push, no PR from this lane.