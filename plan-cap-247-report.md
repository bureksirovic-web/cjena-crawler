# plan-cap-247 — Fix POST /v2/basket/plan/ over-cap store selection (bureksirovic-web/cjena-hr#247)

**Lane:** plan-cap-247 · **Branch:** lane/plan-cap-247 · **Base:** gh/main 00e609e (fast-forwarded from 3435290 mid-task; PR #26 and 5 other merges absorbed cleanly, both hunks kept)
**Issue:** bureksirovic-web/cjena-hr#247 (S2, demo-critical)

## Bug

`POST /v2/basket/plan/` bounded the optimiser input at `MAX_PLAN_STORES = 80`
stores **nearest** the town centre (cjena-hr#180). The optimiser only scores
stores carrying EVERY basket item for the `single` recommendation (rule F7),
so the distance-only cap silently dropped the true cheapest COMPLETE store.

Live contradiction (Zagreb, 702 mapped store_town rows, 5 demo EANs):
`GET /v2/basket/` ranked **Konzum Aleja Javora 2A at 8.20 €** cheapest, while
the plan answered **Spar Jurja Zerjavica 2 at 8.40 € (1.1 km)** — because
Konzum (6.8 km) fell outside the 80-nearest subset.

## Fix

One block in `service/routers/v2.py` (basket_plan handler ONLY):

- Over-cap towns keep the 400-only-when-no-town-coords behaviour, checked
  BEFORE any price query (unchanged).
- Selection moved to AFTER the existing price lookup and reuses
  `price_index` — **zero extra queries**.
- "Complete" mirrors the optimiser rule exactly: a price for EVERY basket
  EAN with a non-NULL effective price (missing key or NULL = not carried).
- Complete stores rank by basket total (tie-break: squared distance to town
  centre, then store_id); incomplete stores can never win `single`, so they
  only fill remaining slots by distance (ties by store_id).
- When NO store is complete — or the basket cannot be priced (non-str EAN
  keys or non-int/bool qty) — selection degenerates to the pre-#247
  nearest-`MAX_PLAN_STORES` ordering exactly.
- Deterministic; ≤80 bound, response contract, `stores_considered` meaning
  unchanged; within-cap towns never reach the block (byte-identical, proven
  by the pre-fix golden fixture).

**Tradeoff (documented):** on over-cap towns with no complete store, pair /
three-store splits are chosen among incomplete stores only (as before); the
`single` recommendation is unaffected. Complete stores now crowd out
incomplete ones in the 80 slots, which is the point of the fix.

## Orchestrator-granted ownership (lead)

Two test files outside the original owned list were granted by the lead with
minimal-edit conditions; both changes are assertion flips of the exact
distance-only behaviour #247 reverses:

1. `tests/test_basket_plan_async_180.py::test_over_cap_selects_nearest_80_deterministically`
   — `single.store_id != "81"` → `== "81"` + one-line #247 comment (plus the
   stale `far_cheap` comment above the pool updated). `stores_considered == 80`,
   determinism (`r1.content == r2.content`) and all other asserts untouched.
2. `tests/test_plan_radius_130.py::test_widened_set_is_capped_at_80_nearest`
   — `single.store_id == "1"` → `== "100"`, `total == 1.00` → `0.01`, two
   stale comments updated to cite #247. Condition imposed by the lead: the
   radius-widened path MUST use the same price-first rule (no
   `store_source`-keyed split), because `MAX_STORES_PER_TOWN = 2000` lets the
   radius path exceed the cap in production and `GET /v2/basket/` ranks all
   stores regardless of source. The implemented design satisfies this
   naturally: the cap block sits after both store sources merge.
   `stores_considered == 80` and all other asserts in the file untouched.

`lane-owners` metadata updated to include both granted files.

## Acceptance criteria — each with its proving command

### 1. Red → green (falsifiable)

`tests/test_plan_cap_complete_247.py` (NEW, 5 tests) fails against the
pre-fix handler for the right reasons:

```
$ git stash push -m tmp service/routers/v2.py tests/test_basket_plan_async_180.py tests/test_plan_radius_130.py
$ uv run --frozen pytest -q -o addopts= tests/test_plan_cap_complete_247.py
2 failed, 3 passed        # saved: evidence/plan-cap-247/prefix-run.log
$ git stash pop
$ uv run --frozen pytest -q -o addopts= tests/test_plan_cap_complete_247.py
5 passed                  # saved: evidence/plan-cap-247/postfix-run.log
```

Red failures: `test_over_cap_picks_far_cheapest_complete_store` (pre-fix
picked the nearer store 1 instead of the far cheapest complete store 81) and
`test_over_cap_only_complete_store_is_far` (pre-fix: `single is None`,
"no store carries all 2 items" — the only complete store was dropped).
The 3 pre-fix passes are the contract-preservation tests (golden, fallback,
determinism) — they must pass both before and after.

### 2. Within-cap towns byte-identical

`evidence/plan-cap-247/within-cap-golden.json` was captured from the
PRE-FIX code (5-store town, sorted-keys JSON, `as_of` normalised to the
capture date). `test_within_cap_response_matches_pre_fix_golden` compares
the full response body against it and passes post-fix.

### 3. Live probe (read-only, :8199, same RO DB as :8123; :8123 never touched)

Probe app: `/tmp/probe_app_247.py` (SKIP_CREATE_TABLES, high rate limit,
`V2_DB_DSN`/`DB_DSN` from the decrypted `cjena_ro` credential). Requests
used the 5 demo EANs with field `qty`.

BEFORE (pre-fix code, evidence/plan-cap-247/live-zagreb-plan-before.json):

```
single: Spar, Jurja Zerjavica 2, 8.4 € | stores_considered: 80
ranking cheapest: Konzum, 8.2 €          # live-zagreb-ranking.json — contradiction
```

AFTER (fixed code, evidence/plan-cap-247/live-zagreb-plan-after.json):

```
single: Konzum, Aleja Javora 2A, 8.2 € | stores_considered: 80 | rec: single
ranking cheapest: Konzum, 8.2 €          # live-zagreb-ranking-after.json — AGREES
```

Virovitica unchanged (within cap, 31 stores considered):
`live-virovitica-plan-after.json` → single Kaufland Sajmiste 2, 8.3 €
(matches the baseline).

Merged-tree re-verification after the gh/main fast-forward:
`live-zagreb-plan-mergedtree.json` → Konzum Aleja Javora 2A, 8.2 €, 80.

### 4. Full suite green; ruff + ty clean; diff confined

```
$ uv run --frozen pytest -q -o addopts=
711 passed, 5 skipped          # on merged base 00e609e (post PR #26 etc.)
$ uv run --frozen ruff check service/routers/v2.py tests/test_plan_cap_complete_247.py tests/test_basket_plan_async_180.py tests/test_plan_radius_130.py
All checks passed!
# CI additionally runs `ruff format --check .` repo-wide; a follow-up commit
# applied `ruff format` to the two #247 files (whitespace/line-wrapping only,
# no behaviour change; tests + ty re-verified green afterwards).
$ uv run --frozen ruff format --check .
130 files already formatted
$ uv run --frozen ty check service/routers/v2.py tests/test_plan_cap_complete_247.py
All checks passed!
$ git diff gh/main -- service/routers/v2.py | grep '^@@'
# 3 hunks, ALL inside the basket_plan handler's store-selection region:
#   cap-block comment + over_cap flag + 400-check (unchanged behaviour)
#   removal of the old distance-only sort
#   new price-first selection block after price_index
```

No other function touched: search ranking block, parse functions, list
endpoints and the recommendation-mapping hunk (PR #26, now in base) are
untouched.

## Evidence files

- `evidence/plan-cap-247/prefix-run.log` — RED (2 failed, 3 passed, pre-fix)
- `evidence/plan-cap-247/postfix-run.log` — GREEN (5 passed)
- `evidence/plan-cap-247/within-cap-golden.json` — pre-fix golden fixture
- `evidence/plan-cap-247/live-zagreb-plan-before.json` / `live-zagreb-ranking.json` — contradiction reproduced live
- `evidence/plan-cap-247/live-zagreb-plan-after.json` / `live-zagreb-ranking-after.json` — fixed, ranking agrees
- `evidence/plan-cap-247/live-virovitica-plan-after.json` — within-cap unchanged
- `evidence/plan-cap-247/live-zagreb-plan-mergedtree.json` — post-merge re-verification

## Rollback

Revert the PR merge commit (or `git revert` the single commit); the change is
confined to one block in `service/routers/v2.py` plus tests/evidence. No DB
migration, no config, no deploy-time state.