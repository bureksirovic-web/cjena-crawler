# stores-radius-181 — Fix GET /v2/stores/ town_radius fallback gate (bureksirovic-web/cjena-hr#181, S2)

Lane `lane/stores-radius-181`, base `gh/main` 525c3e1. Verdict: **DONE** — all checks green, CI awaited via `lane-done --wait`.

## Issue

PR #14 (issue #130) added a geospatial fallback to `GET /v2/stores/`: when the
mapping-first query returned 0 rows AND the town had lat/lon, the endpoint ran
an `earth_box`/`earth_distance` query around the town centre and labelled the
rows `source: "town_radius"`. Two defects:

1. **Wrong gate condition.** The fallback fired on `not rows`, but the mapping
   query also returns empty when a `chains=` filter excludes every mapped
   store, or when `radius_km` excludes them. Live example (verified against
   the real cjena DB): `?town=zagreb&chains=trgocentar` — Zagreb has 713
   mapping rows, trgocentar has none of them, but trgocentar has 89 stores
   within 50 km of Zagreb, so the old code returned those 89 far-away stores
   labelled `source:"town_radius"`, contradicting the docstring ("when and
   only when … no mapping rows").
2. **Fallback SQL never exercised on real Postgres.** The #130 fallback was
   only covered through FakePool; no test ran the `earth_box`/`earth_distance`
   SQL shape against a real database.

## Fix (service/routers/v2.py, stores endpoint only)

- The stores endpoint now resolves the town with an inline query that adds an
  `EXISTS (SELECT 1 FROM cjena.store_town st WHERE st.town_slug = t.slug) AS
  town_has_mapping` flag — computed **independently of the chains=/radius_km
  filters** (the issue's proposed fix). The shared `_resolve_town` helper and
  the search paths (#16 threshold override, #128 tiering) are untouched.
- The fallback condition is now
  `not rows and coords and not town_row.get("town_has_mapping")`: a filter
  that merely excludes every mapped store leaves the filtered (empty) result
  standing with `source:"store_town"`; only a town with genuinely zero mapping
  rows falls back. A pool that does not provide the flag (in-memory test
  doubles) is treated as unmapped, preserving the #130 behaviour for them —
  this keeps the existing FakePool tests (including the `len(queries) == 3`
  assertion in tests/test_api_basket_plan.py) green without modification.
- Docstring and comments updated to match behaviour exactly (issue #181
  paragraph added; the "only when … no mapping rows" claim is now true).
- `idx_store_town_town` (btree on town_slug) exists on the live DB, so the
  EXISTS flag is an index probe; the fallback SQL keeps the GiST-compatible
  `earth_box`+`earth_distance` form (EXPLAIN archived: Bitmap Index Scan on
  `idx_stores_earth_point`).

## Tests (tests/test_stores_radius_181.py — new, 9 tests)

Offline (FakePool, no DB): chain-filter-excludes-everything → no fallback;
radius-filter-excludes-everything → no fallback; unmapped town with coords →
fallback still runs (PR #14 regression, with and without radius_km); town
without coords → empty, no fallback; town without coords + radius_km → 422.

Live DB (real Postgres via the `client`/`dbq` fixtures; town/chain picks
computed dynamically from the mapping, no hardcoded fixtures):
- AC1: town with mapping rows + coords + a chain NOT mapped to it → count 0,
  `source == "store_town"` (the discriminating assertion; pre-fix it was
  `"town_radius"`).
- AC2: town with coords and zero mapping rows → `source == "town_radius"`,
  every returned store within the radius (PR #14 regression on real Postgres —
  this also closes defect 2: the fallback SQL now runs in tests against a real
  database).
- AC3: town without coords and zero mapping rows → count 0,
  `source == "store_town"`, no fallback; `radius_km` on it → 422.

**Falsification** (evidence/stores-radius-181/falsification-without-fix.log):
with the v2.py fix stashed, exactly the 3 bug tests FAIL (3 failed, 6 passed);
with the fix, 9 passed. The tests are not vacuous.

## Acceptance criteria — each with its proving command

1. **Zagreb + chains filter for a chain without Zagreb mapping → 0 results,
   source not "town_radius".**
   - Test: `TEST_DB=cjena CJENA_REQUIRE_V2_DB=1 uv run --frozen pytest
     tests/test_stores_radius_181.py::test_live_mapped_town_with_excluding_chain_returns_empty_no_fallback -q`
     → PASSED (picks the town with the most mapped rows + coords and a chain
     unmapped to it; on live cjena this is Zagreb + trgocentar, which the old
     code answered with 89 far-away stores). Also PASSED on cjena_api_test in
     the full-suite run.
   - Live-DB query proof: evidence/stores-radius-181/live-db-ac1-zagreb-chains-filter.log —
     Zagreb has 713 mapping rows; the endpoint's new town query returns
     `town_has_mapping = t`; the endpoint's mapping query with
     `chains=ANY('{trgocentar}')` returns 0 rows; the old fallback SQL would
     have returned 89 stores.
2. **A town with coords but zero mapping rows → radius fallback still works
   (PR #14 regression).**
   - Test: `TEST_DB=cjena CJENA_REQUIRE_V2_DB=1 uv run --frozen pytest
     tests/test_stores_radius_181.py::test_live_unmapped_town_with_coords_falls_back -q`
     → PASSED (source `town_radius`, all distances ≤ 50 km). Offline
     equivalent: `test_unmapped_town_with_coords_still_falls_back` and
     `test_unmapped_town_without_radius_uses_max_radius` → PASSED. Existing
     #130 FakePool tests in tests/test_api_basket_plan.py still pass unmodified.
   - Live-DB fallback-SQL proof: evidence/stores-radius-181/live-db-fallback-sql-shape.log —
     the endpoint's exact fallback SQL (PREPAREd with the same parameter
     order) run against real cjena for gornji-bogicevci (0 mapping rows,
     coords 45.25944/17.23611) returns real stores ordered by distance
     (closest 217 m); EXPLAIN shows Bitmap Index Scan on idx_stores_earth_point.
3. **Full project checks green** — outputs in evidence/stores-radius-181/checks.log:
   - `uv run --frozen ruff check` → All checks passed!
   - `uv run --frozen ruff format --check` → 112 files already formatted
   - `uv run --frozen ty check` → All checks passed!
   - `uv run --frozen pytest -q -o addopts=` → **616 passed, 1 skipped** (the
     skip is the pre-existing, documented cjena_api_test geo-data skip in
     tests/test_town_filter.py:97; it passes on the live DB — see
     evidence/stores-radius-181/live-cjena-test-runs.log: 34 passed for
     test_town_filter.py + test_api_basket_plan.py with TEST_DB=cjena).
   - lane check command (`uv run --frozen ruff check && uv run --frozen pytest
     -q -o addopts=`) green at lane-done time.

## Evidence (evidence/stores-radius-181/)

- checks.log — ruff check, ruff format --check, ty check, full pytest outputs.
- live-db-ac1-zagreb-chains-filter.log — AC1 live-DB query proof (psql, cjena_ro).
- live-db-fallback-sql-shape.log — fallback earth_box/earth_distance SQL + EXPLAIN on real Postgres (defect 2).
- live-cjena-test-runs.log — new + existing stores tests against live cjena (read-only).
- falsification-without-fix.log — the 3 bug tests fail without the fix, pass with it.

Data: public supermarket data only (cjena_ro read-only, `sudo systemd-creds
decrypt /etc/cjena/ro-db-password.cred`).

## Owned files touched

- service/routers/v2.py — stores endpoint only (docstring, town query, fallback gate, comments).
- tests/test_stores_radius_181.py — new.
- stores-radius-181-report.md, evidence/stores-radius-181/*.

Do-not-touch respected: search paths (#16/#128 code) untouched; `_resolve_town`
helper unchanged (still used by search/basket endpoints).

## Rollback

`git revert` the lane commit (or redeploy base 525c3e1); the change is additive
behaviour gating, no schema/migration impact.