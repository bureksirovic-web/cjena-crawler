"""Issue bureksirovic-web/cjena-hr#863 (S3) — GET /v2/stores/ town_radius
fallback must ALSO fire for thin-coverage towns (mapping rows exist, none
grocery-type), not only for zero-mapping-row towns.

The bug: the #130 geospatial fallback fired only when ``not rows`` AND the
town had NO ``cjena.store_town`` mapping rows (#181 gate). A thin-coverage
town WITH mapping rows but no grocery-type store (the Buzin shape: kiosk /
newsstand rows only) got ``source: "store_town"``, so the client's honest
adoption check (``source === "town_radius"``, #315/#829) refused the rows
and the shopper stayed stuck with kiosks — capping GOAL F2.

The fix (service/routers/v2.py, stores_by_town ONLY — additive):
1. the town query carries one extra EXISTS flag, ``town_has_grocery_mapping``
   — true when at least one mapping row joins to an imported store whose
   ``public.stores.type`` is NOT in the denylist (NULL/unknown type counts as
   grocery: conservative denylist, mirrors the client-side #829 fix
   ``NON_GROCERY_STORE_TYPES = {kiosk, benzinska_postaja}``);
2. the fallback fires when the town has coords AND (no mapping rows OR no
   grocery-type mapping row). Both flags are computed WITHOUT the
   chains=/radius_km filters (#181 principle), so a filter that empties a
   GROCERY-covered town's mapping still returns the filtered (empty) result
   with ``source: "store_town"``;
3. ``source`` / ``radius_applied_km`` semantics are unchanged: a thin-coverage
   town now answers ``source: "town_radius"`` with the radius-widened rows;
   every grocery-covered town keeps its unchanged ``store_town`` response.

Test layers:
- Offline (FakePool, no DB): the thin-coverage case fires the fallback; the
  grocery-covered case is untouched; the #181 filter gate and the #130
  unmapped-town fallback keep working; a pool that does not provide the new
  flag (pre-#863 test double) keeps the pre-#863 behaviour; the town query's
  SQL shape and the denylist binding are captured.
- Seeded real-Postgres layer (scratch DB via tests/_db_provision, the real
  psql.sql schema with the earth_point GENERATED column): the thin-coverage
  town falls back through real earth_point rows; the grocery-covered, the
  NULL-store_type (conservative) and the zero-mapping-row towns behave as
  specified; ``benzinska_postaja`` and UPPERCASE ``KIOSK`` are non-grocery.

Falsification: reverting the fix (the pre-#863 gate ``not rows and not
town_has_mapping``) makes the thin-coverage tests below FAIL — the offline
test asserts ``source == "town_radius"`` for a town whose mapping rows are
all kiosks (pre-fix: ``store_town``), and the seeded test asserts the same
against real earth_point rows. The grocery-covered / #181 / #130 tests pass
before and after (they pin the unchanged behaviour).

Data clearance: public AGPL code + synthetic coordinates only. Never touches
the live cjena DB, the live API (:8123) or :3210; the scratch DB and role
are dropped on teardown.
"""

from __future__ import annotations

import math
import subprocess
from contextlib import asynccontextmanager
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from service.db.ro import ReadOnlyDatabase
from tests._db_provision import deprovision, provision_scratch, require_local_postgres

STORES_URL = "/v2/stores/"

# ---------------------------------------------------------------------------
# seed geometry — same convention as tests/test_radius_spatial.py: the
# earthdistance spherical model (R = 6378137 m); stores placed on the
# meridian through the town centre so the great-circle distance is the
# exact meridian arc.
# ---------------------------------------------------------------------------

EARTH_RADIUS_M = 6378137.0
TOWN_CENTER_LAT = 45.81
TOWN_CENTER_LON = 15.98
_M_PER_DEG = math.pi / 180.0 * EARTH_RADIUS_M


def _lat_at_meters(north_m: float) -> float:
    """Latitude offset north_m metres from the town centre (same lon)."""
    return TOWN_CENTER_LAT + north_m / _M_PER_DEG


class FakePool:
    """In-memory stand-in for the read-only v2 pool (same dispatch shape as
    tests/test_stores_radius_181.py): ``fetchrow`` answers the town query
    (which now also carries the #863 grocery EXISTS flag), ``fetch`` answers
    the mapping query (``cjena.store_town``) and the geospatial fallback
    (``public.stores``). Records every (sql, args) pair."""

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
        self.calls: list[tuple[str, tuple[Any, ...]]] = []

    async def fetchrow(self, sql: str, *args: Any):
        self.calls.append((sql, args))
        # The town query contains "FROM cjena.towns" (and, inside the #863
        # grocery EXISTS, "FROM cjena.store_town" too) — check it FIRST.
        if "FROM cjena.towns" in sql:
            return dict(self.town) if self.town else None
        return None

    async def fetch(self, sql: str, *args: Any):
        self.calls.append((sql, args))
        if "FROM cjena.store_town" in sql:
            return [dict(r) for r in self.stores]
        if "FROM public.stores" in sql:
            # checked AFTER store_town: the mapping query JOINs public.stores too
            return [dict(r) for r in self.radius_stores]
        return []


def _town(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "id": 1,
        "slug": "seed-thin",
        "name": "Seed Thin",
        "municipality": None,
        "county": None,
        "lat": TOWN_CENTER_LAT,
        "lon": TOWN_CENTER_LON,
        "town_has_mapping": True,
    }
    base.update(overrides)
    return base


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

    monkeypatch.setattr(v2mod, "_limiter", SlidingWindowRateLimiter(1_000_000))

    def _client(pool: FakePool) -> TestClient:
        # _v2db() resolves settings.get_v2_db() per request — patch the getter.
        monkeypatch.setattr(settings, "get_v2_db", lambda: pool)
        app = FastAPI()
        app.include_router(v2mod.router, prefix="/v2")
        return TestClient(app)

    return _client


# ---------------------------------------------------------------------------
# 1. The #863 bug: a thin-coverage town (mapping rows exist, none
#    grocery-type) must get the radius-widened rows, source "town_radius".
# ---------------------------------------------------------------------------


def test_thin_coverage_town_falls_back_offline(api):
    """The Buzin shape OFFLINE: mapping rows exist (kiosks), the town query
    reports no grocery-type mapping row → the geospatial fallback fires and
    the radius rows REPLACE the town's own non-grocery rows.

    Falsification: pre-#863 the gate was ``not rows and not
    town_has_mapping`` — with mapping rows present the fallback never ran
    and this test fails on ``source`` (and on the row replacement)."""
    pool = FakePool(
        town=_town(town_has_mapping=True, town_has_grocery_mapping=False),
        # the mapping query returns the town's kiosk rows (non-empty)
        stores=[
            {
                "store_id": 11,
                "chain_code": "tisak",
                "store_code": "K1",
                "store_type": "kiosk",
                "address": None,
                "city": None,
                "zipcode": None,
                "lat": 45.82,
                "lon": 15.99,
                "distance_m": 1_000.0,
            }
        ],
        radius_stores=[
            _radius_store(901, "spar", "S9", 4_000.0),
            _radius_store(902, "konzum", "K2", 8_700.0),
        ],
    )
    r = api(pool).get("/v2/stores/?town=seed-thin&radius_km=15")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["source"] == "town_radius", (
        "thin-coverage town (rows exist, none grocery) did not fall back — issue #863"
    )
    assert body["radius_km"] == 15
    assert body["radius_applied_km"] == 15
    # the radius rows replaced the town's own kiosk row
    assert [s["store_code"] for s in body["stores"]] == ["S9", "K2"]
    assert body["count"] == 2
    # three queries: town (+flags), mapping, fallback — no extra round trips
    assert len(pool.calls) == 3


def test_thin_coverage_town_without_radius_uses_max_radius(api):
    """Same bug without an explicit radius_km: the fallback runs with
    MAX_RADIUS_KM, exactly like the #130 unmapped-town path."""
    pool = FakePool(
        town=_town(town_has_mapping=True, town_has_grocery_mapping=False),
        stores=[],
        radius_stores=[_radius_store(901, "spar", "S9", 1_000.0)],
    )
    r = api(pool).get("/v2/stores/?town=seed-thin")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["source"] == "town_radius"
    assert body["radius_km"] is None  # as requested
    assert body["radius_applied_km"] == 50.0  # MAX_RADIUS_KM


def test_thin_town_fallback_honours_chain_filter(api):
    """The chains= filter is passed into the fallback query (the #863 path
    reuses the #130 fallback query, which filters by chain)."""
    pool = FakePool(
        town=_town(town_has_mapping=True, town_has_grocery_mapping=False),
        stores=[],
        radius_stores=[],
    )
    r = api(pool).get("/v2/stores/?town=seed-thin&chains=spar")
    assert r.status_code == 200, r.text
    assert r.json()["source"] == "town_radius"
    fallback_sql, fallback_args = next(
        (sql, args) for sql, args in pool.calls if "FROM public.stores" in sql
    )
    # ($1 radius metres, $2/$3 town centre, $4 chain filter, $5/$6 page)
    assert fallback_args[3] == ["spar"]


# ---------------------------------------------------------------------------
# 2. Unchanged behaviour: grocery-covered towns keep source "store_town".
# ---------------------------------------------------------------------------


def test_grocery_covered_town_response_unchanged(api):
    """A town WITH a grocery-type mapping row keeps the pre-#863 response:
    source "store_town", its own mapped rows, no fallback query."""
    pool = FakePool(
        town=_town(
            slug="seed-grocery", town_has_mapping=True, town_has_grocery_mapping=True
        ),
        stores=[
            {
                "store_id": 21,
                "chain_code": "studenac",
                "store_code": "G1",
                "store_type": "prodavaonica",
                "address": None,
                "city": None,
                "zipcode": None,
                "lat": 45.82,
                "lon": 15.99,
                "distance_m": 2_000.0,
            }
        ],
        radius_stores=[_radius_store(901, "spar", "S9", 4_000.0)],
    )
    r = api(pool).get("/v2/stores/?town=seed-grocery&radius_km=15")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["source"] == "store_town"
    assert [s["store_code"] for s in body["stores"]] == ["G1"]
    assert body["radius_applied_km"] == 15
    # exactly two queries: town (+flags) and mapping — no fallback ran
    assert len(pool.calls) == 2


def test_grocery_covered_town_filtered_empty_stays_empty(api):
    """#181 regression under #863: a grocery-covered town whose chains=
    filter empties the mapping still answers the filtered (empty) result
    with source "store_town" — the grocery flag is filter-independent, so
    the fallback must NOT fire."""
    pool = FakePool(
        town=_town(
            slug="seed-grocery", town_has_mapping=True, town_has_grocery_mapping=True
        ),
        stores=[],  # chains filter excluded every mapped store
        radius_stores=[_radius_store(901, "spar", "S9", 41_000.0)],
    )
    r = api(pool).get("/v2/stores/?town=seed-grocery&chains=spar")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["count"] == 0
    assert body["stores"] == []
    assert body["source"] == "store_town"
    assert body["radius_applied_km"] is None
    assert len(pool.calls) == 2


def test_pool_without_grocery_flag_keeps_pre863_behaviour(api):
    """Backwards compatibility: an in-memory pool that does not provide
    ``town_has_grocery_mapping`` (a pre-#863 test double) is treated as
    grocery-covered — the pre-#863 behaviour is preserved for it. This is
    what keeps the existing #181/#188 tests green without editing them."""
    pool = FakePool(
        town=_town(slug="old-double", town_has_mapping=True),  # NO grocery key
        stores=[],
        radius_stores=[_radius_store(901, "spar", "S9", 41_000.0)],
    )
    r = api(pool).get("/v2/stores/?town=old-double")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["source"] == "store_town"
    assert len(pool.calls) == 2


def test_unmapped_town_with_coords_still_falls_back(api):
    """#130 regression: the zero-mapping-row fallback still fires."""
    pool = FakePool(
        town=_town(
            slug="seed-unmapped",
            name="Seed Unmapped",
            town_has_mapping=False,
            town_has_grocery_mapping=False,
        ),
        stores=[],
        radius_stores=[_radius_store(901, "spar", "S9", 3_200.0)],
    )
    r = api(pool).get("/v2/stores/?town=seed-unmapped&radius_km=15")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["source"] == "town_radius"
    assert body["radius_applied_km"] == 15
    assert len(pool.calls) == 3


# ---------------------------------------------------------------------------
# 3. SQL shape: the town query carries the grocery EXISTS and binds the
#    denylist (the predicate must stay identical to the client's #829 list).
# ---------------------------------------------------------------------------


def test_town_query_carries_grocery_exists_and_denylist(api):
    """The town query must compute ``town_has_grocery_mapping`` with the
    conservative denylist predicate (NULL/unknown type = grocery) and bind
    NON_GROCERY_STORE_TYPES as a text[] parameter."""
    from service.routers.v2 import NON_GROCERY_STORE_TYPES

    # Pin the predicate to the client-side #829 denylist: if the server list
    # drifts from web/lib/api.ts NON_GROCERY_STORE_TYPES, server and client
    # would disagree on what "grocery coverage" means.
    assert set(NON_GROCERY_STORE_TYPES) == {"kiosk", "benzinska_postaja"}

    pool = FakePool(town=_town(), stores=[])
    r = api(pool).get("/v2/stores/?town=seed-thin")
    assert r.status_code == 200, r.text
    town_sql, town_args = pool.calls[0]
    assert "town_has_grocery_mapping" in town_sql
    # NULL/unknown store_type counts as grocery (conservative denylist)
    assert "s2.type IS NULL" in town_sql
    assert "lower(s2.type) <> ALL($1::text[])" in town_sql
    # the grocery EXISTS joins through chains/stores like the mapping query
    assert "JOIN public.chains c2" in town_sql
    assert "JOIN public.stores s2" in town_sql
    # ($1 denylist, $2 town slug)
    assert town_args == (list(NON_GROCERY_STORE_TYPES), "seed-thin")


# ---------------------------------------------------------------------------
# 4. Seeded real-Postgres layer: the same cases against real earth_point
#    rows (scratch DB via tests/_db_provision — never the live cjena DB).
# ---------------------------------------------------------------------------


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


# Store roster (all within 15 km of the town centre unless stated):
#   KIOSK-1/KIOSK-2   tisak, type 'kiosk'            (non-grocery)
#   PETROL-1          ina,   type 'benzinska_postaja' (non-grocery)
#   KIOSK-CASE        tisak, type 'KIOSK'             (non-grocery, upper)
#   GROCERY-1         studenac, type 'prodavaonica'   (grocery)
#   GROCERY-2         spar,  type 'supermarket'       (grocery, unmapped)
#   NULLSTORE-1       novine, type NULL               (conservative: grocery)
#   FAR-1             spar,  type 'supermarket', 20 km (outside a 15 km ring)
_SEED_SQL_TEMPLATE = """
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
    store_code VARCHAR(100)
);
INSERT INTO public.chains (code) VALUES
    ('tisak'), ('studenac'), ('spar'), ('ina'), ('novine')
    ON CONFLICT (code) DO NOTHING;
INSERT INTO public.stores (chain_id, code, type, lat, lon) VALUES
    ((SELECT id FROM public.chains WHERE code = 'tisak'), 'KIOSK-1', 'kiosk',
     {kiosk1_lat}, {lon}),
    ((SELECT id FROM public.chains WHERE code = 'tisak'), 'KIOSK-2', 'kiosk',
     {kiosk2_lat}, {lon}),
    ((SELECT id FROM public.chains WHERE code = 'ina'), 'PETROL-1',
     'benzinska_postaja', {petrol1_lat}, {lon}),
    ((SELECT id FROM public.chains WHERE code = 'tisak'), 'KIOSK-CASE', 'KIOSK',
     {kioskcase_lat}, {lon}),
    ((SELECT id FROM public.chains WHERE code = 'studenac'), 'GROCERY-1',
     'prodavaonica', {grocery1_lat}, {lon}),
    ((SELECT id FROM public.chains WHERE code = 'spar'), 'GROCERY-2',
     'supermarket', {grocery2_lat}, {lon}),
    ((SELECT id FROM public.chains WHERE code = 'novine'), 'NULLSTORE-1',
     NULL, {nullstore1_lat}, {lon}),
    ((SELECT id FROM public.chains WHERE code = 'spar'), 'FAR-1',
     'supermarket', {far1_lat}, {lon});
INSERT INTO cjena.towns (slug, name, lat, lon) VALUES
    ('seed-thin', 'Seed Thin', {center_lat}, {lon}),
    ('seed-grocery', 'Seed Grocery', {center_lat}, {lon}),
    ('seed-nulltype', 'Seed Nulltype', {center_lat}, {lon}),
    ('seed-case', 'Seed Case', {center_lat}, {lon}),
    ('seed-unmapped', 'Seed Unmapped', {center_lat}, {lon});
-- seed-thin: mapping rows exist, ALL non-grocery (the Buzin shape)
INSERT INTO cjena.store_town (store_key, town_slug, chain_code, store_code) VALUES
    ('tisak:KIOSK-1', 'seed-thin', 'tisak', 'KIOSK-1'),
    ('tisak:KIOSK-2', 'seed-thin', 'tisak', 'KIOSK-2'),
    ('ina:PETROL-1', 'seed-thin', 'ina', 'PETROL-1');
-- seed-grocery: one grocery-type row -> coverage, no fallback
INSERT INTO cjena.store_town (store_key, town_slug, chain_code, store_code) VALUES
    ('studenac:GROCERY-1', 'seed-grocery', 'studenac', 'GROCERY-1');
-- seed-nulltype: the only row has type NULL -> conservative: grocery
INSERT INTO cjena.store_town (store_key, town_slug, chain_code, store_code) VALUES
    ('novine:NULLSTORE-1', 'seed-nulltype', 'novine', 'NULLSTORE-1');
-- seed-case: the only row is UPPERCASE 'KIOSK' -> non-grocery (case-insensitive)
INSERT INTO cjena.store_town (store_key, town_slug, chain_code, store_code) VALUES
    ('tisak:KIOSK-CASE', 'seed-case', 'tisak', 'KIOSK-CASE');
-- seed-unmapped: zero mapping rows -> #130 fallback
GRANT USAGE ON SCHEMA cjena TO {role};
GRANT USAGE ON SCHEMA public TO {role};
GRANT SELECT ON ALL TABLES IN SCHEMA cjena TO {role};
GRANT SELECT ON ALL TABLES IN SCHEMA public TO {role};
"""


def _seed_scratch_db(provision: Any) -> None:
    sql = _SEED_SQL_TEMPLATE.format(
        role=provision.role,
        center_lat=TOWN_CENTER_LAT,
        lon=TOWN_CENTER_LON,
        kiosk1_lat=_lat_at_meters(2_000.0),
        kiosk2_lat=_lat_at_meters(-5_000.0),
        petrol1_lat=_lat_at_meters(3_000.0),
        kioskcase_lat=_lat_at_meters(8_000.0),
        grocery1_lat=_lat_at_meters(-4_000.0),
        grocery2_lat=_lat_at_meters(6_000.0),
        nullstore1_lat=_lat_at_meters(-7_000.0),
        far1_lat=_lat_at_meters(20_000.0),
    )
    _pg_superuser(sql, provision.database)


@pytest.fixture(scope="module")
def seeded_pg():
    """Scratch DB with the real psql.sql schema + the #863 seed geometry.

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


def test_seeded_thin_coverage_town_falls_back(seeded_client):
    """THE #863 case on real Postgres: seed-thin has mapping rows (2 kiosks
    + 1 petrol-station post office, none grocery) → the fallback fires, the
    response carries source "town_radius" and the radius-widened rows —
    including GROCERY-2, an UNMAPPED supermarket 6 km away, which is the
    whole point (the shopper gets real grocery coverage). FAR-1 (20 km) is
    outside the 15 km ring."""
    r = seeded_client.get("/v2/stores/?town=seed-thin&radius_km=15")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["source"] == "town_radius", (
        "thin-coverage town did not fall back on real earth_point rows — issue #863"
    )
    assert body["radius_applied_km"] == 15
    codes = {s["store_code"] for s in body["stores"]}
    assert "GROCERY-2" in codes, (
        "the widened list must include nearby unmapped grocery stores — "
        f"got {sorted(codes)}"
    )
    assert "FAR-1" not in codes, "20 km store leaked into a 15 km ring"
    # every returned row is inside the requested radius
    for s in body["stores"]:
        assert s["distance_m"] is not None
        assert s["distance_m"] <= 15_000.0 + 1.0, s
    # the town's own kiosk rows are replaced by the widened list (they are
    # near the centre, so they may reappear as radius rows — that is the
    # same geospatial query the #130 path runs)
    assert body["count"] == len(body["stores"])


def test_seeded_thin_coverage_town_without_radius_uses_max(seeded_client):
    """No radius_km on a thin-coverage town: the fallback runs with
    MAX_RADIUS_KM (50), so even the 20 km store is admitted."""
    r = seeded_client.get("/v2/stores/?town=seed-thin")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["source"] == "town_radius"
    assert body["radius_km"] is None
    assert body["radius_applied_km"] == 50.0
    codes = {s["store_code"] for s in body["stores"]}
    assert "FAR-1" in codes, "MAX_RADIUS_KM fallback must admit the 20 km store"


def test_seeded_grocery_covered_town_unchanged(seeded_client):
    """seed-grocery has a grocery-type mapped row (prodavaonica) → the
    pre-#863 response stands: source "store_town", only the mapped row,
    the unmapped GROCERY-2 is NOT added."""
    r = seeded_client.get("/v2/stores/?town=seed-grocery&radius_km=15")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["source"] == "store_town"
    assert [s["store_code"] for s in body["stores"]] == ["GROCERY-1"]
    assert body["radius_applied_km"] == 15


def test_seeded_null_store_type_counts_as_grocery(seeded_client):
    """Conservative denylist: a mapped row with NULL store_type counts as
    grocery coverage (never fabricate a widening from an unclassified row)
    → seed-nulltype keeps source "store_town"."""
    r = seeded_client.get("/v2/stores/?town=seed-nulltype&radius_km=15")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["source"] == "store_town"
    assert [s["store_code"] for s in body["stores"]] == ["NULLSTORE-1"]


def test_seeded_uppercase_kiosk_is_non_grocery(seeded_client):
    """The denylist is case-insensitive (the client lowercases; the SQL uses
    lower()): an UPPERCASE 'KIOSK' row is non-grocery → seed-case falls
    back."""
    r = seeded_client.get("/v2/stores/?town=seed-case&radius_km=15")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["source"] == "town_radius"


def test_seeded_unmapped_town_still_falls_back(seeded_client):
    """#130 regression on real Postgres: the zero-mapping-row town still
    gets the geospatial fallback."""
    r = seeded_client.get("/v2/stores/?town=seed-unmapped&radius_km=15")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["source"] == "town_radius"
    codes = {s["store_code"] for s in body["stores"]}
    assert "GROCERY-2" in codes
    assert "FAR-1" not in codes


def test_seeded_grocery_town_filtered_empty_stays_empty(seeded_client):
    """#181 regression on real Postgres under #863: seed-grocery + a chains
    filter for an unmapped chain → the filtered (empty) result stands with
    source "store_town"; the grocery flag is filter-independent."""
    r = seeded_client.get("/v2/stores/?town=seed-grocery&chains=novine")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["source"] == "store_town"
    assert body["count"] == 0
    assert body["stores"] == []
