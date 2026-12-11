# drain-trip-model report — concrete response models for /basket/compare-trip

Lane: `lane/drain-trip-model` (worktree `/home/tomi/worktrees/cjena-crawler/drain-trip-model`),
based on crawler main `771baad`. Remote for pushes: `gh` =
bureksirovic-web/necesrazbojnice-crawler (never origin — stale mirror).

## The finding (Luna, cjena-hr PR #1522, finding 2 / VERDICT: BLOCK)

`web/lib/api-schema.ts: basket_compare_trip_v2_basket_compare_trip_get` — the
generated response type is only `{ [key: string]: unknown }`, so hr clients
cannot type-check the trip comparison totals, missing items, travel cost, or
savings. Required fix: "Add response models in the crawler and regenerate the
schema so these user-facing price and savings fields have concrete types."

Root cause on the crawler side: `GET /v2/basket/compare-trip`
(`service/routers/v2.py`) had NO `response_model`; its return annotation was
`dict[str, Any]`, so FastAPI published a bare object schema.

## What was inspected (actual response shape, not guessed)

- `service/routers/v2.py` `basket_compare_trip()` (~line 5498 pre-change) and
  its helpers `_compare_trip_cap_stores`, `_store_ref`, `_missing_items`,
  `_town_coverage`.
- `service/compare_trip.py` — pure arithmetic: `road_km` (×1.3 factor),
  `travel_km` (×2 round trip), `travel_cost` (EUR cents), `net_saving`
  (local − city − travel, None never fabricated), `town_centroid`,
  `items_missing`, `haversine_km`, `quant_km`.
- `service/basket_opt.py` `optimize_basket` result types (`SingleOption`,
  `PairOption`, `PairSplitLine`, `single_reason`/`pair_reason: str | None`).

Actual top-level keys returned: `local_town`, `local`, `options`,
`excluded_towns_without_coords`, `unknown_eans`, `radius_km`, `km_cost`,
`round_trip`, `coverage`, `rule`. Per option: `town`, `straight_km`, `road_km`,
`travel_km`, `travel_cost`, `single`, `single_reason`, `pair`, `pair_reason`,
`best_total`, `net_saving`, `missing_items`, `coverage`. Store refs:
`store_id`, `store_code`, `address`, `chain`, `chain_name`, `store_type`
(+ `total` on single options). Pair splits: `ean`, `store_id`, `store_name`,
`unit_price`, `qty`, `line_total`. Missing items: `ean`, `name` (nullable).
All EUR/km values are `_f()`-converted floats; None stays None everywhere.

## Change

`service/routers/v2.py` — 13 inline Pydantic models (matching the file's
existing `OfferLocation`-style), inserted before the route:

`CompareTripStoreRef`, `CompareTripSingleStore`, `CompareTripMissingItem`,
`CompareTripTownCoverage`, `CompareTripSplitLine`, `CompareTripPair`,
`CompareTripLocalTown` (`store_source` is `Literal["store_town", "town_radius"]`),
`CompareTripLocalOption`, `CompareTripOptionTown`, `CompareTripOption`,
`CompareTripExcludedTown`, `CompareTripSummaryCoverage`, `CompareTripResponse`.

The route now carries `response_model=CompareTripResponse`. No other file, no
logic change, no endpoint behaviour change (read-only route, same dict).

## Tests (fail-before / pass-after)

`tests/test_api_compare_trip.py` — 3 new tests appended (existing 24 untouched):

1. `test_compare_trip_openapi_has_concrete_response_schema` — the 200 response
   must be a `$ref` to a component declaring every top-level field.
2. `test_compare_trip_openapi_user_facing_fields_are_concrete` — `net_saving`,
   `best_total`, `travel_cost` resolve to `number` (nullable); `missing_items`
   items carry `ean` + `name`; `single` carries `total`.
3. `test_compare_trip_response_payload_round_trips_through_model` — the REAL
   FakePool-driven payload (rich scenario: local single, pair-only option,
   single option, excluded coordinate-less town; degraded scenario: unknown
   EAN, local single None, missing items) validates against
   `CompareTripResponse` and `model_dump() == response JSON` (nothing dropped,
   nothing invented).

Fail-before proven on base `771baad` (new tests appended, no model yet):

    3 failed, 24 passed   (the 3 new tests fail; all 24 existing pass)

Pass-after:

    uv run pytest tests/test_api_compare_trip.py -q  →  27 passed
    broader surface (test_v2_public, test_api_public_security,
      test_outward_names_rename, test_v2_staples, test_town_offers_264,
      test_compare_trip)                        →  109 passed

Checks: `uv run ruff check` green; `uv run ruff format --check` green (diff is
additions-only, 484 insertions); `uv run ty check` → "All checks passed!"
(the repo's typecheck; CI runs ruff + ruff format --check + ty + pytest).

## OpenAPI verification (task item 4)

Before (base commit, dumped via `service.main:app`):

    evidence/drain-trip-model/openapi-200-schema-before.txt

    "schema": { "type": "object", "additionalProperties": true,
                "title": "Response Basket Compare Trip V2 Basket Compare Trip Get" }

That is exactly the `{ [key: string]: unknown }` Luna flagged.

After (this branch):

    evidence/drain-trip-model/openapi-200-schema-after.txt

    "schema": { "$ref": "#/components/schemas/CompareTripResponse" }

with 13 `CompareTrip*` components, all carrying concrete properties, e.g.:

    net_saving:  anyOf[number, null]  (+ description: local − city − travel_cost)
    best_total:  anyOf[number, null]
    travel_cost: number
    missing item: { ean: string, name: string|null }
    single store: { store_id, store_code, address, chain, chain_name,
                    store_type, total: number }

All 13 components asserted to have non-empty `properties` (script output in the
lane log; assertion `OK: all CompareTrip* components carry concrete
properties`).

## Constraints honoured

- Only owned files committed: `service/routers/v2.py`,
  `tests/test_api_compare_trip.py`, `evidence/drain-trip-model/*`,
  `drain-trip-model-report.md` (matches `.git/lane-owners`).
- Did NOT touch `basket_opt.py`, `CHANGELOG.md`, prod config, or the OSM files
  (open PR #371 territory). `service/compare_trip.py` needed no change.
- No production access (:8126/:8130, /etc/cjena, cjena-*-prod untouched); no
  ports touched; staging DB untouched (fixture tests use an in-memory
  FakePool; the realdb test file was not modified).
- No Croatian UI text; no .pnpm-store.
- gh writes only bureksirovic-web/*; never pushed to origin.

## Full-suite run (bonus check)

`uv run pytest -q` on this branch: **1 failed, 2822 passed, 5 skipped**
(32:11). The single failure, `tests/test_towns_117_fix.py::test_fixed_csv_is_a_pure_reorder_of_the_original`,
is PRE-EXISTING on base `771baad` (verified by running it in a throwaway
worktree of the base commit — same failure): the live cjena-hr towns
register gained a `status` column beyond the known additive `non_spatial`
(cjena-hr#747 / ce32b538), a data-drift signal unrelated to this diff.
Filed as a finding for the orchestrator; not fixed here (test file is owned
globally by tests/* but the fix needs a re-evaluated towns-117 snapshot).

## Blockers

None for this PR. (No DB-backed verification run: local rig has no cjena
test DB by default — the fixture FakePool path is the repo's documented
deterministic standard for this endpoint; CI runs the DB-backed suite.)