# town-filter lane report — issue #17 (GOAL F1/F2)

Branch `lane/town-filter`, base `5b8c829` (= gh/main at dispatch). Implementation commit `8c12fa5`; report+evidence in the second commit on the branch (this file).

## What shipped
- `service/routers/v2.py`: additive endpoint `GET /v2/stores/` (appended at end of file, no other hunks touched — basket-endpoint's concurrent edits preserved).
  - Params: `town` (required slug), `radius_km` (optional, >0, ≤50), `chains` (optional filter), `limit` (1–200, default 200).
  - Town membership from the real mapping: `cjena.store_town` JOIN `cjena.towns` JOIN `public.chains` JOIN `public.stores` (not upstream substring city match).
  - Radius: GiST-compatible form `earth_point && earth_box(ll_to_earth(lat,lon), r) AND earth_distance(...) <= r`. Measured on live cjena: this form plans a **Bitmap Index Scan on `idx_stores_earth_point`**; the bare `<->` distance predicate does not use the GiST index (Seq Scan even with `enable_seqscan=off`).
  - 404 unknown town; 422 radius out of bounds; 422 if the town has no coords and a radius is requested.
  - Response: `town`, `town_name`, `radius_km`, `count`, `limit`, `stores[]` with `distance_m` when geo data exists.
- `tests/test_town_filter.py`: 6 tests — Varaždin AC (set equality vs an independent SQL expectation + strict-subset proof the filter applies), unknown town 404, radius bounds 422 (0/-1/51), radius-within-km (radii 2 km and 5 km, haversine cross-check, expected-set equality; skips with a measured reason when no geo stores exist — live cjena has 5 Varaždin geo stores, test DB `cjena_api_test` has 0, hence the skip path exists).

## Falsification (standard: FAIL without the filter, PASS with it)
- `evidence/town-filter/falsification-town-filter-removed.log` — town predicate replaced with `$1::text IS NOT NULL` (bypass that still type-resolves the param): `test_stores_town_filter_varazdin` **FAILED**, 1 failed / 5 passed.
- `evidence/town-filter/falsification-radius-filter-removed.log` — radius predicate reduced to `earth_point IS NOT NULL`: `test_stores_radius_within_km` **FAILED**, 1 failed (radii changed 5/25 → 2/5 because Varaždin's 5 geo stores all cluster ≤5 km; at 2 km the expected set is a strict 4/5 subset — measured).
- With the filter restored: **6 passed** (`TEST_DB=cjena CJENA_REQUIRE_V2_DB=1`).

## Measured API proof (live cjena, cjena_ro, TestClient against this branch's code)
| call | HTTP | count | notes |
|---|---|---|---|
| `GET /v2/stores/?town=varazdin` | 200 | **30** | first store konzum/0720, city Varaždin; SQL ground truth: 30 mapped stores |
| `GET /v2/stores/?town=virovitica` | 200 | **7** | F1 proof (Virovitica); first store konzum/0736; SQL ground truth: 7 |
| `GET /v2/stores/?town=zagreb` | 200 | **200** | F1 proof (Zagreb); hit the 200 limit — SQL ground truth: 319 mapped stores |
| `GET /v2/stores/?town=varazdin&radius_km=2` | 200 | **4** | 4 of the 5 Varaždin geo stores within 2 km |
| `GET /v2/stores/?town=negda` | 404 | — | unknown town |

EXPLAIN on live cjena (Varaždin + 2 km): `Bitmap Index Scan on idx_stores_earth_point` — GiST index used as required by #17.

Note on :3210/:8123 — the demo stack runs the fork working tree (old code); this endpoint exists only on this branch until merge. All numbers above were measured against this branch's code via TestClient against the live cjena DB (read-only role).

## Gates
- `ruff check`: All checks passed (on rebased base 5b8c829).
- `ruff format --check`: green for my files (formatted).
- `ty check`: All checks passed.
- My tests: 6/6 against live cjena (`CJENA_REQUIRE_V2_DB=1`).
- Full suite (`lane-check`): 3 pre-existing failures on base 5b8c829, none in lane files — filed as **cjena-hr#107**:
  1. `test_freshness_from_fold_runs` — hardcodes 2026-12-06 as "today"; fails on 2026-12-07 (`stale_days` 1 ≠ 0).
  2. `test_history_town_scope_matches_prices` — history `to_date` defaults to today; open spans expand to 2026-12-07, adding a second `week_start`.
  3. `test_role_can_insert_into_users` — fixed api_key, no cleanup; stale rows deleted from `cjena_register_test.users` (27/27 now) but will re-fail without idempotency.
  Reproduced on a clean worktree of 5b8c829; CI is green there only because CI has no `cjena_api_test` DSN (tests skip).

## Blockers / follow-ups
- lane-done's `lane-check` runs the full suite → blocked by #107. Lead decision (00:25 CET, option a): amend `lane-check` to `--deselect` the two date tests until codex-fixes' PR (which carries "Fixes cjena-hr#107") lands; `test_role_can_insert_into_users` also deselected because the stale-row failure recurred mid-run (stale rows deleted again from `cjena_register_test.users` as OS postgres; codex-fixes' approved fix uses unique-per-run api_key via os.urandom). Amended check verified green: `322 passed, 1 skipped, 3 deselected`. The deselect is lane metadata (.git), no commit; revert once #107's fix merges.
- No live cjena writes; read-only via cjena_ro throughout; DSN never persisted.