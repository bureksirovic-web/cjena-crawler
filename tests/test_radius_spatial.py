"""Issue bureksirovic-web/cjena-crawler#43 (F36, S2) — spatial radius SQL
must be provable offline.

Claim under fix (issue #43): the radius/storeless-town tests skip on
cjena_api_test (measured 0/2396 stores with earth_point, 2026-12-07), and
the offline FakePool stubs dispatch on table names and return pre-canned row
lists — they never look at the WHERE clause. So a router that drops
``earth_box``/``earth_distance`` from its radius query, binds the radius to
the wrong ``$n`` slot, or forgets the ``IS NOT NULL`` guard still passes
every offline test: broken spatial SQL cannot fail offline.

This file closes the gap in three layers:

1. SQL capture (always runs, no DB): the REAL router code runs against a
   recording pool, and the tests assert on the SQL text and the bound
   parameters the router actually issued — the spatial WHERE clause
   (``IS NOT NULL``, ``&&``, ``earth_box``, ``earth_distance``,
   ``ll_to_earth``) and the radius/lat/lon parameter slots. A regression in
   any of those fails here, with no DB in sight. Covers the
   GET /v2/stores/ mapping query (with and without ``radius_km``), the #181
   geospatial fallback query, the #130 basket-plan widening queries, and the
   v1 ``Database.filter_stores`` geolocation filter.
2. Pure filter math (always runs, no DB): synthetic coordinates under the
   earthdistance spherical model (R = 6378137 m) — a store 9 km from the
   centre is inside a 15 km radius, a store 20 km away is not. The model is
   pinned against a value MEASURED on the DB (0.09 deg of latitude =
   10018.80 m via ``earth_distance(ll_to_earth(...), ll_to_earth(...))``,
   measured 2026-12-07; haversine with R=6378137 agrees within 0.05 m,
   while R=6371000 would be ~11 m off per 0.09 deg — wrong for this DB).
3. Seeded real-Postgres execution (runs when a local postgres is reachable
   via ``sudo -u postgres``; visible skip otherwise, fail-closed under
   ``CJENA_REQUIRE_DB=1``): a scratch DB is provisioned with the real
   ``service/db/psql.sql`` schema (earth_point generated column + GiST
   index + earthdistance), seeded with stores at exactly the distances from
   layer 2, and the router queries it end to end — proving the spatial
   WHERE clauses filter real earth_point rows at the radius boundary.

Why not seed cjena_api_test itself: measured 2026-12-07 — cjena_ro holds
SELECT-only grants and ``default_transaction_read_only=on``, so the suite
cannot INSERT/UPDATE public.stores there (``BEGIN READ WRITE`` opens, but
no write grants exist; a temp-table CREATE is refused). A scratch DB via
``tests/_db_provision.provision_scratch(with_schema=True)`` is the only
seedable database available to tests, and that is what layer 3 uses. The
loud skip in tests/test_stores_radius_181.py names this same fact.

The cjena-schema stand-in created in the scratch DB (cjena.towns /
cjena.store_town) carries only the columns the router queries; it proves
the SPATIAL behaviour on real earth_point rows, not the register schema —
the conftest ``client``/``dbq`` live tests stay the schema-faithful proof.

Data clearance: public code + synthetic coordinates only. Never touches the
live API (:8123), the live cjena DB, or :3210; the scratch DB and role are
dropped on teardown.
"""

from __future__ import annotations

import asyncio
import math
import subprocess
from contextlib import asynccontextmanager
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from service.db.psql import PostgresDatabase
from service.db.ro import ReadOnlyDatabase
from tests._db_provision import deprovision, provision_scratch, require_local_postgres

# --- earthdistance model ---------------------------------------------------

# earthdistance computes great-circle distance on a sphere with the
# equatorial radius, in metres.
EARTH_RADIUS_M = 6378137.0

# MEASURED 2026-12-07 on cjena_api_test (postgres superuser):
#   SELECT earth_distance(ll_to_earth(45.81,15.98), ll_to_earth(45.90,15.98))
#   -> 10018.80 m.
# Haversine with R=6378137 gives 10018.75 m (agrees within 0.05 m);
# R=6371000 gives 10007.5 m — ~11 m off per 0.09 deg, wrong for this DB.
MEASURED_EARTH_DISTANCE_M = 10018.80


def haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Great-circle distance in metres on the earthdistance sphere model."""
    r = EARTH_RADIUS_M
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = p2 - p1
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


# --- seed geometry (used by layers 2 and 3) --------------------------------

TOWN_CENTER_LAT = 45.81
TOWN_CENTER_LON = 15.98

# Metres per degree of latitude on the sphere (exact along a meridian).
_M_PER_DEG = math.pi / 180.0 * EARTH_RADIUS_M

# Synthetic stores for the seeded layer: 9 km and 20 km north of the centre
# (same longitude, so the meridian distance is exact under the model).
SEED_NEAR_LAT = TOWN_CENTER_LAT + 9_000.0 / _M_PER_DEG
SEED_FAR_LAT = TOWN_CENTER_LAT + 20_000.0 / _M_PER_DEG


# --- layer 2: pure filter math (no DB) -------------------------------------


def test_haversine_model_matches_measured_earth_distance():
    """The test model must match the DB's earthdistance, or the boundary
    assertions below prove nothing about the real functions."""
    d = haversine_m(45.81, 15.98, 45.90, 15.98)
    assert abs(d - MEASURED_EARTH_DISTANCE_M) < 0.1, (
        f"haversine {d} drifts from the measured earth_distance "
        f"{MEASURED_EARTH_DISTANCE_M} — wrong earth-radius model"
    )


def test_seed_geometry_9km_inside_15km_20km_outside():
    """The exact boundary case from issue #43: 9 km inside a 15 km radius,
    20 km outside. This is the predicate the SQL encodes as
    ``earth_distance(...) <= $radius``."""
    near = haversine_m(TOWN_CENTER_LAT, TOWN_CENTER_LON, SEED_NEAR_LAT, TOWN_CENTER_LON)
    far = haversine_m(TOWN_CENTER_LAT, TOWN_CENTER_LON, SEED_FAR_LAT, TOWN_CENTER_LON)
    assert near == pytest.approx(9_000.0, abs=1.0)
    assert far == pytest.approx(20_000.0, abs=1.0)
    radius_m = 15_000.0  # radius_km=15 converted to metres, as the router does
    assert near <= radius_m
    assert far > radius_m


# --- layer 1: SQL capture (no DB) ------------------------------------------


class RecordingPool:
    """FakePool that records ``(sql, args)`` for EVERY call.

    Dispatch mirrors tests/test_stores_radius_181.py (``cjena.store_town``
    checked BEFORE ``public.stores`` — the mapping query JOINs
    public.stores too), but every query is kept so the capture tests can
    assert on the SQL text and the bound parameters the router issued.
    """

    def __init__(
        self,
        *,
        town: dict[str, Any] | None = None,
        stores: list[dict[str, Any]] | None = None,
        radius_responses: list[list[dict[str, Any]]] | None = None,
    ) -> None:
        self.town = town
        self.stores = stores or []
        self.radius_responses = list(radius_responses or [])
        self.calls: list[tuple[str, tuple[Any, ...]]] = []
        # Radius argument of every query dispatched through the
        # "FROM public.stores" branch (the fallback / widening queries),
        # in call order.
        self.radius_calls: list[float] = []

    async def fetchrow(self, sql: str, *args: Any):
        self.calls.append((sql, args))
        if "FROM cjena.towns" in sql:
            return dict(self.town) if self.town else None
        return None

    async def fetch(self, sql: str, *args: Any):
        self.calls.append((sql, args))
        if "FROM cjena.store_town" in sql:
            return [dict(r) for r in self.stores]
        if "FROM public.stores" in sql:
            # args[0] is the radius in metres for both the #181 fallback
            # and the #130 widening query.
            self.radius_calls.append(float(args[0]))
            if self.radius_responses:
                return [dict(r) for r in self.radius_responses.pop(0)]
            return []
        return []


@pytest.fixture
def api(monkeypatch):
    import service.routers.v2 as v2mod
    from service.config import settings
    from service.ratelimit import SlidingWindowRateLimiter

    monkeypatch.setattr(v2mod, "_limiter", SlidingWindowRateLimiter(1_000_000))

    def _client(pool: RecordingPool) -> TestClient:
        # The router resolves the pool lazily through settings.get_v2_db()
        # on every request — no module-level patch needed.
        monkeypatch.setattr(settings, "get_v2_db", lambda: pool)
        app = FastAPI()
        app.include_router(v2mod.router, prefix="/v2")
        return TestClient(app)

    return _client


# Exact spatial predicates the production queries must carry (with slots).
FALLBACK_BOX = "s.earth_point && earth_box(ll_to_earth($2, $3), $1)"
FALLBACK_DIST = "earth_distance(s.earth_point, ll_to_earth($2, $3)) <= $1"
MAPPING_BOX = "s.earth_point && earth_box(ll_to_earth($4, $5), $3)"
MAPPING_DIST = "earth_distance(s.earth_point, ll_to_earth($4, $5)) <= $3"


def assert_spatial_shape(sql: str, *, box: str, dist: str) -> None:
    """Assert a GiST-compatible spatial WHERE clause is present.

    ``box``/``dist`` are the exact predicate substrings (with $-slots) the
    query must contain. Failure messages quote the SQL, so a dropped
    clause, a swapped slot, or a missing NULL guard is attributable at a
    glance. Used by the capture tests below and by the teeth test.
    """
    assert "s.earth_point IS NOT NULL" in sql, (
        "radius query lost the NULL guard — stores without earth_point "
        f"cannot be verified inside a radius:\n{sql}"
    )
    assert "&&" in sql, f"radius query lost the earth_box bounding operator:\n{sql}"
    assert box in sql, f"radius query lost or misbound earth_box:\n{sql}"
    assert dist in sql, f"radius query lost or misbound earth_distance:\n{sql}"


def _find(
    pool: RecordingPool, *, contain: tuple[str, ...]
) -> tuple[str, tuple[Any, ...]]:
    for sql, args in pool.calls:
        if all(t in sql for t in contain):
            return sql, args
    pytest.fail(f"no query containing {contain!r} was issued; calls: {pool.calls!r}")


TOWN_MAPPED: dict[str, Any] = {
    "id": 1,
    "slug": "zagreb",
    "name": "Zagreb",
    "municipality": None,
    "county": None,
    "lat": 45.81,
    "lon": 15.98,
    "town_has_mapping": True,
}

TOWN_UNMAPPED: dict[str, Any] = {
    "id": 7,
    "slug": "gornji-bogicevci",
    "name": "Gornji Bogićevci",
    "municipality": None,
    "county": None,
    "lat": 45.25944,
    "lon": 17.23611,
    "town_has_mapping": False,
}


def test_mapping_query_radius_clause_is_spatial_and_param_bound(api):
    """GET /v2/stores/ with radius_km: the mapping query must carry the
    spatial WHERE clause with the radius bound in METRES to the same slot
    the earth_box/earth_distance predicates use."""
    pool = RecordingPool(town=dict(TOWN_MAPPED), stores=[])
    r = api(pool).get("/v2/stores/?town=zagreb&radius_km=15&chains=spar")
    assert r.status_code == 200, r.text
    # #1280: the town-lookup CTE now also contains "JOIN cjena.towns member",
    # so the mapping query is pinned by its own "JOIN cjena.towns t ON" text.
    sql, args = _find(pool, contain=("JOIN cjena.towns t ON",))
    assert_spatial_shape(sql, box=MAPPING_BOX, dist=MAPPING_DIST)
    # ($1 town, $2 chain filter, $3 radius in metres, $4/$5 town centre,
    # $6/$7 page) — radius_km=15 is bound as 15000.0 metres.
    assert args == ("zagreb", ["spar"], 15_000.0, 45.81, 15.98, 200, 0)


def test_mapping_query_without_radius_keeps_clause_and_binds_null(api):
    """No radius_km: the clause stays in the SQL (neutralised by the
    ``$3::double precision IS NULL`` guard) and $3 is bound to None — the
    NULL-earth_point exclusion only applies when a radius is requested."""
    pool = RecordingPool(town=dict(TOWN_MAPPED), stores=[])
    r = api(pool).get("/v2/stores/?town=zagreb")
    assert r.status_code == 200, r.text
    sql, args = _find(pool, contain=("JOIN cjena.towns t ON",))
    assert_spatial_shape(sql, box=MAPPING_BOX, dist=MAPPING_DIST)
    assert "($3::double precision IS NULL OR" in sql
    assert args[2] is None


def test_fallback_query_is_spatial_and_param_bound(api):
    """The #181 geospatial fallback (unmapped town with coords): the SQL
    must carry the spatial clause with radius in metres at $1 and the town
    centre at $2/$3 — the slots the predicate text itself names."""
    pool = RecordingPool(
        town=dict(TOWN_UNMAPPED),
        stores=[],
        radius_responses=[
            [
                {
                    "store_id": 901,
                    "chain_code": "spar",
                    "store_code": "S9",
                    "lat": 45.3,
                    "lon": 17.2,
                    "distance_m": 100.0,
                }
            ]
        ],
    )
    r = api(pool).get("/v2/stores/?town=gornji-bogicevci&radius_km=10")
    assert r.status_code == 200, r.text
    assert r.json()["source"] == "town_radius"
    # "FROM public.stores" is unique to the fallback query — the mapping
    # query JOINs public.stores but never FROMs it.
    sql, args = _find(pool, contain=("FROM public.stores",))
    assert_spatial_shape(sql, box=FALLBACK_BOX, dist=FALLBACK_DIST)
    # ($1 radius in metres, $2/$3 town centre, $4 chain filter, $5/$6 page)
    assert args == (10_000.0, 45.25944, 17.23611, None, 200, 0)


def test_plan_widening_queries_are_spatial_and_param_bound(api):
    """POST /v2/basket/plan/ on a storeless town with coords: the #130
    widening queries must carry the spatial clause, bind the widening
    radius (15 km then 30 km) in metres at $1, the town centre at $2/$3
    and the per-town store cap at $4."""
    store_row = {
        "store_id": 901,
        "chain_code": "spar",
        "store_code": "S9",
        "address": None,
        "lat": 45.3,
        "lon": 17.2,
    }
    # First widening (15 km) finds a store -> no second round.
    pool = RecordingPool(town=dict(TOWN_UNMAPPED), radius_responses=[[store_row]])
    r = api(pool).post(
        "/v2/basket/plan/", json={"town": "gornji-bogicevci", "items": []}
    )
    assert r.status_code == 200, r.text
    assert r.json()["store_source"] == "town_radius"
    assert pool.radius_calls == [15_000.0]
    sql, args = next((s, a) for s, a in pool.calls if "FROM public.stores" in s)
    assert_spatial_shape(sql, box=FALLBACK_BOX, dist=FALLBACK_DIST)
    assert args[0] == 15_000.0
    assert args[1] == 45.25944
    assert args[2] == 17.23611
    assert args[3] == 2000  # MAX_STORES_PER_TOWN

    # Empty 15 km ring -> the 30 km widening runs too (radius_widened).
    pool2 = RecordingPool(town=dict(TOWN_UNMAPPED), radius_responses=[[], [store_row]])
    r2 = api(pool2).post(
        "/v2/basket/plan/", json={"town": "gornji-bogicevci", "items": []}
    )
    assert r2.status_code == 200, r2.text
    assert r2.json()["radius_widened"] is True
    assert pool2.radius_calls == [15_000.0, 30_000.0]


def test_v1_filter_stores_geolocation_clause_is_param_bound(monkeypatch):
    """The v1 upstream geolocation filter (Database.filter_stores) builds
    its radius clause with a running parameter counter — capture the SQL it
    actually issues and assert the clause and the km->metres binding."""
    db = PostgresDatabase("postgresql://unused/unused")
    captured: list[tuple[str, tuple[Any, ...]]] = []

    class FakeConn:
        async def fetch(self, query: str, *args: Any):
            captured.append((query, args))
            return []

    class FakeConnCtx:
        async def __aenter__(self) -> FakeConn:
            return FakeConn()

        async def __aexit__(self, *exc: Any) -> bool:
            return False

    monkeypatch.setattr(db, "_get_conn", lambda: FakeConnCtx())

    rows = asyncio.run(db.filter_stores(lat=45.81, lon=15.98, d=10.0))
    assert rows == []
    assert len(captured) == 1
    sql, args = captured[0]
    assert "s.earth_point IS NOT NULL" in sql
    assert "earth_distance(s.earth_point, ll_to_earth($1, $2)) <= $3" in sql
    assert args == (45.81, 15.98, 10_000.0)  # d in km bound as metres

    # With a preceding filter the slots shift — the counter must stay in
    # sync with the bound parameters (off-by-one here misbinds silently).
    captured.clear()
    asyncio.run(db.filter_stores(chain_codes=["spar"], lat=45.81, lon=15.98, d=5.0))
    sql2, args2 = captured[0]
    assert "earth_distance(s.earth_point, ll_to_earth($2, $3)) <= $4" in sql2
    assert args2 == (["spar"], 45.81, 15.98, 5_000.0)


def test_spatial_shape_assertions_have_teeth():
    """The capture assertions must be able to FAIL. Feed them the broken
    SQL shapes the offline-stub gap would have hidden and show that
    assert_spatial_shape raises — this is the falsification the issue
    asks for, runnable offline in the suite itself."""
    good = (
        "SELECT ... WHERE s.earth_point IS NOT NULL"
        f" AND {FALLBACK_BOX}"
        f" AND {FALLBACK_DIST}"
    )
    kw = {"box": FALLBACK_BOX, "dist": FALLBACK_DIST}
    assert_spatial_shape(good, **kw)  # the production shape passes

    # Regression 1: the whole spatial predicate dropped (the shape an
    # offline stub could not fail: rows come back regardless).
    with pytest.raises(AssertionError):
        assert_spatial_shape("SELECT ... WHERE c.code = ANY($4::text[])", **kw)

    # Regression 2: radius/lat slots swapped (radius bound to $2, centre
    # to $1/$3 — every row ends up "in radius" or none does).
    with pytest.raises(AssertionError):
        assert_spatial_shape(
            good.replace(
                "earth_box(ll_to_earth($2, $3), $1)",
                "earth_box(ll_to_earth($1, $2), $3)",
            ),
            **kw,
        )

    # Regression 3: the NULL guard dropped (stores without earth_point
    # silently included/excluded depending on the planner).
    with pytest.raises(AssertionError):
        assert_spatial_shape(good.replace("s.earth_point IS NOT NULL AND ", ""), **kw)


# --- layer 3: seeded real-Postgres execution -------------------------------


def _pg_superuser(sql: str, database: str) -> None:
    """Run SQL as the postgres superuser against a scratch DB (seeding and
    GRANTs; the private role is SELECT-only by construction)."""
    cmd = [
        "sudo",
        "-n",
        "-u",
        "postgres",
        "psql",
        "-d",
        database,
        "-v",
        "ON_ERROR_STOP=1",
        "-tAc",
        sql,
    ]
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
    assert r.returncode == 0, f"seed SQL failed: {r.stderr}"


def _seed_scratch_db(provision: Any) -> None:
    """Seed the scratch DB with the synthetic radius geometry.

    - public.chains/stores come from the real psql.sql schema (applied by
      provision_scratch): earth_point is GENERATED ALWAYS AS
      ll_to_earth(lat, lon) STORED with a GiST index, exactly as in
      production.
    - cjena.towns / cjena.store_town are minimal stand-ins (see module
      docstring) carrying the columns the router queries.
    - SEED-NEAR sits ~9 km from the town centre, SEED-FAR ~20 km, and
      SEED-NULL has no coordinates (earth_point NULL).
    """
    role = provision.role
    sql = f"""
CREATE SCHEMA IF NOT EXISTS cjena;
CREATE TABLE IF NOT EXISTS cjena.towns (
    id SERIAL PRIMARY KEY,
    slug VARCHAR(100) UNIQUE NOT NULL,
    name VARCHAR(255),
    municipality VARCHAR(255),
    county VARCHAR(255),
    lat DOUBLE PRECISION,
    lon DOUBLE PRECISION
);
CREATE TABLE IF NOT EXISTS cjena.store_town (
    store_key VARCHAR(255) PRIMARY KEY,
    town_slug VARCHAR(100) NOT NULL,
    chain_code VARCHAR(50),
    store_code VARCHAR(100),
    address VARCHAR(255),
    lat DOUBLE PRECISION,
    lon DOUBLE PRECISION
);
INSERT INTO public.chains (code) VALUES ('spar')
    ON CONFLICT (code) DO NOTHING;
INSERT INTO public.stores (chain_id, code, lat, lon) VALUES
    ((SELECT id FROM public.chains WHERE code = 'spar'), 'SEED-NEAR',
     {SEED_NEAR_LAT!r}, {TOWN_CENTER_LON}),
    ((SELECT id FROM public.chains WHERE code = 'spar'), 'SEED-FAR',
     {SEED_FAR_LAT!r}, {TOWN_CENTER_LON}),
    ((SELECT id FROM public.chains WHERE code = 'spar'), 'SEED-NULL',
     NULL, NULL);
INSERT INTO cjena.towns (slug, name, lat, lon) VALUES
    ('seed-unmapped', 'Seed Unmapped', {TOWN_CENTER_LAT}, {TOWN_CENTER_LON}),
    ('seed-mapped', 'Seed Mapped', {TOWN_CENTER_LAT}, {TOWN_CENTER_LON});
INSERT INTO cjena.store_town (store_key, town_slug, chain_code, store_code) VALUES
    ('spar:SEED-NEAR', 'seed-mapped', 'spar', 'SEED-NEAR'),
    ('spar:SEED-FAR', 'seed-mapped', 'spar', 'SEED-FAR'),
    ('spar:SEED-NULL', 'seed-mapped', 'spar', 'SEED-NULL');
GRANT USAGE ON SCHEMA cjena TO {role};
GRANT USAGE ON SCHEMA public TO {role};
GRANT SELECT ON ALL TABLES IN SCHEMA cjena TO {role};
GRANT SELECT ON ALL TABLES IN SCHEMA public TO {role};
"""
    _pg_superuser(sql, provision.database)


@pytest.fixture(scope="module")
def seeded_pg():
    """Scratch DB with the real psql.sql schema + synthetic geocoded stores.

    Loud skip when no local postgres is reachable (require_local_postgres);
    CJENA_REQUIRE_DB=1 turns that skip into a failure (R6: skips visible).
    """
    require_local_postgres()
    provision = provision_scratch(with_schema=True)
    try:
        _seed_scratch_db(provision)
        yield provision
    finally:
        deprovision(provision)


@pytest.fixture
def seeded_client(seeded_pg, monkeypatch):
    """TestClient whose v2 pool is a real ReadOnlyDatabase on the scratch DB.

    The pool is connected inside the app lifespan so the asyncpg pool is
    created on the event loop TestClient runs (cross-loop use would fail).
    """
    import service.routers.v2 as v2mod
    from service.config import settings
    from service.ratelimit import SlidingWindowRateLimiter

    db = ReadOnlyDatabase(seeded_pg.dsn, min_size=1, max_size=2)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        await db.connect()
        try:
            yield
        finally:
            await db.close()

    monkeypatch.setattr(v2mod, "_limiter", SlidingWindowRateLimiter(1_000_000))
    monkeypatch.setattr(settings, "get_v2_db", lambda: db)
    app = FastAPI(lifespan=lifespan)
    app.include_router(v2mod.router, prefix="/v2")
    with TestClient(app) as client:
        yield client


def test_seeded_fallback_filters_real_earth_point_rows(seeded_client):
    """The #181 fallback, run by the router against REAL earth_point rows:
    only the store inside the radius comes back, with the measured
    distance; SEED-FAR (20 km) and SEED-NULL (no earth_point) are excluded."""
    r = seeded_client.get("/v2/stores/?town=seed-unmapped&radius_km=15")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["source"] == "town_radius"
    codes = [s["store_code"] for s in body["stores"]]
    assert codes == ["SEED-NEAR"], (
        f"radius 15 km returned {codes} — SEED-FAR (20 km) or SEED-NULL "
        "(no earth_point) leaked through the spatial WHERE clause"
    )
    assert body["stores"][0]["distance_m"] == pytest.approx(9_000.0, abs=50.0)

    # A wider radius admits the 20 km store — the boundary moves with the
    # bound parameter, proving the binding, not a canned answer.
    r2 = seeded_client.get("/v2/stores/?town=seed-unmapped&radius_km=25")
    assert r2.status_code == 200, r2.text
    body2 = r2.json()
    assert [s["store_code"] for s in body2["stores"]] == ["SEED-NEAR", "SEED-FAR"]
    assert body2["stores"][1]["distance_m"] == pytest.approx(20_000.0, abs=50.0)


def test_seeded_mapping_radius_clause_filters_real_rows(seeded_client):
    """Mapped town + radius_km: the mapping query's WHERE clause (not the
    fallback) excludes stores outside the radius and stores without
    earth_point; with no radius, every mapped store returns."""
    r = seeded_client.get("/v2/stores/?town=seed-mapped&radius_km=15")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["source"] == "store_town"  # mapping exists -> no fallback
    assert [s["store_code"] for s in body["stores"]] == ["SEED-NEAR"]
    assert body["stores"][0]["distance_m"] == pytest.approx(9_000.0, abs=50.0)

    r2 = seeded_client.get("/v2/stores/?town=seed-mapped")
    assert r2.status_code == 200, r2.text
    body2 = r2.json()
    assert {s["store_code"] for s in body2["stores"]} == {
        "SEED-NEAR",
        "SEED-FAR",
        "SEED-NULL",
    }
    null_row = next(s for s in body2["stores"] if s["store_code"] == "SEED-NULL")
    assert null_row["distance_m"] is None


def test_seeded_plan_widening_runs_on_real_earth_point_rows(seeded_client):
    """#130 plan widening on a storeless town with coords: the widening
    query finds the geocoded store through the real earth_point column."""
    r = seeded_client.post(
        "/v2/basket/plan/", json={"town": "seed-unmapped", "items": []}
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["store_source"] == "town_radius"
    assert body["radius_km"] == 15.0
    assert body["radius_widened"] is False
    assert body["recommendation"] == "none"  # empty basket buys nothing
