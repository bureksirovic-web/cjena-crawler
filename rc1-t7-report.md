# RC1-T7 report — lists per-EAN nearby fallback (cjena-crawler#275)

Branch: `lane/rc1-t7` (based on main 218d9b4, which includes merged #272).
Ticket spec: issue #275 body; Astra amendment B5 overrides Fable text.

## What changed

`service/basket_lines.py`:
- `_ean_line_prices` now also returns the line's EAN → chain_product id
  list (`listings`), so the caller can run the nearby fallback without
  re-querying the catalog. Signature: `(out, product_found, listings)`.
- New `_nearby_line_prices(town_slug, stores, listings_by_ean, today)`:
  builds `v2._TownOfferScope` (town with mapping, the list's own stores as
  scope stores, no chain filter) and calls
  `v2._nearby_prices_for_missing` with an empty `latest` list — every EAN
  in the input was already resolved as having no in-scope price. Maps each
  resolved EAN to `{eff_price, chain, store_code, town_name, distance_km}`
  using the nearby-store row (or the scope store row as fallback).
- `basket_lines_response`: after the EAN tasks, EAN lines whose every store
  cell is unresolved (and whose EAN is known) are collected into
  `unresolved_listings`; one batched `_nearby_line_prices` call resolves
  them. Serialization at the former ~931 loop emits, per unresolved EAN
  line payload, a separate `nearby` object:
  `{chain, store_code, town_name, distance_km, price, offer_scope: "nearby"}`
  where `price` = nearest offer eff × line qty (same quantization as every
  priced cell). The store set, `missing`, totals, ranking and `unknown_eans`
  are unchanged (Astra B5: nearby stores are NOT added to the store set).
- The `rule` string gained one sentence describing the fallback (additive;
  contract regeneration is RC1-T3's job).

## Design decisions (B5 override)

- The `nearby` object is per LINE payload (same line, same store row), not a
  new store entry: `stores` array, per-store totals, `ranking`, `split` all
  see exactly the same store set as before. An unresolved EAN line that has
  a nearby offer still shows `missing: true` (B5: the store set and totals
  stay unchanged; F7 ranking untouched).
- Radius and candidate scan are the shared v2 machinery: NEARBY_OFFER_RADIUS_M
  (20 km), 200-store ceiling, distance-ordered batch scan (#272).

## Tests (written first, red → green)

`tests/test_basket_lines.py`, new section "Per-EAN nearby fallback
(cjena-crawler#275, RC1-T7; Astra B5)":
- Fixture `offers_db` reused from `tests/test_town_offers_264.py` via import
  (ticket requirement); local `offers_api` client built on it.
- `test_drenje_oil_line_carries_separate_nearby_object`: Drenje list with
  OIL → store set stays `["drenje"]`; the line's `nearby` object equals
  `{chain: "boso", store_code: "punitovci", town_name: "Punitovci",
  distance_km ≈ 4.45, price: 1.99, offer_scope: "nearby"}`; totals/ranking
  unchanged. (Ticket fixture assertion: Drenje OIL → Punitovci 1.99.)
- `test_nearby_price_scales_with_the_line_qty`: qty 2 → 3.98.
- `test_valpovo_paprika_line_is_resolved_in_scope_and_gets_no_nearby`:
  Valpovo list PAPRIKA → Ladimirevci total 7.99 (already asserted in
  test_town_offers_264.py), no `nearby` key on any line.
- `test_unresolved_ean_without_nearby_offer_stays_null`: FAR_ONLY (~38 km)
  → missing, no `nearby` key.
- `test_resolved_and_unknown_ean_lines_never_get_nearby`: query lines and
  resolved/unknown EAN lines carry no `nearby`.

Red state before the change: the two feature tests failed with
`KeyError: 'nearby'`; after the change all pass.

## Prove commands and results

- `uv run pytest tests/test_basket_lines.py tests/test_town_offers_264.py -q`
  → 88 passed (baseline was 83; +5 new tests).
- `uv run ruff check` / `uv run ruff format --check` on owned files → clean.
- `uv run ty check` → All checks passed.
- Full suite (`uv run pytest -q`): 2665 passed, 9 skipped, **16 failed** — all
  16 PRE-EXISTING and environmental (proven identical on clean baseline:
  `git stash` + `uv run pytest --lf` fails the same 16 without my change).
  None touch basket_lines code paths. Named as skipped step per lead
  instruction; same ruling as rc1-t1 ("no DB repair this round",
  rc1-t1-report.md). Quotes:
  - `AssertionError: 'sabun' returned no products` (test_search_trgm.py:87)
  - `assert not search.json().get("degraded")` → True (test_v2_staples.py:53)
  - `AssertionError: live register gained unexpected columns
    ['non_spatial', 'status'] beyond the known additive 'non_spatial'`
    (test_towns_117_fix.py:142 — cjena-hr register drift, not fixable in
    this repo's owned globs)
  - `Search index idx_chain_products_category_trgm is missing or invalid`
    warning (service/main.py:331; repair path:
    service/db/migrations/889_search_category_trgm.sql + aggregation
    repopulation, owned by another lane/job dir)

## Skipped step (environmental, named per lead instruction)

The full-suite gate cannot go green on this rig because the seeded
`cjena_api_test` DB is stale (missing search demo data / aggregations and a
stale towns register). Proven pre-existing via stash-compare: the same 16
tests fail on clean baseline 218d9b4 without my change. GitHub CI (fresh
postgres service container + fresh schema) is the merge gate and is green
for every sibling RC1/RC2/RC7 PR in the same window (#351, #355, #356,
#357, #358 — verified via `gh pr checks`). Repair path identified by
rc1-t1: apply 889_search_category_trgm.sql + repopulate aggregations
(fold_seed.py / importer); that work belongs to the job dir, not this
ticket's owned globs.

## Environment notes

- Staging DB cjena@127.0.0.1:5432 (role cjena_ro) was NOT touched; tests use
  throwaway scratch DBs provisioned by tests/_db_provision.py via
  `sudo -u postgres` (local PostgreSQL 18.6 available).
- No environmental skips encountered in the prove command.

## Owned files (commit scope)

- service/basket_lines.py
- tests/test_basket_lines.py
- rc1-t7-report.md (this file)
- evidence/rc1-t7/* (test output captures)