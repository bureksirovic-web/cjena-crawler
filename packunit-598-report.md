# packunit-598 report — pack size / unit-price dimension (Fixes bureksirovic-web/cjena-hr#598)

## Verdict (conclusion first)

**The crawler data layer on main is already correct.** The issue's wrong
outputs ("500 g klara toast" → 500 kg and €4.40/kom; "375 ml Opal" → 375 l;
"2 l Z'bregov milk" → "pakiranje 2000 l") were produced by the family-test
build, which pinned a crawler commit from **before** the #482 fix
(92b3c0e, "one canonical pack per product — name-first, never a wrong
label", merged 2026-12-07 21:37). The family-test uvicorn (:8125) started
19:54 that day — before the merge — so it served the pre-#482 router.

The issue's "regression of #482" framing is imprecise: #482's fix IS an
ancestor of current main; the family-test build simply predates it. No
production data change is needed — **"No product changes in the audit"**
holds: the data layer already emits canonical pack fields; the operational
fix is a rebuild/redeploy of the family-test stack from current main.

This PR therefore adds **no change to `service/pack_size.py` or the
router**. It ships:

1. `tests/test_packunit598.py` — 10 regression tests locking the issue's
   exact examples, so a stale or regressed build cannot silently
   reintroduce them.
2. `evidence/packunit-598/` — before/after proof (stale build vs current
   code) and a 4,000-row sweep showing main is clean.

## What the current code does (measured)

`service.pack_size.canonicalise_pack` scales gram/ml tokens to the family
base unit — 500 g → 0.5 kg, 375 ml → 0.375 l, 2 l → 2 l — and
`_aggregate_chains` (v2.py) publishes the family's base unit with
`unit_price_min = min price / size`, so the dimension is €/kg, €/l, or
€/kom (piece family only) **by construction**. Both `/v2/search/` and
`/v2/products/{ean}/` go through the same `_aggregate_chains`, so the
canonical pack fields travel on both surfaces (issue requirement met).

## Evidence (read-only, public data, 2026-12-08)

- `evidence/packunit-598/before-family-test-build.txt` — read-only GETs
  against the stale :8125 build showing the bug live: boso "DETER OPAL
  375 ml METEOR" → `base_quantity 375.0` under a litre label; bure klara
  toast → product-level `unit "kom"`, `base_quantity 2.0`; roto "TOAST
  500g KLARA (8)" → `unit "kom"` with per-kg unit prices.
- `evidence/packunit-598/after-current-code-diagnose.txt` — the current
  `_aggregate_chains` run against the real production rows for every
  example in the issue: all `ok` (metro klara toast kg/0.5; boso Opal
  L/0.375; Gloria coffee kg/0.25; Fit kruh kg/0.42; roto kg/0.5).
- `evidence/packunit-598/after-current-code-sweep.txt` — sweep of 4,000
  sampled chain_products whose names carry pack tokens: **0** sub-scale
  `base_quantity` rows under a kg/l label, **0** €/kom mislabels beyond
  one genuine piece-family pack ("PRIBADAČE 400 KOM 50 g FORNAX", priced
  per piece — correct), **0** unit=kom rows with a unit price but no size.
- `tests/test_packunit598.py` — 10 tests, all green (targeted run only,
  per brief; no full-suite re-run).

## Acceptance criteria (issue body)

| Criterion | Proving command / artifact |
|---|---|
| Normalized pack size consistent with name | `uv run pytest tests/test_packunit598.py -q` (10 passed) |
| Unit-price dimension matches pack family | same; sweep flag A/B/C counts in `after-current-code-sweep.txt` |
| Arithmetic checked against price and pack | `unit_price_min == min_price / size` asserted per test |
| Canonical pack fields on search AND detail | both surfaces share `_aggregate_chains`; router tests cover the detail payload incl. product-level pack |
| No product changes in the audit | no data mutation; all evidence read-only (`cjena_ro`, GET probes) |

## Web-side note (out of scope here)

The web rendering layer (`web/lib/format.ts` in cjena-hr) had its own
display-side pack-size formatting fix, already committed on the
`unit-label-598` lane (cjena-hr commit 13efab2, "fix(web): normalize pack
sizes and unit labels (#598)"). Web-side rendering proof is deferred to
the C/B review before the 06:00 freeze; this PR fixes/locks the
data-layer root cause only, per the brief (no `web/` changes here).

## Rollback

No production data or code behavior change — rollback is a no-op. If the
tests ever fail after a refactor, revert this PR's commit
(`git revert` of the single commit); nothing else depends on it.

## Checks

- `uv run ruff check tests/test_packunit598.py evidence/packunit-598/*.py` — clean
- `uv run ruff format --check tests/test_packunit598.py` — clean
- `uv run ty check tests/test_packunit598.py` — clean
- `uv run pytest tests/test_packunit598.py -q` — 10 passed
- Branch fast-forwarded onto `gh/main` tip (6a40b4d) before commit, so
  the tests run against the latest main incl. the #610 fix.