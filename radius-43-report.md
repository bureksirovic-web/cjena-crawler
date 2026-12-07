# radius-43 report — issue #43 (F36, S2): make radius/spatial SQL testable offline

Lane: `radius-43` (branch `lane/radius-43`, worktree `/home/tomi/worktrees/cjena-crawler/radius-43`).
Issue: bureksirovic-web/cjena-crawler#43 — "Radius/storeless-town tests skip on
cjena_api_test (0/2396 stores with earth_point), and offline FakePool stubs
ignore the earth_box/earth_distance WHERE clause and return pre-canned lists —
broken spatial SQL cannot fail offline tests."

Tests-only lane: no production code touched.

## What was delivered

### 1. `tests/test_radius_spatial.py` (new, 11 tests, all RUN — 0 skips locally)

Three layers, each able to fail on broken spatial SQL:

- **SQL capture (no DB, always runs).** The real router code runs against a
  recording pool; tests assert the SQL text and bound parameters the router
  actually issued:
  - GET /v2/stores/ mapping query with `radius_km`: clause
    `s.earth_point IS NOT NULL AND s.earth_point && earth_box(ll_to_earth($4, $5), $3)
    AND earth_distance(s.earth_point, ll_to_earth($4, $5)) <= $3`, radius bound
    as metres at `$3` (`radius_km=15` → `15000.0`), full arg tuple asserted.
  - Mapping query without radius: clause still present, `$3` bound to `None`
    (NULL guard `($3::double precision IS NULL OR ...)`).
  - #181 geospatial fallback: `earth_box(ll_to_earth($2, $3), $1)` /
    `earth_distance(...) <= $1`, args `(radius_m, town_lat, town_lon, chain,
    limit, offset)` asserted exactly.
  - #130 plan widening: 15 km then 30 km rounds, radius at `$1`, centre at
    `$2/$3`, cap at `$4` (`MAX_STORES_PER_TOWN`), `radius_widened` true only
    on the second round.
  - v1 `PostgresDatabase.filter_stores`: dynamic param-counter clause
    `earth_distance(s.earth_point, ll_to_earth($1, $2)) <= $3` shifts to
    `$2/$3/$4` with a chain filter; km→metres binding asserted.
  - **Teeth test**: feeds `assert_spatial_shape` three broken SQL shapes
    (dropped predicate, swapped radius/lat slots, missing NULL guard) and
    shows it raises — the falsification runs inside the suite, offline.
- **Pure filter math (no DB, always runs).** Synthetic coordinates under the
  earthdistance sphere model (R = 6378137 m): 9 km inside a 15 km radius,
  20 km outside. The model is pinned against a value MEASURED on the DB
  (0.09° latitude = 10018.80 m via `earth_distance`; haversine R=6378137
  agrees within 0.05 m; R=6371000 would be ~11 m off — wrong for this DB).
- **Seeded real-Postgres execution (runs when local postgres is reachable;
  loud visible skip otherwise, fail-closed under `CJENA_REQUIRE_DB=1`).**
  A scratch DB via `tests/_db_provision.provision_scratch(with_schema=True)`
  gets the real `service/db/psql.sql` schema (earth_point GENERATED column +
  GiST index + earthdistance), is seeded (as postgres superuser) with stores
  at exactly 9 km / 20 km / no-coords from a town centre, and the router
  queries it end to end:
  - fallback at 15 km returns only the 9 km store (20 km and NULL excluded),
    measured `distance_m ≈ 9000`; at 25 km the 20 km store joins — the
    boundary moves with the bound parameter.
  - mapping query with `radius_km=15` excludes out-of-radius and
    NULL-earth_point stores; without radius all mapped stores return and
    `distance_m` is None for the NULL row.
  - plan widening on a storeless town finds the geocoded store through the
    real earth_point column.

  The cjena-schema stand-in (`cjena.towns`/`cjena.store_town`) carries only
  the columns the router queries; it proves SPATIAL behaviour on real
  earth_point rows, not the register schema (the conftest `client`/`dbq`
  live tests remain the schema-faithful proof). This is stated in the module
  docstring.

### 2. `tests/test_stores_radius_181.py` (modified, no assertion weakened)

- **Loud skip**: `test_live_unmapped_town_with_coords_falls_back` previously
  passed vacuously on cjena_api_test (fallback ran, returned 0 rows, the
  distance loop was empty). It now measures via `dbq` whether the DB has any
  store with earth_point within 50 km of the picked town:
  - 0 in-radius → `pytest.skip` with a reason naming the missing seed
    ("cjena_api_test measured 0/2396 stores with lat/lon on 2026-12-07;
    cjena_ro is SELECT-only so the suite cannot seed it") and pointing at
    the offline coverage;
  - >0 in-radius but 0 rows returned → hard `pytest.fail` (real regression).
  Verified skip reason output: see `evidence/radius-43/offline-tests.log`.
- **Companion offline assertion**: new
  `test_fallback_sql_shape_is_spatial_offline` asserts the fallback query's
  full spatial WHERE clause and bound parameters (`radius_km=40` →
  `40000.0` at `$1`, town centre at `$2/$3`) — the file's offline layer can
  now fail on broken spatial SQL. FakePool gained a `calls` list of
  `(sql, args)` (additive; `queries` unchanged, existing assertions intact).
- Module docstring updated to describe both changes.

### Why seeding cjena_api_test itself is infeasible (measured)

- `cjena_ro`: `has_table_privilege('cjena_ro','public.stores','INSERT')` =
  false, SELECT = true; `default_transaction_read_only=on`; a temp-table
  CREATE is refused ("cannot execute CREATE TABLE in a read-only
  transaction") even though `BEGIN READ WRITE` opens.
- Scratch DB via `_db_provision` (used by the new seeded layer) is the only
  seedable database available to tests; it requires the private role to get
  SELECT grants, which the seed SQL does as postgres superuser.
- CI has no postgres service, so the seeded layer skips there by design
  (visible skip; `CJENA_REQUIRE_DB=1` fails closed) — same policy as the
  existing live-DB tests.

## Acceptance (from worktree root)

- `uv run --frozen ruff check` — All checks passed.
- `uv run --frozen ruff format --check` — 47 files already formatted.
- `uv run --frozen ty check` — All checks passed.
- `uv run --frozen pytest -q -o addopts=` — **744 passed, 6 skipped**
  (baseline before this lane: 733 passed, 5 skipped; +11 new spatial tests,
  +1 companion test, +1 loud skip replacing a vacuous pass).
- New offline tests RUN, not skip: `tests/test_radius_spatial.py` 11/11
  passed locally (seeded layer included — local postgres reachable via
  `sudo -u postgres`).

The 6 remaining skips: 4 × `tests/test_plan_radius_130.py:440` and 1 ×
`tests/test_town_filter.py:97` (neither file owned by this lane; both already
skip with measured reasons), plus the 1 new loud skip in
`tests/test_stores_radius_181.py` required by the issue.

## Evidence

- `evidence/radius-43/acceptance.log` — ruff/format/ty/pytest outputs.
- `evidence/radius-43/measurements.log` — 0/2396 stores with lat/lon, 6392
  towns with coords, earth_distance model check, cjena_ro grant check.
- `evidence/radius-43/offline-tests.log` — verbose run of both touched test
  files, including the loud skip reason.

## Data clearance

Public code and synthetic coordinates only. No live API (:8123), no :3210,
no restarts. Scratch DB/role are per-run unique and dropped on teardown
(verified: no `cjena_scratch*` roles/databases left after the run).

## Blockers

None.

## Addendum (lead instruction, post lane-done)

The lane tool titles the PR "Fixes bureksirovic-web/cjena-hr#43" but issue
#43 lives in bureksirovic-web/cjena-crawler. After `lane-done` creates the
PR, run:

```
gh pr edit <N> -R bureksirovic-web/cjena-crawler --body "<body with first line
Fixes bureksirovic-web/cjena-crawler#43, rest unchanged>"
```

(Precedent: crawler PR #46.) Result recorded below once executed.

- PR body correction: DONE — lane-done titled PR #51
  "Fixes bureksirovic-web/cjena-hr#43"; ran
  `gh pr edit 51 -R bureksirovic-web/cjena-crawler --body ...` with first
  line "Fixes bureksirovic-web/cjena-crawler#43" and the rest of the
  original body unchanged (verified via `gh pr view 51`). PR:
  https://github.com/bureksirovic-web/cjena-crawler/pull/51, CI green.