# basket-plan-async-180 — report

Issue: bureksirovic-web/cjena-hr#180 (S2) — `POST /v2/basket/plan/` runs the
synchronous O(S²·I) optimizer inline in the async handler on a public,
unauthenticated POST; one request can stall the whole worker. Lane branch
`lane/basket-plan-async-180`, base 6246f50 (PR #18), worktree
`/home/tomi/worktrees/cjena-crawler/basket-plan-async-180`.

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
     same value as `basket_opt.TRIPLE_SCAN_MAX_STORES`) enforced at the
     router after store-row dedup, **before** any price lookup: over-cap
     requests get `400` with
     `detail="Town '<t>' has <n> stores; a basket plan is limited to 80 stores"`
     (same HTTPException style as the existing item caps), instead of silently
     degrading or stalling. An over-cap request costs one town query + one
     store query and zero optimizer CPU.
   - Docstring "Bounded:" updated to document both bounds.
2. **`tests/test_basket_plan_async_180.py`** (new, matches owned glob
   `tests/test_basket_plan*.py`) — 5 tests: optimizer runs off the event-loop
   thread; event loop keeps ticking while a plan runs (falsifiable: a slowed
   optimizer + concurrent ticker); 81 stores → 400 with no price query issued;
   80 stores → 200; 80×50 cap load point → 200 with wall-clock printed.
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
fix changes nothing for any town at or below the cap (virovitica: 31 stores).
Regression safety is additionally pinned by the untouched existing suite
(`tests/test_api_basket_plan.py`, 24 tests) — all still green.

### 2. Over-cap request rejected, not a stall

Live data has towns above the cap (cjena.store_town counts: zagreb 713,
split 167, rijeka 132, osijek 117, zadar 96, sisak 88, pula 83 rows).
Old code accepted zagreb (200, `stores_considered: 701`, saved as
`old-zagreb-response.json`); new code rejects it:

```console
$ curl -s -X POST http://127.0.0.1:8199/v2/basket/plan/ -H 'Content-Type: application/json' \
    -d '{"town":"zagreb","items":[{"ean":"3850108020656","qty":1},{"ean":"3858881320017","qty":1}]}'
{"detail":"Town 'zagreb' has 701 stores; a basket plan is limited to 80 stores"}   # HTTP 400
```

Boundary holds: slavonski-brod (79 stores) → HTTP 200
(`new-slavonski-brod-response.json`, `stores_considered: 79`). Unit proof:
`pytest tests/test_basket_plan_async_180.py::test_over_cap_store_count_is_400`
asserts 400 + no `FROM public.prices` query issued (rejection before CPU).
Falsification: the same test FAILS against pre-fix code (ran with v2.py
stashed: `3 failed, 2 passed` — thread, responsiveness and cap tests fail
without the fix, pass with it).

Note for the web frontend (`getTwoStorePlan`): mega-towns (zagreb et al.)
now receive 400 where they previously received 200 with the three-store scan
skipped. This is the documented cap enforcement the issue asks for ("bound
the input explicitly at the router ... instead of silently degrading"); the
error detail is human-readable. Demo towns are unaffected.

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
$ uv run --frozen pytest -q -o addopts=
621 passed, 1 skipped, 17 warnings in 49.32s
$ uv run --frozen ty check
All checks passed!
```

(621 passed = 616 pre-existing + 5 new.)

## Evidence files

- `evidence/basket-plan-async-180/baseline-demo-response.json` — deployed
  :8123 (old code) demo response, pre-change capture.
- `evidence/basket-plan-async-180/old-demo-response.json`,
  `new-demo-response.json` — local old-vs-new demo captures (byte-identical).
- `evidence/basket-plan-async-180/old-zagreb-response.json` (200, 701
  stores), `new-zagreb-response.json` (400),
  `new-slavonski-brod-response.json` (200, 79 stores) — cap behavior on live
  data.
- `evidence/basket-plan-async-180/loadtest.py` + `loadtest-output.txt` —
  criterion 3 harness and archived output.
- `evidence/basket-plan-async-180/probe_app.py` — minimal app (real v2
  router + real ReadOnlyDatabase) used for the live-DB captures; run
  commands in its docstring. Read-only DB access only
  (`postgresql://cjena_ro@127.0.0.1:5432/cjena`, password from
  `/etc/cjena/ro-db-password.cred`).

## Rollback

Single commit on the lane branch; `git revert` of the commit (or redeploy of
the previous tag) restores inline execution. No DB migration, no config
change; the 400 cap is code-only and reverts with it.

## Not done / follow-ups

- The web frontend could surface the over-cap 400 more gracefully (currently
  a generic error); out of scope for this lane (owned files are crawler-side).
- Per-request CPU beyond the cap (e.g. a future "plan for whole county")
  would need a real async optimizer or job queue; filed implicitly by #180's
  "cap must hold if limits rise" — the router cap is the guard.