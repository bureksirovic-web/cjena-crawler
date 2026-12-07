# plan-radius-130 — basket/plan radius widening for storeless towns (bureksirovic-web/cjena-hr#130, S2, GOAL F2)

Lane `lane/plan-radius-130`, base `gh/main` 521b32e. Verdict: **DONE** — all checks green, CI awaited via `lane-done --wait`.

## Issue

The stores endpoint part of #130 was fixed by merged PR #181 (`/v2/stores?town=gornji-bogicevci&radius_km=40` now returns stores, `source: "town_radius"`), but `POST /v2/basket/plan/` still answered `recommendation: "none"` / `stores_considered: 0` for a town with no stores of its own. GOAL F2: never an empty page. Live evidence before the fix: gornji-bogicevci has 0 `cjena.store_town` rows, coords 45.25944/17.23611, and 26 geocoded stores within 15 km (Nova Gradiška ~12 km away) — yet the plan returned none.

## Fix (service/routers/v2.py, `basket_plan` handler ONLY)

Function-level split respected: only the `POST /v2/basket/plan/` handler and the two module constants it alone uses (`PLAN_WIDEN_RADIUS_KM = 15.0`, `PLAN_WIDEN_RADIUS_MAX_KM = 30.0`). The store/price list endpoints (rowcap-188 lane), `parse_base_quantity`/`parse_base_unit` (jaja-parse-222 lane), the search code and the #181 stores fallback were not touched (`git diff` hunks: constants block + 4 hunks inside `basket_plan`).

Behaviour, per the issue's proposed fix:

1. **Own stores first.** A town with `cjena.store_town` rows plans exactly as before (#180/#147/#89 logic untouched; responses for such towns gain only the additive keys).
2. **Widen when storeless.** When — and only when — the town's own store list is empty AND the town has coordinates, the handler runs the same `earth_box`/`earth_distance` geospatial query shape as the #181 stores fallback (GiST index on `stores.earth_point`), first within 15 km, then within 30 km if the first ring is empty. The widened set goes through the same #180 nearest-`MAX_PLAN_STORES` (80) cap as any mapped set.
3. **Note field.** The response gains additive keys `store_source` (`"store_town"` | `"town_radius"`), `radius_km` (the widening radius applied; null when the town's own stores were used) and `radius_widened` (true only when the 15 km ring was empty and 30 km was applied). Safe for old frontends.
4. **No regression.** MAX_PLAN_STORES=80 and `stores_considered` (#180) intact; the #181 stores fallback untouched and re-verified live (AC5).
5. **Honest limits kept.** A storeless town without coordinates, or with no stores within 30 km, still answers `"none"` — GOAL F2 is about not hiding reachable stores, not inventing coverage.

## Tests (tests/test_plan_radius_130.py — new, 10 tests)

Offline (FakePool, no DB): 15 km widening produces a real plan; empty 15 km ring → 30 km with `radius_widened: true`; nothing within 30 km → honest `"none"`; storeless town without coords → no widening query; town with own stores → never widens; widened set capped at the 80 nearest (#180 preserved on the widened path).

Live DB (`client`/`dbq` fixtures; `TEST_DB=cjena CJENA_REQUIRE_V2_DB=1`): gornji-bogicevci, arapovac, apsevci (15 km) and begluci (0 within 15 km → widened to 30 km, `radius_widened: true`) all get a real plan. Skips with a measured reason on cjena_api_test, whose slice has no geocoded stores (measured: 0 stores with `earth_point` in cjena_api_test) — the live-DB proof runs against `TEST_DB=cjena`.

**Falsification** (evidence/plan-radius-130/falsification.log): with the v2.py fix stashed, all 10 tests FAIL; with the fix, 10 pass. The tests are not vacuous.

## Acceptance criteria — each with its proving command

All E2E responses were captured against a temporary uvicorn on **:8201** running this worktree's code against the live read-only cjena DB (:8123 systemd-managed server untouched). Full responses: `evidence/plan-radius-130/ac*.log`.

1. **gornji-bogicevci returns a recommendation (not 'none').**
   - `curl -s -X POST http://127.0.0.1:8201/v2/basket/plan/ -d '{"town":"gornji-bogicevci","items":[{"ean":"3850102127252","qty":1}]}'` → `recommendation: "single"`, `stores_considered: 26`, `store_source: "town_radius"`, `radius_km: 15.0` — cheapest Boso, Nova Gradiška, €0.39 (evidence/plan-radius-130/ac1-gornji-bogicevci.log).
   - Test: `TEST_DB=cjena CJENA_REQUIRE_V2_DB=1 uv run --frozen pytest tests/test_plan_radius_130.py::test_live_storeless_town_gets_plan -q` → PASSED for all four storeless towns.
2. **Two other storeless towns get a plan.**
   - arapovac → `recommendation: "single"`, 7 stores, 15 km, €1.15 (ac2-arapovac.log); apsevci → `"single"`, 10 stores, 15 km, €2.92 (ac2-apsevci.log); begluci → `"single"`, 4 stores, **30 km widened** (ac2-begluci-widened.log).
3. **The response indicates when the radius was widened.**
   - begluci response: `"radius_widened": true, "radius_km": 30.0` (ac2-begluci-widened.log); gornji-bogicevci: `"radius_widened": false, "radius_km": 15.0` (ac1). Test: `test_storeless_town_widens_to_30km_and_notes_it` PASSED.
4. **No regression: Virovitica and Zagreb plans still work.**
   - virovitica → `"single"`, `stores_considered: 31`, `store_source: "store_town"`, `radius_km: null` (ac4-virovitica.log); zagreb → `"single"`, `stores_considered: 80` (the #180 cap), `store_source: "store_town"` (ac4-zagreb.log). Offline guards: `test_town_with_own_stores_never_widens`, `test_widened_set_is_capped_at_80_nearest` PASSED; the pre-existing 50 tests in test_api_basket_plan.py / test_basket_plan_async_180.py / test_basket_threshold.py pass unmodified.
5. **#180/#181 behaviour intact.**
   - `stores_considered` present and capped at 80 for Zagreb (ac4-zagreb.log); `test_widened_set_is_capped_at_80_nearest` proves the cap applies to the widened set too.
   - #181 stores endpoint re-verified live: `curl "http://127.0.0.1:8201/v2/stores/?town=gornji-bogicevci&radius_km=40"` → `count: 132, source: "town_radius", radius_applied_km: 40.0` (ac5-stores-endpoint-181-intact.log); `tests/test_stores_radius_181.py` passes in the full suite.
6. **Full project checks green** — evidence/plan-radius-130/checks.log:
   - `uv run --frozen ruff check` → All checks passed! (exit 0)
   - `uv run --frozen ruff format --check .` → 117 files already formatted
   - `uv run --frozen ty check` → All checks passed! (exit 0)
   - `uv run --frozen pytest -q -o addopts=` → **628 passed, 5 skipped** in 59.60s (full-suite.log)
   - `TEST_DB=cjena CJENA_REQUIRE_V2_DB=1 uv run --frozen pytest tests/test_plan_radius_130.py -q` → **10 passed** (live-tests.log)

## Notes

- The known #193 race (cjena_rw auth failure under concurrent lanes) did not occur in any run from this lane; no retries were needed.
- DB facts (read-only): evidence/plan-radius-130/db-facts.log — gornji-bogicevci 0 mapping rows / 26 geocoded stores ≤15 km; begluci 0 ≤15 km / 4 ≤30 km; all four towns have coords.
- Probe server: `evidence/plan-radius-130/probe_app.py` (run with `V2_DB_DSN` pointing at the live cjena DB on a free port; :8123 never touched). Stopped after evidence capture.
- Rollback: `git revert` of the single commit on this lane branch restores the pre-#130-plan behaviour; no DB schema or state changed.

## Files changed (lane ownership)

- `service/routers/v2.py` — `basket_plan` handler + its two constants only.
- `tests/test_plan_radius_130.py` — new test file (owned glob `tests/test_plan_radius*.py`).
- `plan-radius-130-report.md`, `evidence/plan-radius-130/*` — this report and evidence.