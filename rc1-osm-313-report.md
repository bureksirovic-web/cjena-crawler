# RC1-osm-313 report — OSM municipality assignment + adjacency nearby (cjena-crawler#313 part 1)

Lane: `rc1-osm-313` · worktree `/home/tomi/worktrees/cjena-crawler/rc1-osm-313` · branch `lane/rc1-osm-313`
Base: `main` @ `f12da1b`. Epic: bureksirovic-web/cjena-crawler#264 (RC1). Spec: issue #313 body.
Scope: PART 1 only (municipality/settlement assignment + polygon-adjacency nearby). Sunday hours = separate PR, not implemented here.

## Verdict

DELIVERED (part 1). TDD order honored: tests written first, observed RED
(`ImportError: cannot import name 'osm_geo'`), then GREEN (22 + 6 = 28 passed).
Assignment counts reproduce the ticket's measurements exactly. The before/after
metric is computed by a documented simulation script in `evidence/` because the
live sweep tooling reads prod API `:8126`, which this lane may not touch.

## What changed (owned globs only)

1. `service/osm_geo.py` (new): pure-geometry module — WKT POLYGON/MULTIPOLYGON
   parsing, even-odd ray-casting point-in-polygon (holes respected),
   municipality + settlement assignment (bbox-indexed for speed),
   segment-level polygon adjacency with bbox pre-filtering
   (`ADJACENCY_TOL_DEG = 0.002` ≈ 220 m, absorbs Geofabrik digitisation gaps),
   settlement centroid from place nodes, and `assign_stores` which returns
   `{key: {municipality, settlement, reason}}` with reasons `no_coordinate` /
   `no_polygon_match` (acceptance criterion 2).
2. `service/osm_municipality.py` (new): service-side reader for the artifact —
   `store_municipality`, `adjacent_municipalities` (symmetric closure),
   `stores_in_municipality`, `municipality_store_groups`. Deliberately not
   wired into live endpoints yet (see Follow-ups).
3. `scripts/osm_municipality_assign.py` (new): data/migration script. Reads the
   OSM extract + a store-coordinate CSV, assigns every store a municipality
   AND a settlement, computes adjacency, writes `data/osm_municipality.json`,
   prints counts. No DB writes.
4. `data/osm_municipality.json` (new, force-added past the repo's `data/`
   gitignore): the artifact the service reads. ~520 KB.
5. `tests/test_osm_geo_313.py` (new, 22 tests), `tests/test_osm_municipality_313.py`
   (new, 6 tests).
6. `evidence/rc1-osm-313/compute_metric.py` + `metric.json`: the metric script
   and its output.

Not touched: storeless 15/30 km rings and keys, `_LATEST_LISTING_STORE_SQL`,
ranking rule, membership regex, `basket_opt.py`, prod config, CHANGELOG.md
(not an owned glob; orchestrator follow-up), ODbL about page (hr repo).

## Acceptance criterion 2 — assignment counts (from the script's stdout)

```
stores total:            5806
assigned (municipality): 3247 (55.9%)
no_coordinate:           1995
no_polygon_match:        564
with settlement:         3797
municipalities present:  416
adjacent pairs:          809
```

Cross-check against the ticket: 3,247 assigned == the ticket's "3,247 (85.2 %)"
of the 3,811 stores with coordinates (3247/3811 = 85.2 %). Every store has a
municipality or a logged reason; nothing silent. Settlements (admin_level=8)
are assigned alongside: 3,797 stores fall inside a settlement polygon.

## Acceptance criterion 1 — metric before/after

The nightly sweep scoreboard tooling (`real-user-sweep-20261210/sweep.py`)
reads prod API `127.0.0.1:8126`; this lane may not touch prod, so the live
sweep was NOT re-run. Instead `evidence/rc1-osm-313/compute_metric.py`
recomputes the metric on the sweep's own recorded outputs
(`pairs.csv`, `stores.csv`, `towns.csv` from run 20261210) plus the OSM
polygons, simulating the fix: a town's scope widens to its OSM municipality +
polygon-adjacent municipalities.

```
total_pairs:                 67380
empty_sold_nearby_before:    26137
before_rate_pct:             38.79   (ticket baseline 39.6 % — same class)
resolved_same_municipality:  7058
resolved_adjacent:           9207
resolved_total:              16265
empty_sold_nearby_after:     9872
after_rate_pct:              14.65
```

**Before 38.79 % → after 14.65 %** (−24.1 pp; 62 % of the esn pairs resolved).
Unresolved remainder: 716 town-no-municipality (town centroid outside every
admin_level=7 polygon, e.g. Zagreb which is admin_level=8 only), 6,448
store-no-municipality (store coords outside every polygon or no coords),
2,708 genuinely not adjacent (>220 m gap). The simulation is an upper bound on
the live drop (it assumes every resolved pair's nearest store is reachable
once the scope widens — true by construction since nearest_km ≤ 20).

Reproduce: `uv run python evidence/rc1-osm-313/compute_metric.py` (needs the
OSM extract at `/mnt/e/cjena/opendata/osm/extract.json` and the job-repo sweep
run at `/home/tomi/Research/jobs/2026-12-06-cjena-hr/real-user-sweep-20261210/`;
both read-only).

## Steps I could not run (named, per the brief)

- **Live nightly sweep re-run**: reads prod `:8126`; off-limits to this lane.
  The metric above is the documented simulation instead.
- **Prod DB load of the artifact**: no DDL on prod; staging `cjena_ro` is
  read-only. The artifact is a JSON file; a prod migration (table + load) is an
  orchestrator action.
- **ODbL attribution on the about page**: lives in the hr repo's web tree, not
  this crawler worktree. Follow-up for the orchestrator (see below).
- **Live endpoint wiring** (`_product_store_scope` / nearby reading the
  artifact): needs the artifact in a table + a deploy to validate end-to-end;
  the reader module and its tests are in place, the wiring is a follow-up.

## Follow-ups for the orchestrator

1. **ODbL attribution** (acceptance criterion 3): add the OpenStreetMap
   attribution line to the about page in the **cjena-hr** repo web tree
   (cross-repo; not doable from this crawler worktree). Suggested text location:
   the about/footer page; attribution must name © OpenStreetMap contributors
   and the ODbL licence.
2. **Prod migration**: load `data/osm_municipality.json` into a table (e.g.
   `cjena.osm_municipality`) and wire `service/osm_municipality.py` into
   `_product_store_scope` / the nearby lookup so town scope = settlement stores
   ∪ municipality ∪ polygon-adjacent municipalities. Then re-run the live sweep
   to confirm the metric on prod.
3. **CHANGELOG.md** entry under Unreleased (not an owned glob for this lane).
4. **Towns without store coordinates**: the settlement-centroid path
   (`osm_geo.settlement_centroid`) is implemented and tested; wiring it into
   the town registry for the 428 coordinate-less towns is part of follow-up 2.
5. **Pre-existing test failure** (not this PR's): `test_towns_117_fix.py::
   test_fixed_csv_is_a_pure_reorder_of_the_original` fails on base because the
   external live register gained a `status` column; re-evaluate the towns-117
   snapshot (the test says so explicitly).

## Verification

- `uv run pytest tests/test_osm_geo_313.py tests/test_osm_municipality_313.py` → 28 passed.
- `uv run ruff check` + `ruff format --check` on all new files → clean.
- `uv run ty check` on all new files → All checks passed.
- Full suite: `uv run pytest -q` → **2749 passed, 6 skipped, 1 failed** in 17:10.
  The single failure is PRE-EXISTING and unrelated to this PR:
  `tests/test_towns_117_fix.py::test_fixed_csv_is_a_pure_reorder_of_the_original`
  fails because the external live register
  (`/home/tomi/Research/jobs/2026-12-06-cjena-hr/data/towns.csv`, read by the
  test) gained a `status` column beyond the tolerated `non_spatial`. All my
  changes are new files; none touch towns-117 or the register. The test's own
  message says "re-evaluate the towns-117 snapshot instead of silently
  tolerating them" — an orchestrator/data follow-up, not this lane's scope.