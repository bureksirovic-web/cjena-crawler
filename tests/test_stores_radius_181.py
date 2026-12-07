"""Issue bureksirovic-web/cjena-hr#181 (S2) — GET /v2/stores/ fallback gate.

PR #14 (issue #130) added a geospatial fallback: when the mapping-first query
returns 0 rows AND the town has lat/lon, the endpoint runs an
earth_box/earth_distance query around the town centre and labels the rows
``source: "town_radius"``. The gate was ``not rows`` — but the mapping query
also returns empty when a ``chains=`` filter excludes every mapped store, or
when ``radius_km`` excludes them. So e.g. Zagreb + chains=X (X has no Zagreb
mapping) returned X's stores up to 50 km away labelled ``town_radius``,
contradicting the docstring ("when and only when … no mapping rows").

Fix: mapping existence is checked INDEPENDENTLY of the filters (an EXISTS
flag computed on the town row), so the fallback fires only for towns with
genuinely zero ``cjena.store_town`` rows.

Test layers:
- Offline (FakePool, no DB): the bug case (filter empties the mapping query
  while mapping rows exist → NO fallback), the PR #14 regression (unmapped
  town with coords → fallback still runs), and the no-coords case. The
  offline layer also asserts the fallback query's SPATIAL WHERE clause and
  bound parameters (issue #43), so broken spatial SQL fails offline.
- Live DB (``client``/``dbq`` fixtures, seeded cjena_api_test by default):
  the same three cases against real Postgres, with the town/chain picks
  computed dynamically from the mapping so no fixture is hardcoded.
  ``CJENA_REQUIRE_V2_DB=1`` turns a missing DSN into a failure;
  ``TEST_DB=cjena`` points the suite at the live read-only cjena DB.
  Issue #43: cjena_api_test ships 0/2396 stores with lat/lon (measured
  2026-12-07) and cjena_ro is SELECT-only, so the suite cannot seed
  earth_point rows there. The live fallback test therefore skips LOUDLY
  (reason names the missing seed) when the DB genuinely has no in-radius
  stores, instead of passing vacuously on an empty row list.

The fallback SQL shape itself (earth_box/earth_distance on real Postgres) is
additionally proven via psql and archived in evidence/stores-radius-181/,
and offline + seeded-DB in tests/test_radius_spatial.py (issue #43).
"""

from __future__ import annotations

from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

STORES_URL = "/v2/stores/"


class FakePool:
    """In-memory stand-in for the read-only v2 pool (same dispatch shape as
    tests/test_api_basket_plan.py): ``fetchrow`` answers the town query,
    ``fetch`` answers the mapping query (``cjena.store_town``) and the
    geospatial fallback (``public.stores``). Records every SQL string."""

    def __init__(
        self,
        *,
        town: dict[str, Any] | None = None,
        stores: list[dict[str, Any]] | None = None,
        radius_stores: list[dict[str, Any]] | None = None,
    ) -> None:
        self.town = town
        self.stores = stores or []
        self.radius_stores = radius_stores or []
        self.queries: list[str] = []
        # (sql, args) pairs — issue #43: the bound parameters let offline
        # tests assert the radius/lat/lon slots, not just the SQL text.
        self.calls: list[tuple[str, tuple[Any, ...]]] = []

    async def fetchrow(self, sql: str, *args: Any):
        self.queries.append(sql)
        self.calls.append((sql, args))
        if "FROM cjena.towns" in sql:
            return dict(self.town) if self.town else None
        return None

    async def fetch(self, sql: str, *args: Any):
        self.queries.append(sql)
        self.calls.append((sql, args))
        if "FROM cjena.store_town" in sql:
            return [dict(r) for r in self.stores]
        if "FROM public.stores" in sql:
            # checked AFTER store_town: the mapping query JOINs public.stores too
            return [dict(r) for r in self.radius_stores]
        return []


TOWN_MAPPED: dict[str, Any] = {
    "id": 1,
    "slug": "zagreb",
    "name": "Zagreb",
    "municipality": None,
    "county": None,
    "lat": 45.81,
    "lon": 15.98,
}

TOWN_NO_MAPPING: dict[str, Any] = {
    "id": 7,
    "slug": "gornji-bogicevci",
    "name": "Gornji Bogićevci",
    "municipality": None,
    "county": None,
    "lat": 45.25944,
    "lon": 17.23611,
}

TOWN_NO_COORDS: dict[str, Any] = {
    "id": 8,
    "slug": "tekic",
    "name": "Tekić",
    "municipality": None,
    "county": None,
    "lat": None,
    "lon": None,
}


def _radius_store(sid: int, chain: str, code: str, dist_m: float) -> dict[str, Any]:
    return {
        "store_id": sid,
        "chain_code": chain,
        "store_code": code,
        "store_type": None,
        "address": "Some street 1",
        "city": "Zagreb",
        "zipcode": "10000",
        "lat": 45.82,
        "lon": 15.99,
        "distance_m": dist_m,
    }


@pytest.fixture
def api(monkeypatch):
    """Return a callable building a TestClient backed by a FakePool."""
    import service.routers.v2 as v2mod
    from service.config import settings
    from service.ratelimit import SlidingWindowRateLimiter

    # The router-level limiter is built at import time; give tests headroom.
    monkeypatch.setattr(v2mod, "_limiter", SlidingWindowRateLimiter(1_000_000))

    def _client(pool: FakePool) -> TestClient:
        # _v2db() resolves settings.get_v2_db() per request — patch the getter.
        monkeypatch.setattr(settings, "get_v2_db", lambda: pool)
        app = FastAPI()
        # Mount exactly as service/main.py does (prefix="/v2").
        app.include_router(v2mod.router, prefix="/v2")
        return TestClient(app)

    return _client


# ---------------------------------------------------------------------------
# 1. The #181 bug: a chains=/radius_km filter that excludes every mapped
#    store must NOT trigger the geospatial fallback.
# ---------------------------------------------------------------------------


def test_chain_filter_excluding_every_mapped_store_does_not_fall_back(api):
    # The town HAS mapping rows (town_has_mapping True) but the chains=
    # filter empties the mapping query. Pre-#181 the endpoint fell back and
    # returned the far-away stores below labelled "town_radius".
    # Falsification: without the fix this returns source "town_radius" and
    # count 2; with it, the filtered (empty) result stands.
    pool = FakePool(
        town={**TOWN_MAPPED, "town_has_mapping": True},
        stores=[],  # chains filter excluded every mapped store
        radius_stores=[
            _radius_store(901, "spar", "S9", 41_000.0),
            _radius_store(902, "plodine", "P1", 47_000.0),
        ],
    )
    r = api(pool).get("/v2/stores/?town=zagreb&chains=spar")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["count"] == 0
    assert body["stores"] == []
    assert body["source"] == "store_town"
    assert body["radius_applied_km"] is None
    # Exactly two queries: the town (+EXISTS flag) and the mapping query.
    # No fallback query ran.
    assert len(pool.queries) == 2
    assert "town_has_mapping" in pool.queries[0]


def test_radius_filter_excluding_every_mapped_store_does_not_fall_back(api):
    # Same bug via radius_km: mapping rows exist, but none is within the
    # requested radius → the filtered (empty) result stands, no fallback.
    pool = FakePool(
        town={**TOWN_MAPPED, "town_has_mapping": True},
        stores=[],  # radius filter excluded every mapped store
        radius_stores=[_radius_store(901, "spar", "S9", 3_000.0)],
    )
    r = api(pool).get("/v2/stores/?town=zagreb&radius_km=0.5")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["count"] == 0
    assert body["stores"] == []
    assert body["source"] == "store_town"
    assert body["radius_km"] == 0.5
    assert body["radius_applied_km"] == 0.5
    assert len(pool.queries) == 2


# ---------------------------------------------------------------------------
# 2. PR #14 regression: an UNMAPPED town with coords still gets the radius
#    fallback (the #130 feature must keep working after the #181 gate).
# ---------------------------------------------------------------------------


def test_unmapped_town_with_coords_still_falls_back(api):
    pool = FakePool(
        town={**TOWN_NO_MAPPING, "town_has_mapping": False},
        stores=[],  # no store_town rows for this town
        radius_stores=[
            _radius_store(101, "plodine", "P1", 3_200.0),
            _radius_store(102, "konzum", "K2", 8_700.0),
        ],
    )
    r = api(pool).get("/v2/stores/?town=gornji-bogicevci&radius_km=40")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["count"] == 2
    assert body["source"] == "town_radius"
    assert body["radius_applied_km"] == 40
    assert [s["store_id"] for s in body["stores"]] == [101, 102]
    # Three queries: town (+flag), the mapping query (empty), the fallback.
    assert len(pool.queries) == 3
    assert "earth_box" in pool.queries[2]


def test_unmapped_town_without_radius_uses_max_radius(api):
    pool = FakePool(
        town={**TOWN_NO_MAPPING, "town_has_mapping": False},
        stores=[],
        radius_stores=[_radius_store(101, "plodine", "P1", 1_000.0)],
    )
    r = api(pool).get("/v2/stores/?town=gornji-bogicevci")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["source"] == "town_radius"
    assert body["radius_km"] is None  # as requested
    assert body["radius_applied_km"] == 50.0  # MAX_RADIUS_KM
    assert body["count"] == 1


def test_fallback_sql_shape_is_spatial_offline(api):
    """Issue #43 companion assertion: the offline layer must be able to FAIL
    on broken spatial SQL. The FakePool used to return pre-canned lists
    regardless of the WHERE clause; this test asserts the fallback query's
    full spatial WHERE clause and the bound parameters the router issued —
    a dropped earth_box/earth_distance, a swapped radius/lat slot or a
    missing NULL guard fails here, with no DB in sight. The seeded-DB and
    math layers live in tests/test_radius_spatial.py."""
    pool = FakePool(
        town={**TOWN_NO_MAPPING, "town_has_mapping": False},
        stores=[],
        radius_stores=[],
    )
    r = api(pool).get("/v2/stores/?town=gornji-bogicevci&radius_km=40")
    assert r.status_code == 200, r.text
    assert len(pool.calls) == 3  # town (+flag), mapping (empty), fallback
    sql = pool.calls[2][0]
    assert "s.earth_point IS NOT NULL" in sql, sql
    assert "s.earth_point && earth_box(ll_to_earth($2, $3), $1)" in sql, sql
    assert "earth_distance(s.earth_point, ll_to_earth($2, $3)) <= $1" in sql, sql
    args = pool.calls[2][1]
    # ($1 radius in metres, $2/$3 town centre, $4 chain filter, $5/$6 page)
    assert args[0] == 40_000.0, args
    assert args[1] == 45.25944, args
    assert args[2] == 17.23611, args


# ---------------------------------------------------------------------------
# 3. A town WITHOUT coordinates never falls back (no centre to radius around)
#    and answers with the filtered (empty) result.
# ---------------------------------------------------------------------------


def test_town_without_coords_returns_empty_without_fallback(api):
    pool = FakePool(
        town={**TOWN_NO_COORDS, "town_has_mapping": False},
        stores=[],
        radius_stores=[_radius_store(901, "spar", "S9", 100.0)],
    )
    r = api(pool).get("/v2/stores/?town=tekic")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["count"] == 0
    assert body["stores"] == []
    assert body["source"] == "store_town"
    # Town query + mapping query only; the fallback cannot run without coords.
    assert len(pool.queries) == 2


def test_town_without_coords_with_radius_is_422(api):
    pool = FakePool(town={**TOWN_NO_COORDS, "town_has_mapping": False}, stores=[])
    r = api(pool).get("/v2/stores/?town=tekic&radius_km=5")
    assert r.status_code == 422, r.text
    assert "no coordinates" in r.json()["detail"]


# ---------------------------------------------------------------------------
# 4. Live-DB layer: the same three cases against real Postgres (cjena_api_test
#    by default, cjena with TEST_DB=cjena). Towns/chains are picked
#    dynamically from the mapping — no hardcoded fixture.
# ---------------------------------------------------------------------------


def test_live_mapped_town_with_excluding_chain_returns_empty_no_fallback(client, dbq):
    """AC1: a town with mapping rows + a chains= filter for a chain that is
    NOT mapped to that town → 0 results, source NOT "town_radius"."""
    # A town that genuinely has mapping rows (joined to chains+stores, so the
    # mapping query would return >0 rows without the chain filter) AND
    # coordinates (so the buggy gate ``not rows and coords`` would fall back).
    town_rows = dbq(
        """
        SELECT st.town_slug AS town
        FROM cjena.store_town st
        JOIN cjena.towns t ON t.slug = st.town_slug
        JOIN public.chains c ON c.code::text = st.chain_code
        JOIN public.stores s ON s.chain_id = c.id AND s.code::text = st.store_code
        WHERE t.lat IS NOT NULL AND t.lon IS NOT NULL
        GROUP BY st.town_slug
        ORDER BY count(*) DESC, st.town_slug
        LIMIT 1
        """
    )
    assert town_rows, "no town with mapping rows + coords in this DB"
    town = town_rows[0]["town"]
    coords = dbq("SELECT lat, lon FROM cjena.towns WHERE slug = $1", town)[0]

    # Prefer a chain whose stores the FALLBACK would have returned near the
    # town (makes the bug observable in row counts, not just in `source`);
    # fall back to any chain that is not mapped to the town.
    chain_rows = dbq(
        """
        SELECT c.code::text AS chain
        FROM public.chains c
        WHERE NOT EXISTS (
            SELECT 1 FROM cjena.store_town st
            WHERE st.town_slug = $1 AND st.chain_code = c.code::text
        )
        ORDER BY c.code
        LIMIT 25
        """,
        town,
    )
    assert chain_rows, f"every chain is mapped to {town} — cannot build the case"
    chain = next(
        (
            r["chain"]
            for r in chain_rows
            if dbq(
                """
                SELECT 1
                FROM public.stores s
                WHERE s.chain_id = (SELECT id FROM public.chains WHERE code::text = $1)
                  AND s.earth_point IS NOT NULL
                  AND s.earth_point && earth_box(ll_to_earth($2, $3), 50000)
                  AND earth_distance(s.earth_point, ll_to_earth($2, $3)) <= 50000
                LIMIT 1
                """,
                r["chain"],
                coords["lat"],
                coords["lon"],
            )
        ),
        chain_rows[0]["chain"],
    )

    r = client.get(f"{STORES_URL}?town={town}&chains={chain}")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["town"] == town
    assert body["count"] == 0, (
        f"{town} + chains={chain} leaked fallback stores: "
        f"{[s['store_code'] for s in body['stores']][:5]}"
    )
    assert body["stores"] == []
    # The discriminating assertion: pre-#181 this was "town_radius".
    assert body["source"] == "store_town", body["source"]
    assert body["radius_applied_km"] is None


def test_live_unmapped_town_with_coords_falls_back(client, dbq):
    """AC2 (PR #14 regression): a town with coords but zero mapping rows →
    the radius fallback still runs (source "town_radius")."""
    town_rows = dbq(
        """
        SELECT t.slug
        FROM cjena.towns t
        WHERE t.lat IS NOT NULL AND t.lon IS NOT NULL
          AND NOT EXISTS (
              SELECT 1 FROM cjena.store_town st WHERE st.town_slug = t.slug
          )
        ORDER BY t.slug
        LIMIT 1
        """
    )
    if not town_rows:
        pytest.skip(
            "no town with coords and zero mapping rows in this DB — "
            "rerun with TEST_DB=cjena for the live proof"
        )
    town = town_rows[0]["slug"]
    r = client.get(f"{STORES_URL}?town={town}&radius_km=50")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["town"] == town
    assert body["source"] == "town_radius", (
        "unmapped town with coords did not fall back — PR #14 regression"
    )
    assert body["radius_km"] == 50
    assert body["radius_applied_km"] == 50
    if not body["stores"]:
        # Issue #43: cjena_api_test ships 0/2396 stores with lat/lon
        # (measured 2026-12-07), so the fallback runs but returns 0 rows and
        # the distance assertions below would be vacuous. Measure whether
        # the DB genuinely lacks in-radius stores; cjena_ro is SELECT-only
        # (seeded via sudo -u postgres), so the suite cannot seed
        # earth_point rows into cjena_api_test — skip LOUDLY with the
        # missing seed named instead of passing silently. Offline spatial
        # coverage: test_fallback_sql_shape_is_spatial_offline above and
        # tests/test_radius_spatial.py (SQL capture, math, seeded DB).
        coords = dbq("SELECT lat, lon FROM cjena.towns WHERE slug = $1", town)[0]
        in_radius = int(
            dbq(
                """
                SELECT count(*) AS n
                FROM public.stores s
                WHERE s.earth_point IS NOT NULL
                  AND s.earth_point && earth_box(ll_to_earth($1, $2), 50000)
                  AND earth_distance(s.earth_point, ll_to_earth($1, $2)) <= 50000
                """,
                coords["lat"],
                coords["lon"],
            )[0]["n"]
        )
        if in_radius == 0:
            pytest.skip(
                f"missing seed: DB has no store with earth_point within "
                f"50 km of {town} (cjena_api_test measured 0/2396 stores "
                f"with lat/lon on 2026-12-07; cjena_ro is SELECT-only so "
                f"the suite cannot seed it) — fallback rows cannot be "
                f"verified live here; offline coverage: "
                f"test_fallback_sql_shape_is_spatial_offline and "
                f"tests/test_radius_spatial.py"
            )
        pytest.fail(
            f"fallback returned 0 rows for {town} but {in_radius} stores "
            f"have earth_point within 50 km — spatial SQL regression"
        )
    for s in body["stores"]:
        assert s["distance_m"] is not None
        assert s["distance_m"] <= 50_000.0 + 1.0, s


def test_live_town_without_coords_returns_empty_no_fallback(client, dbq):
    """AC3: a town without coords and without mapping rows → empty result,
    source "store_town", no fallback."""
    town_rows = dbq(
        """
        SELECT t.slug
        FROM cjena.towns t
        WHERE (t.lat IS NULL OR t.lon IS NULL)
          AND NOT EXISTS (
              SELECT 1 FROM cjena.store_town st WHERE st.town_slug = t.slug
          )
        ORDER BY t.slug
        LIMIT 1
        """
    )
    if not town_rows:
        pytest.skip(
            "no town without coords and zero mapping rows in this DB — "
            "rerun with TEST_DB=cjena for the live proof"
        )
    town = town_rows[0]["slug"]
    r = client.get(f"{STORES_URL}?town={town}")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["town"] == town
    assert body["count"] == 0
    assert body["stores"] == []
    assert body["source"] == "store_town"
    # radius_km on a coords-less town is a 422 (pre-existing behaviour).
    r2 = client.get(f"{STORES_URL}?town={town}&radius_km=5")
    assert r2.status_code == 422, r2.text
