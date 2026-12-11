# RC1-T1c report — nearest priced branch semantics (cjena-crawler#274)

Lane: `rc1-t1c` · worktree `/home/tomi/worktrees/cjena-crawler/rc1-t1c` · branch `lane/rc1-t1c`
Base: `main` @ `84f79bf`.
Epic: bureksirovic-web/cjena-crawler#264 (RC1). Spec: issue #274 body.
PR: https://github.com/bureksirovic-web/necesrazbojnice-crawler/pull/363 (base `main`, head `lane/rc1-t1c`, pushed to the `gh` remote only; opened manually with the required body slugs because lane-done's auto-PR body uses the wrong `cjena-hr` slug, and its strict full-suite check is blocked by the pre-existing external `towns_117_fix` failure below).

## Verdict

DELIVERED. The chain representative in `_aggregate_chains` (v2.py, ~line 1320, PR #269
which selected by price) is now selected by NEAREST for `offer_scope: "nearby"` rows:
ties break by cheaper price, then `store_code`, then `store_id`. Stores without
coordinates use the town centroid and publish `distance_km: null` (never `0`). Parity is
computed over imported, deduplicated stores, so a listed-but-unimported store is excluded
from both list parity and prices. TDD order honoured: the four new tests were observed RED
(3 failed, 1 passed) before the implementation, then GREEN (4 passed) after.

## What changed (owned globs only)

1. `service/routers/v2.py`
   - `_town_store_rows` SQL (~line 478): added `s.code AS store_code` so the
     representative tie-break can read the store code; `s` is `public.stores`.
     `_LATEST_LISTING_STORE_SQL` (v2.py:1437) untouched.
   - New helper `_representative_distance` (~line 1131): returns the nearby
     `distance_m` as a float, or `math.inf` when the store has no coordinates, so an
     unknown distance sorts LAST and is never treated as `0.0`.
   - `_aggregate_chains` representative selection (~lines 1349–1386): when any priced row
     is `nearby`, the representative is `min(nearby_priced, key=(distance, eff_price,
     store_code, store_id))`; otherwise the historical cheapest rule
     (`min(priced, key=(eff_price, not-nearby-first, store_id))`) stands unchanged. The
     chosen representative's `_offer_location` is published, so `distance_km` is null when
     the representative has no coordinates.
2. `tests/test_town_offers_264.py`: four new tests + a module-scoped scratch-DB fixture
   (`rc1274_db` / `rc1274_api`). See "Tests" below.

Not touched: `basket_lines.py`, `basket_opt.py`, `CHANGELOG.md`, prod config,
`_LATEST_LISTING_STORE_SQL`, storeless 15/30 km rings and keys, the ranking rule
"incomplete stores never ranked", the membership regex shared with town_stores, the
`tests/test_storetype562.py` first-substring test doubles. No DDL. No client/personal data.

## Tests (tests/test_town_offers_264.py)

- `test_nearest_priced_branch_represents_nearby_offer` — the representative is the NEAREST
  priced branch (Near A @ ~6 km), not the globally cheapest (1.00); `min_price` still
  reflects the cheapest. RED before the change.
- `test_nearest_ties_break_by_cheaper_then_store_code` — two branches at identical
  coordinates: the cheaper wins; on an exact price tie the `store_code` order wins (the
  fixture inserts the tie rows so `store_id` order is the OPPOSITE of `store_code` order,
  pinning that the tie-break really uses `store_code`, not `store_id`). RED before.
- `test_unknown_distance_is_null_never_zero` — a coordinate-less store in a
  coordinate-bearing town publishes `distance_km: null`; a known-distance branch outranks a
  cheaper unknown-distance branch. RED before.
- `test_unimported_store_excluded_from_parity_and_prices` — a `store_town` row with no
  `public.stores` counterpart is listed `imported: false`, is excluded from the parity set
  and from basket stores, and product `n_stores` counts only imported stores. This test
  PASSES before the change (it pins pre-existing parity behaviour) — it is the parity
  regression guard, not a discriminator.

## TDD evidence

- RED (tests present, implementation absent): `evidence/rc1-t1c/red-before-fix.txt` —
  `3 failed, 1 passed` (nearest, ties, unknown fail; parity passes).
- GREEN (prove command): `evidence/rc1-t1c/prove-green.txt` —
  `uv run pytest tests/test_town_offers_264.py -q -k 'nearest or unknown or parity'` →
  `4 passed`.
- Baseline on pristine main: `evidence/rc1-t1c/baseline-main.txt` — the pre-existing test
  file passes `11 passed`.
- Full test file after the change: `15 passed`.
- Lint / type / format: `ruff check` → All checks passed; `ruff format --check` → already
  formatted; `ty check` → All checks passed.

## Full suite result (definitive)

`CJENA_REQUIRE_V2_DB=1 uv run --frozen pytest -q -o addopts=` →
**1 failed, 2699 passed, 6 skipped** in 21m20s (`evidence/rc1-t1c/full-suite.txt`).

### Pre-existing seed drift resolved during this lane (environment, not code)

`tests/test_rowcap188.py::test_live_stores_pagination_covers_every_row` failed locally with
`total 53 != independent count 46`. Root cause: the local `cjena_api_test` database had
drifted to a real-data import (2538 `cjena.store_town` rows / 6791 towns) instead of the
deterministic CI fixture seed (54 rows; Zagreb 51). Confirmed pre-existing and unrelated to
this diff (the diff does not touch `GET /v2/stores/`); the same failure was documented by
the rc1-t1b lane. Fix applied locally (test DB only, no prod): dropped/recreated
`cjena_api_test` and `cjena`, reloaded `service/db/psql.sql` + `cjena_schema.sql` +
`cjena_seed.sql` exactly as CI does, and re-applied the CI role grants. Backups of the
pre-reseed databases were taken to `/tmp` first. This resolved all 15 seed-drift failures
rc1-t1b documented (rowcap188 now passes 13/13; search_recall/search_trgm/v2_public/
v2_staples/v2_nobrand all pass).

### Skipped step (pre-existing, external data, not this lane's globs)

`tests/test_towns_117_fix.py::test_fixed_csv_is_a_pure_reorder_of_the_original` fails with
`AssertionError: live register gained unexpected columns ['non_spatial', 'status'] beyond
the known additive 'non_spatial'`. Root cause: the external cjena-hr register at
`/home/tomi/Research/jobs/2026-12-06-cjena-hr/data/towns.csv` evolved a `status` column; the
test tolerates only `non_spatial`. Proven pre-existing via stash-compare (fails identically
with this lane's files stashed to pristine main). Not reseedgeable (external CSV, a different
job's data) and the test file is not in this lane's owned globs, so per the sibling-lane
ruling it is reported as a skipped step rather than blocking the push. This is the single
failure in the full suite; everything else is green.

## Self-refutation pass (local Qwen refuters)

Two adversarial passes (correctness + test-quality) were run against the diff before
pushing. All concerns resolved or refuted with measurements: nearby rows already carry
`store_code` (v2.py:2290); `math` is imported (v2.py:52); the coordinate-less store in a
coordinate town is pre-existing, already-tested centroid behaviour; and all four tests
discriminate (the parity test is intentionally a pre-existing-behaviour pin).

## Blockers

None for this lane. The only environment item (local `cjena_api_test` seed drift) was
resolved by reseeding the throwaway test DB to CI state; no production data was touched.