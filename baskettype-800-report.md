# baskettype-800 report — basket rows carry store_type (API side)

Issue: bureksirovic-web/cjena-hr#800 (S3). Lane: baskettype-800, branch
lane/baskettype-800, repo bureksirovic-web/cjena-crawler.

## What was wrong

GET /v2/basket ranking rows and POST /v2/basket/plan single/pair/three_store
objects omitted `store_type`, so the F7 petrol-station filter could not
distinguish store types. The GET /v2/basket `stores` rows already carried it
(cjena-hr#562), but the `ranking` rows (and `cheapest`, which is
`ranking[0]`) did not, and the plan's store objects never did.

## Fix (service/routers/v2.py only, additive)

1. `basket()`: `ranking` rows now include `"store_type": s["store_type"]`
   (the value already selected via the `public.stores` join).
2. `_radius_widen_stores()` (GET /basket storeless-town fallback): SELECT
   adds `s.type AS store_type`. (Its other caller, search scoping at :1445,
   reads only `store_id` — additive, safe.)
3. `basket_plan()` main store query: SELECT adds `s.type AS store_type`.
4. `basket_plan()` inline radius fallback query: SELECT adds
   `s.type AS store_type`.
5. `_store_ref()`: every plan store object (single, pair.store_a/store_b,
   three_store.store_a/b/c) now carries `"store_type": meta.get("store_type")`
   — `.get` keeps offline test doubles that predate the column honest
   (null, never invented), same convention as #562.

No web rendering, no F7 filter, no files outside the lane globs touched.

## Test

New: tests/test_basket_store_type_800.py — 5 tests on a per-run scratch DB
(tests/_db_provision.py, CJENA_REQUIRE_DB=1; never the live cjena DB):

- GET /v2/basket: every store row carries a non-null store_type equal to the
  seeded public.stores.type; ranking rows and `cheapest` carry it too.
- POST /v2/basket/plan: single, pair (store_a+store_b) and three_store
  (store_a/b/c) objects carry the seeded non-null store_type.

Result: `5 passed in 2.33s` (uv run --frozen pytest
tests/test_basket_store_type_800.py, CJENA_REQUIRE_DB=1).

## Regression surface (measured, fixed in-branch)

The additive `store_type` key broke three pre-existing offline tests that pin
the EXACT response shape. Per review-60 (S2), these are fixed IN-BRANCH (not a
separate PR); the lane-owners glob was extended to own the three test files
(accepted pattern — fresh-763 b647190):

- `tests/test_nullprice609.py::test_null_eff_price_basket_row_does_not_500` —
  expected ranking dict gained `"store_type": None`.
- `tests/test_basket_price_index_36.py::TestBasketEndpointShapeUnchanged::test_shape_and_cheapest_price_selected_end_to_end` —
  expected ranking dict gained `"store_type": None`.
- `tests/test_plan_cap_complete_247.py::test_within_cap_response_matches_pre_fix_golden` —
  the golden JSON (pre-#800 capture, left untouched as evidence) is normalized
  in-test: each plan store ref gains `"store_type": None` before compare.

All three fake rows predate the column and honestly yield `null` ("unknown
type", the #562 contract) — no invented value.

Re-run of the full offline basket test group: `91 passed, 1 warning`. Green.

Follow-up issue bureksirovic-web/cjena-crawler#145 is therefore SUPERSEDED by
this in-branch fix and closed.

## Rollback

Revert the v2.py commit (single file, additive SELECT columns + two dict
keys); no migration, no data change.