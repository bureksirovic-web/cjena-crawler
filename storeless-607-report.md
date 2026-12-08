# storeless-607 report — storeless towns dead-end on three GET endpoints

Issue: bureksirovic-web/cjena-hr#607 (S1, bug, GOAL F2 "never an empty page").
Lane: `lane/storeless-607`, worktree `/home/tomi/worktrees/cjena-crawler/storeless-607`.
Stacked on: nullprice-609 commit `8ec7a41` (must merge after that PR).

## Defect

A town with no `cjena.store_town` mapping rows (e.g. Gornji Bogićevci — 0
mapping rows, ~26 stores within 15 km in the live DB) dead-ended on:

- `GET /v2/basket/` → `stores: [], ranking: [], cheapest: null` + the note
  "No stores mapped to this town", even though `POST /v2/basket/plan/`
  already widened for exactly this case (#130/#147).
- `_build_products_response` (used by `GET /v2/search/?town=` and
  `GET /v2/products/{ean}/?town=`) → `_town_store_ids()` with no fallback →
  every chain row unpriced in the town.
- `web/app/kosarica/distance.ts:242` queries only `/towns/{slug}/stores/`
  (mapping-only by design) → the 2-store compare cannot locate coordinates
  in a storeless town. **Client-side, cjena-hr repo — see "distance.ts" below.**

## Fix (this repo, `service/routers/v2.py`)

Minimal mirror of the plan endpoint's widening semantics — NOT a refactor of
it (#130/#181/#188-tested behaviour stays untouched):

- `_resolve_town_with_mapping(slug)`: resolves the town AND, in the same
  query, whether it has ANY `cjena.store_town` mapping rows — the flag
  rides on the town row (`town_has_mapping`, the #181 pattern used by
  `/v2/stores/`). Checked independently of chains/radius filters (the #181
  rule — a filter emptying a MAPPED town must not leak fallback rows), with
  no separate `SELECT EXISTS` probe: a mapped town never issues geospatial
  SQL even when its chains filter empties the mapped set. (Round-1 critic
  finding: the first cut used a separate EXISTS probe, diverging from the
  mirrored pattern; folded in per the #181 town-row pattern.)
- `_radius_widen_stores(town, chain_codes)`: 15 km (`PLAN_WIDEN_RADIUS_KM`)
  then 30 km (`PLAN_WIDEN_RADIUS_MAX_KM`, `radius_widened: true`) rings via
  `earth_box`/`earth_distance` (GiST-compatible, same form as the plan and
  `/v2/stores/` endpoints); honours the endpoint's chains contract; returns
  `([], None, False)` for towns without coordinates (cannot widen).
- `GET /v2/basket/`: fallback fires only when the mapping join is empty AND
  the town row reports no mapping rows AND the town has coordinates.
  Additive response keys `store_source` ("store_town"|"town_radius"),
  `radius_km`, `radius_widened` — same conventions as `POST /basket/plan/`.
- `_build_products_response`: same guard on its town row; radius store ids
  scope the prices, and the rings carry the endpoint's chains filter
  (round-2 critic fix). An optional `store_meta` out-dict reports the
  scope provenance; `GET /v2/search/` and `GET /v2/products/{ean}/` fold
  `store_source` / `radius_km` / `radius_widened` into their envelopes when
  a town is given (round-3 critic fix) — all three #607 paths now emit the
  same additive keys. The defaults ("store_town"/null/false) are set before
  any early return, so zero-match searches, coordinate-less towns and
  empty-ring fallbacks still carry the keys (round-4 critic fix).

The issue's proposed shared `_resolve_town_stores` helper was deliberately
NOT extracted: the plan and `/v2/stores/` endpoints are covered by their own
issue-tested behaviour (#130/#181/#188), and a refactor would put that green
CI at risk for a demo-blocking S1 fix. The two new helpers duplicate ~30
lines of ring SQL; extracting later is a clean follow-up.

## Tests

`tests/test_storeless607.py` — 15 tests, in-memory FakePool (pattern of
tests/test_nullprice609.py), no live DB:

- basket storeless town → non-empty stores/ranking/cheapest,
  `store_source: "town_radius"`, `radius_km: 15.0`;
- 15 km ring empty → 30 km with `radius_widened: true`;
- mapped town + chains filter empty → stays empty, no widen SQL (#181);
- town without coordinates → note path, no widen SQL;
- fallback honours chains filter;
- mapped town unchanged (no separate EXISTS probe, no geospatial SQL issued);
- search storeless town → radius store's price in scope, out-of-scope store
  stays out; envelope carries `store_source: town_radius`, `radius_km`,
  `radius_widened`;
- product detail storeless town → same, payload carries the provenance keys;
- search + product detail chains-filter regressions: 15 km ring holds only
  the excluded chain → widening continues to 30 km and prices the requested
  chain; both ring queries carry the filter (round-3 critic fix);
- empty-path provenance regressions: zero-match search, coordinate-less
  town, empty rings → defaults ("store_town"/null/false) still emitted
  (round-4 critic fix);
- search mapped town unchanged.

Targeted regression re-runs (no full-suite re-run per operator instruction):
`test_storeless607.py`, `test_basket_price_index_36.py`,
`test_nullprice609.py`, `test_search_relevance_128.py` → **38 passed**.
`test_basket_price_index_36.py` key-set assertion updated for the additive
keys (mapped-town values asserted unchanged). ruff check + ruff format + ty
clean on all touched files.

## Evidence (live cjena DB via cjena_ro, read-only)

Server: probe_app (the #180 probe pattern) on 127.0.0.1:3461, `V2_DB_DSN`
cjena_ro. Before = code at `8ec7a41`, after = this branch HEAD. Town:
`gornji-bogicevci` (0 mapping rows; 26 stores within 15 km).

| request | before (8ec7a41) | after (HEAD) |
|---|---|---|
| `GET /v2/basket/?town=gornji-bogicevci&eans=3858884601731,3850102127252` | `stores: []`, note | **26 stores**, `store_source: town_radius`, `radius_km: 15.0`, ranking 24, cheapest 1.58 |
| `GET /v2/search/?q=bananko&town=gornji-bogicevci` | 20 products, **0 priced** | 20 products, **6 priced in town** |
| `GET /v2/products/3858884601731/?town=gornji-bogicevci` | `chains: []` | **7 chains priced** (bipa 1.25, boso 1.33, konzum 1.19, lidl 1.19, pivac 1.29, tisak 1.79, trgovina-krk 1.89) |
| `GET /v2/basket/?town=zagreb&eans=3858884601731` (mapped-town control) | — | `store_source: store_town`, 701 stores, cheapest 0.99 (unchanged) |

Files: `evidence/storeless-607/before-*.json`, `after-*.json`.

Round-2 re-probe (after the blocker-1 fold-in, same live read-only server
pattern): basket, search and zagreb responses byte-identical to the
committed `after-*.json`; product detail identical (7 chains). The folded
town-row query changed SQL shape only, not responses.

Round-2 critic blocker (fixed in this revision): `_build_products_response`
called `_radius_widen_stores(town)` WITHOUT `chain_codes`, so a storeless
town with a chains filter got unfiltered radius stores — worse, an
excluded-chain-only 15 km ring would stop the widening and hide the
requested chain's stores beyond it. Now passes `chain_codes`; two
chain-filtered regressions added (widens past an excluded 15 km ring to
30 km; stops at 15 km when the requested chain is already present), both
falsified against the pre-fix code (fail without the fix, pass with it).
Live re-probe after both fixes (round-3 evidence):
`evidence/storeless-607/round3-*.json` + `round3-notes.md` — basket/search/
product/zagreb unchanged, and the new `chains=lidl` product query returns
exactly the lidl row (1.19), proving the rings now carry the chains filter.

## distance.ts (cjena-hr repo, client side)

The issue evidence confirms the defect: `web/app/kosarica/distance.ts:242`
queries only `/towns/{slug}/stores/` — mapping-only by design (#146
truncation logic keys off it). In a storeless town the 2-store compare gets
no coordinates. The server-side `/v2/stores/?town=...&radius_km=...`
endpoint ALREADY has the #130 fallback (`source: "town_radius"`), so the
client fix is a fallback re-query — small and contained.

Decision: filed as bureksirovic-web/cjena-hr#631 (S1, bug, web) with the
proposed fix (re-query `/v2/stores/?town=<slug>` when plan stores lack
coordinates — that endpoint already has the #130 fallback server-side).
Cross-repo file, one owner per lane: the companion fix goes in a cjena-hr
lane, separate PR referencing #607 and #631. This crawler PR fixes the
three GET endpoints; #607 closes only when both halves merge.

## Rollback

`git revert` of the fix commit on `lane/storeless-607`, or redeploy the
previous crawler release tag. The change is additive response keys + a
fallback path; mapped towns behave identically.

## Acceptance criteria (issue #607)

1. Storeless town basket → non-empty stores/ranking via documented
   fallback: **DONE** (evidence above; tests 1-2).
2. Search/product detail behave in a storeless town: **DONE** (evidence;
   tests 5-6, 8).
3. Mapped towns unchanged: **DONE** (tests 3-4, 7, 9; zagreb control).
4. distance.ts falls back: **companion cjena-hr PR** (see above).