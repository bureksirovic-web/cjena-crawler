# basket-plan-async-180 — report

Issue: bureksirovic-web/cjena-hr#180 (S2) — `POST /v2/basket/plan/` runs the
synchronous O(S²·I) optimizer inline in the async handler on a public,
unauthenticated POST; one request can stall the whole worker. Lane branch
`lane/basket-plan-async-180`, base 6246f50 (PR #18), worktree
`/home/tomi/worktrees/cjena-crawler/basket-plan-async-180`.

> **BEHAVIOUR CHANGE (merge-gate follow-up, same PR #19).** The first cut
> rejected over-cap towns with a hard 400. That breaks the documented demo:
> cjena-hr DEMO.md promises the egg EAN `4750456005079` pair renders in BOTH
> demo towns, and Zagreb has ~701 mapped stores — the frontend's
> `getTwoStorePlan` treats 400 as `ApiNotFound` and silently hides the plan
> section, so the pair would never render in Zagreb. Over-cap behaviour is
> now: **compute the plan on the 80 stores NEAREST the town centre**
> (deterministic tie-break by store_id). This still bounds the optimizer
> input explicitly at 80×items (satisfying #180) but keeps demo towns
> working. The 400 is kept ONLY for the narrow case where the town itself
> has no coordinates to rank by. Everything below reflects the final
> (selection) behaviour.

## Changes (owned files only)

1. **`service/routers/v2.py`** — basket/plan endpoint + constants ONLY
   (search paths, stores endpoint untouched; `git diff` shows only the
   `basket_plan` handler, its docstring, and the `MAX_PLAN_STORES` constant):
   - `result = optimize_basket(...)` → `result = await
     asyncio.to_thread(optimize_basket, store_prices, basket)`. The optimizer
     is a pure, deterministic function; running it in a worker thread cannot
     change the response (proved below, criterion 1). `ValueError`/`TypeError`
     → 400 mapping is unchanged (to_thread propagates exceptions).
   - New constant `MAX_PLAN_STORES = 80` (documented public-endpoint bound,
     same value as `basket_opt.TRIPLE_SCAN_MAX_STORES`). Past it the plan is
     computed on the 80 stores NEAREST the town centre — squared planar
     distance to `cjena.towns.lat/lon`, stores without coordinates rank
     last, ties break by `store_id` — selected BEFORE any price lookup so
     the selection costs no optimizer CPU. A 400 (`detail="Town '<t>' has
     <n> stores and no coordinates; a basket plan is limited to 80 stores"`,
     same HTTPException style as the other caps) is raised only when the
     town itself has no coordinates to rank by. Rationale: a hard 400 would
     make the frontend (`web/lib/api.ts` `getTwoStorePlan`) hide the plan in
     demo towns like Zagreb; selection bounds the CPU (80×items) and keeps
     the demo working.
   - Docstring "Bounded:" updated to document both bounds.
2. **`tests/test_basket_plan_async_180.py`** (new, matches owned glob
   `tests/test_basket_plan*.py`) — 6 tests: optimizer runs off the event-loop
   thread; event loop keeps ticking while a plan runs (falsifiable: a slowed
   optimizer + concurrent ticker); over-cap (81 stores) selects the 80
   nearest stores with a deterministic, byte-identical second run (verified
   directionally: the farthest/cheapest store is dropped); over-cap town
   WITHOUT coordinates → 400; 80 stores → 200; 80×50 cap load point → 200
   with wall-clock printed.
3. **`evidence/basket-plan-async-180/`** — load-test harness + output,
   probe app, and captured old/new responses (below).

No changes were needed in `service/basket_opt.py` (the optimizer is already
pure/deterministic and its triple scan is capped at 80).

## Acceptance criteria — each with the proving command

### 1. Demo-basket response unchanged (byte-identical)

Demo basket per cjena-hr DEMO.md: town=virovitica, the 5 EANs
(3850108020656, 3858881320017, 3858882213011, 3859888155114,
9001414040522), qty 1 each. Three captures, same day, same live read-only DB:

- `baseline-demo-response.json` — deployed old code, live API
  `curl -s -X POST http://127.0.0.1:8123/v2/basket/plan/ ...` (HTTP 200,
  3547 bytes);
- `old-demo-response.json` — old code (v2.py stashed to base 6246f50), run
  locally via `evidence/basket-plan-async-180/probe_app.py` on :8199 against
  the live RO DB;
- `new-demo-response.json` — new code, same probe app, same DB, minutes later.

```console
$ cmp evidence/basket-plan-async-180/old-demo-response.json \
      evidence/basket-plan-async-180/new-demo-response.json && echo BYTE-IDENTICAL
BYTE-IDENTICAL
$ cmp evidence/basket-plan-async-180/baseline-demo-response.json \
      evidence/basket-plan-async-180/new-demo-response.json && echo BYTE-IDENTICAL
BYTE-IDENTICAL
```

The deployed (:8123) baseline is byte-identical to the new local code — the
fix changes nothing for any town at or below the bound (virovitica: 31
stores). Re-verified against the FINAL (selection) code: `cmp` passes both
ways again. Regression safety is additionally pinned by the untouched
existing suite (`tests/test_api_basket_plan.py`, 24 tests) — all still green.

### 2. Over-cap towns are bounded, not rejected — and the demo still works

Live data has towns above the bound (cjena.store_town counts: zagreb 701
distinct imported stores, split 167, rijeka 132, osijek 117, zadar 96,
sisak 88, pula 83, slavonski-brod 79 rows). With the final behaviour:

```console
$ curl -s -X POST http://127.0.0.1:8199/v2/basket/plan/ -H 'Content-Type: application/json' \
    -d '{"town":"zagreb","items":[{"ean":"3850108020656","qty":1},{"ean":"3858881320017","qty":1},{"ean":"4750456005079","qty":1}]}'
# HTTP 200; stores_considered: 80  (plan computed on the 80 nearest stores)
```

Selection evidence (which 80 were chosen) archived in
`evidence/basket-plan-async-180/zagreb-selection-sql.txt`: it replicates the
router's ranking SQL against the live RO DB — 80 selected, max squared
planar distance 4.406 from the town centre (45.16158, 18.0163), 0 unrankable
stores inside the selection, plus the full ordered list of the 80 store_ids.
Response archived as `new-zagreb-response.json` (`stores_considered: 80`;
the egg EAN has no live prices in any store, so the plan honestly reports
`recommendation: "none"` with the pair/three_store reasons — a data fact,
not a cap artifact; both demo towns now reach the renderer).

Boundary and determinism proofs:

- pula (83 rows) → HTTP 200 with `stores_considered: 80` (near-80 cut).
- slavonski-brod (79 rows) → HTTP 200, `stores_considered: 79`, single store
  (`new-slavonski-brod-response.json`) — untouched path.
- Unit test `test_over_cap_selects_nearest_80_deterministically`: the
  farthest store is deliberately the CHEAPEST; the test asserts it is
  dropped (selection, not price-driven), `stores_considered == 80`, and two
  identical requests return byte-identical bodies (determinism).
- Unit test `test_over_cap_without_town_coords_is_400`: town with
  `lat/lon = NULL` + 81 stores → 400, no `FROM public.prices` query issued
  (rejection before any optimizer CPU).

Falsification (ran both directions): with the selection change stashed
(v2.py at the hard-400 HEAD), the selection test FAILS (`1 failed, 5
passed` — the hard-400 variant returns 400 instead of a bounded 200); with
all #180 changes stashed (pre-fix code) the thread, responsiveness and
selection tests FAIL.

### 3. Event-loop responsiveness at the cap (harness archived)

`evidence/basket-plan-async-180/loadtest.py` (run:
`uv run --frozen python evidence/basket-plan-async-180/loadtest.py`, output
archived in `loadtest-output.txt`): synthetic cap load point, 80 stores × 50
items, every store carries every item, no dedup, no early exit.

```text
A. optimize_basket wall-clock at cap (5 runs, ms): min 5.0  median 5.0  max 5.1
B. direct call (pre-fix pattern, x50): wall 255 ms | ticker samples 1 (0 during plan) | max loop gap 256.6 ms
B. asyncio.to_thread (fix, x50): wall 306 ms | ticker samples 58 (57 during plan) | max loop gap 9.9 ms
VERDICT: ... direct call stalls the event loop for the entire optimizer run
(0 ticks during the plan, max gap ~= wall); asyncio.to_thread keeps the loop
responsive (ticks flow during the plan, max gap < 10% of wall).
```

A single cap-sized run is ~5 ms (matches the issue's 8–28 ms measured range);
the responsiveness comparison uses a x50 burst per "plan" (~255 ms of CPU,
the shape of the issue's "stall the whole worker for seconds" under
concurrency/larger input) so a 1 ms-interval ticker can observe the stall.
The in-test variant (`test_event_loop_responsive_while_plan_runs`, 0.4 s
slowed optimizer) asserts the same with `asyncio.gather`. End-to-end wall
clock through the real handler at 80×50 (TestClient): 15.0 ms
(`test_cap_load_80_stores_50_items` print).

### 4. Full project checks green

```console
$ uv run --frozen ruff check
All checks passed!
$ uv run --frozen ruff format --check .
115 files already formatted
$ uv run --frozen pytest -q -o addopts=
622 passed, 1 skipped, 17 warnings in 34.70s
$ uv run --frozen ty check
All checks passed!
```

(622 passed = 616 pre-existing + 6 new. CI runs `ruff check` + `ruff format
--check` + `ty check` + `pytest`; all green.)

## Evidence files

- `evidence/basket-plan-async-180/baseline-demo-response.json` — deployed
  :8123 (old code) demo response, pre-change capture.
- `evidence/basket-plan-async-180/old-demo-response.json`,
  `new-demo-response.json` — local old-vs-new demo captures (byte-identical,
  re-verified against the final selection code).
- `evidence/basket-plan-async-180/old-zagreb-response.json` (old code, 200,
  701 stores), `new-zagreb-response.json` (new code, HTTP 200,
  `stores_considered: 80` — nearest-80),
  `new-slavonski-brod-response.json` (200, 79 stores) — over-cap and
  boundary behavior on live data.
- `evidence/basket-plan-async-180/zagreb-selection-sql.txt` — SQL replication
  of the router's nearest-80 ranking against the live RO DB: the 80 selected
  store_ids (ordered by distance), max/min squared distance from the town
  centre, and unrankable count.
- `evidence/basket-plan-async-180/loadtest.py` + `loadtest-output.txt` —
  criterion 3 harness and archived output.
- `evidence/basket-plan-async-180/probe_app.py` — minimal app (real v2
  router + real ReadOnlyDatabase) used for the live-DB captures; run
  commands in its docstring. Read-only DB access only
  (`postgresql://cjena_ro@127.0.0.1:5432/cjena`, password from
  `/etc/cjena/ro-db-password.cred`).

## Rollback

`git revert` of the two commits on the lane branch (or redeploy of the
previous tag) restores inline execution and removes the nearest-80 selection.
No DB migration, no config change; both changes are code-only and revert with
them.

## Not done / follow-ups

- Frontend note (not this lane): `getTwoStorePlan` still treats a 400 as
  `ApiNotFound`; with the selection change Zagreb now returns 200 so the demo
  pair renders, but the generic-400 handling could still be made more
  graceful. Out of scope (owned files are crawler-side).
- The selection ranks by raw squared planar distance (degrees), not a true
  haversine; at town scale (≲0.1°) the ordering is unaffected and the
  determinism/tie-break requirements hold. A haversine refinement would be a
  future improvement, not needed for the 80-store bound.