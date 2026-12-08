# compare-618 report — bureksirovic-web/cjena-hr#618 (S2)

Issue: "incomplete basket is labelled cheapest, and the three-store fuel
estimate omits one store." Repro: Virovitica, EANs 8594163901493,
4750456005079, 3856025806502 — zero complete single stores and no complete
pair in the town; only a three-store combination completes the basket.

## Verdict

All three visible defects are **web-side**; the crawler/API side is correct
and is now pinned by regression tests. Per the lead's 2026-12-08 scope-down,
the web-side fixes are filed as GitHub issues (P9) and this lane ships the
crawler-side tests + report + evidence only. No `service/routers/v2.py` edit
was needed (see "Ownership note" below).

| # | Defect | Side | Disposition |
|---|--------|------|-------------|
| 1 | Hero labels an incomplete basket "Najjeftinija košarica" | web | filed #635 |
| 2 | Three-store fuel estimate measures only two stores | web | filed #636 |
| 3 | Three-store backend note renders as raw English | web | filed #637 (relates #261) |

## Triage evidence (read-only, live-data shape)

The issue scenario was reproduced against a **private scratch database**
(`cjena618_repro`, role `cjena_ro618`, SELECT-only) built from a minimal
slice of the live `cjena` database: the three EANs' product/chain-product
rows, the 547 price rows for those products, all chains/stores, the
Virovitica town row and its 31 `cjena.store_town` mappings. The live `cjena`
database was only read (COPY … TO STDOUT); it was never written.

Verified scenario shape (matches the issue exactly):

- 3 Virovitica stores carry any of the three items; each store carries
  **exactly one** of the three EANs (`max_have = 1`);
- **0 complete stores**, **0 complete pairs** — only the three-store
  combination completes the basket.

Local server: `uvicorn service.main:app --port 8147` (port 8147 verified
free; :3210/:3211/:8125 and demo-frozen-* untouched), `V2_DB_DSN` pointed at
the scratch DB. Captured outputs:

- `evidence/compare-618/before-web-hero-fuel-note.json` — the **wrong**
  web rendering captured by the earlier e2e probe (web repo
  `e2e-sol/.../05-compare-4.json`). Shows all three defects in one capture:
  1. hero: `NAJJEFTINIJA KOŠARICA / Stjepana Radića 68 / 1,49 € / djelomično
     / Nedostaje 2 artikla` — an incomplete basket under the "cheapest" label;
  2. `Udaljenost i gorivo` lists only two legs (Vukovarska 3 A — 1,5 km;
     Stjepana Radića 68 — 0,9 km); the third store (Vukovarska Cesta 5A,
     Plodine) is absent and the fuel figure (`0,30 €`) is computed from two
     legs;
  3. the plan note renders as raw English (three-store shape).
- `evidence/compare-618/api-basket-correct.json` — GET `/v2/basket/` on the
  repro: `ranking: []`, `cheapest: null` (no complete store), every store
  row `complete: false` with `missing_count`/`missing_eans`. The API never
  names an incomplete basket cheapest.
- `evidence/compare-618/api-plan-correct.json` — POST `/v2/basket/plan/` on
  the repro: `three_store` carries `store_a` (KTC, Vukovarska 3 A),
  `store_b` (Lidl, Stjepana Radića 68) **and** `store_c` (Plodine,
  Vukovarska Cesta 5A), `total: 13.27`, and the note names all three stores.

No DSN or password appears in any evidence file (password only via env).

## Root cause per defect (web files, cited for the filed issues)

1. **Hero label** — `web/components/BasketAnswerHero.tsx` lines 58 and 61
   hardcode `aria-label="Najjeftinija košarica"` and the heading
   `Najjeftinija košarica` regardless of the `complete` prop;
   `web/app/kosarica/page.tsx` falls back to an incomplete store for the
   hero when the API returns `cheapest: null`. → issue #635.
2. **Fuel estimate omits one store** — `web/app/kosarica/page.tsx` line 418
   calls `getPairDistances(townSlug, plan.storeA, plan.storeB)`;
   `web/app/kosarica/distance.ts` `getPairDistances` (line 211) takes exactly
   two stores; `fuelCost` (page.tsx lines 432–435) is gated on `kmA`/`kmB`
   only; the split-text render (page.tsx lines 877–886) lists only the
   storeA/storeB legs. The third store is never measured. → issue #636.
3. **Note translation gap** — `web/lib/strings-hr.ts` `translateBackendNote`
   (line 132) regex (line 138) matches only the two-store note shape
   `buying from (.+?) and (.+?) completes`; the crawler's three-store shape
   `buying from A, B and C completes` (cjena-crawler `service/basket_opt.py`
   lines 1019–1023) falls through to `NOTE_FALLBACK` → raw English. → issue
   #637; the broader localisation decision is #261 (open, S3).

## Tests added (crawler side)

`tests/test_compare618_basket.py` — 3 tests, all passing
(`CJENA_REQUIRE_DB=1 uv run --frozen pytest tests/test_compare618_basket.py`
→ 3 passed). Pattern: private scratch DB via
`tests/_db_provision.provision_scratch(with_schema=True)` + a deterministic
seed (3 chains/stores, each carrying exactly one of the three items — the
issue shape), same approach as `tests/test_radius_spatial.py`. Public data
only; the live `cjena` database is never touched.

1. `test_scenario_is_genuinely_incomplete` — sanity: no complete store, no
   complete pair, `cheapest` null.
2. `test_incomplete_basket_never_labelled_cheapest` — `ranking` contains
   complete stores only; `cheapest` is null when none is complete.
3. `test_three_store_plan_includes_all_three_stores` — `three_store` carries
   `store_a`/`store_b`/`store_c` present and distinct, total equals the sum
   of the three prices, and the note names all three stores.

ruff check + ruff format + ty: all clean on the touched file.

## Filed issues (P9)

- #635 — hero labels an incomplete basket "Najjeftinija košarica" (web, S2,
  bug, finding, demo, after-demo, needs-frontier).
- #636 — three-store plan's distance/fuel estimate measures only two of the
  three stores (web, S2, bug, finding, demo, after-demo).
- #637 — three-store backend plan note renders as raw English (web, S2, bug,
  finding, demo, after-demo, needs-frontier); relates #261.

Each body carries what / evidence / why-not-fixed-now / proposed fix. New
Croatian prose for the web fixes must go through `web/STRINGS-TODO.md`
(never hardcoded); existing UI strings quoted for consistency:
`Najjeftinija košarica`, `djelomično`, `Nedostaje {n} artikla`,
`Trošak goriva`, `od grada`.

## Ownership note (lane-owners glob bug)

The lane-owners entry `fork/service/routers/v2.py` never matches the real
path `service/routers/v2.py` (fnmatch of a `fork/`-prefixed glob against a
repo-root-relative path), so the ownership re-check in `lane-done` would
reject any legitimate `service/routers/v2.py` edit. No edit was needed here
(all defects are web-side), so the bug only needs noting — but it will bite
the next lane that touches `v2.py`. Suggested fix: drop the `fork/` prefix
from the glob (`service/routers/v2.py`).

## Alternate route (not taken)

A pristine web worktree exists at `/home/tomi/worktrees/cjena-hr/cheapest-label-618`
(branch `lane/cheapest-label-618`, owned globs cover
`web/components/BasketAnswerHero.tsx` and `web/app/kosarica/distance.ts`)
with no active agent. The lead chose issues-per-P9 instead; that worktree
remains available as the alternate route for the web fix if the operator
prefers a direct PR over the filed issues.

## Cleanup

- Local server on port 8147 stopped; only the own-port PID was killed (via
  `ss`). :3210/:3211/:8125 and demo-frozen-* untouched throughout.
- Scratch DB `cjena618_repro` + role `cjena_ro618` are private to this lane
  (per-call unique names, #193 pattern); they can be dropped with
  `DROP DATABASE cjena618_repro; DROP ROLE cjena_ro618;`.