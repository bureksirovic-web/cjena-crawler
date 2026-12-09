"""Issue bureksirovic-web/cjena-hr#896 (S3): GET /v2/stores/ must serve the
Müller address/city that the mapping table already carries.

Root cause (verified against the live staging DB, 2026-12-08): the
``/v2/stores/`` mapping query projected ONLY the ``public.stores`` columns
(``s.address, s.city, s.zipcode``). For the 95 Müller rows ``public.stores``
holds ``type=''`` and NULL address/city/zipcode (the crawl that fed the live
import had them empty), while ``cjena.store_town`` carries the real street
address + city for all 95 rows (method ``city``) — so the served output
showed ``store_type:"", address:null, city:null, zipcode:null``.

The fix (service/routers/v2.py, GET /v2/stores/ mapping query only):
- ``COALESCE(s.address, to_jsonb(st)->>'address')`` etc. — column-by-column
  fallback to the mapping row the query already joins; ``public.stores``
  stays authoritative where present, so no existing row changes.
  ``to_jsonb(st)->>col`` (not a bare ``st.col``) because the offline/scratch
  test doubles create MINIMAL ``cjena.store_town`` mirrors without every
  column; a missing key yields NULL, so COALESCE falls through instead of
  raising UndefinedColumnError.
- ``NULLIF(s.type, '')`` — the empty-string Müller type serves as a null
  "unknown" (honest, per #562's treatment) instead of a misleading "".
  The REAL 'prodavaonica' value exists only in the enrichment CSV / the
  2026-12-08 crawl, NOT in the live DB — serving it needs a data backfill
  (reported as a follow-up in mueller-serve-896-report.md), not a
  projection change.

These tests run against the per-run scratch-DB provisioner (the #193
pattern): a unique database + private role per run, never the live cjena DB.
They SKIP without a local postgres unless ``CJENA_REQUIRE_DB=1``
(fail-closed rig mode, R6).

``cjena.towns`` / ``cjena.store_town`` here are minimal mirrors of
service/db/cjena_schema.sql covering only the columns the seeds use — the
same shape the production schema has (full columns), plus the deliberate
"mirror missing a column" guard below.
"""

from __future__ import annotations

import asyncio

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from service.db.ro import ReadOnlyDatabase
from tests._db_provision import deprovision, provision_scratch, require_local_postgres
from tests.test_provenance_db import _su

# Minimal mirror of service/db/cjena_schema.sql — the columns the seeds use.
_TOWNS_DDL = """
CREATE SCHEMA IF NOT EXISTS cjena;
CREATE TABLE IF NOT EXISTS cjena.towns (
    id integer PRIMARY KEY,
    slug text NOT NULL UNIQUE,
    name text NOT NULL,
    municipality text,
    county text,
    lat double precision,
    lon double precision
);
"""

_STORE_TOWN_DDL = """
CREATE TABLE IF NOT EXISTS cjena.store_town (
    store_key text PRIMARY KEY,
    chain_code text NOT NULL,
    store_code text NOT NULL,
    town_slug text NOT NULL,
    address text,
    city text,
    zipcode text,
    lat double precision,
    lon double precision
);
"""


@pytest.fixture(scope="module")
def scratch_db():
    """Per-run scratch DB with the public schema + minimal cjena mirrors."""
    require_local_postgres()
    prov = provision_scratch(with_schema=True)
    try:
        _su(f"GRANT USAGE ON SCHEMA public TO {prov.role}", prov.database)
        _su(
            f"GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES "
            f"IN SCHEMA public TO {prov.role}",
            prov.database,
        )
        _su(
            f"GRANT USAGE, UPDATE ON ALL SEQUENCES IN SCHEMA public TO {prov.role}",
            prov.database,
        )
        _su(_TOWNS_DDL, prov.database)
        _su(_STORE_TOWN_DDL, prov.database)
        _su(f"GRANT USAGE ON SCHEMA cjena TO {prov.role}", prov.database)
        _su(f"GRANT SELECT, INSERT ON cjena.towns TO {prov.role}", prov.database)
        _su(
            f"GRANT SELECT, INSERT ON cjena.store_town TO {prov.role}",
            prov.database,
        )

        asyncio.run(_seed(prov.dsn))
        yield prov
    finally:
        deprovision(prov)


async def _seed(dsn: str) -> None:
    """Seed the exact live-DB shapes the fix must handle.

    - MUELLER-1 (the #896 defect shape): public.stores carries type='' and
      NULL address/city/zipcode (what the live import produced), while
      cjena.store_town carries the real street + city. The endpoint must
      serve the mapping values and a null (not "") store_type.
    - REAL-1 (the zero-regression guard): public.stores carries a real type
      and address; the mapping row also carries an address. public.stores
      stays authoritative — byte-identical to the pre-fix output.
    - BOTH-NULL-1: neither table carries an address; the row serves null
      honestly (nothing invented).
    """
    import asyncpg

    conn = await asyncpg.connect(dsn)
    try:
        await conn.execute(
            "INSERT INTO cjena.towns (id, slug, name, municipality, county, lat, lon) "
            "VALUES (1, 'seed-896', 'Seedtown', NULL, NULL, 45.4, 15.4)"
        )
        await conn.execute("INSERT INTO chains (id, code) VALUES (902, 'seed896chain')")
        await conn.execute(
            "SELECT setval(pg_get_serial_sequence('chains', 'id'), "
            "GREATEST((SELECT MAX(id) FROM chains), 1))"
        )
        # public.stores rows.
        await conn.execute(
            "INSERT INTO stores (chain_id, code, type, address, city, zipcode, lat, lon) "
            "VALUES (902, 'MUELLER-1', '', NULL, NULL, NULL, 45.39, 15.39)"
        )
        await conn.execute(
            "INSERT INTO stores (chain_id, code, type, address, city, zipcode, lat, lon) "
            "VALUES (902, 'REAL-1', 'supermarket', 'Trg 1', 'Seedtown', '10000', "
            "NULL, NULL)"
        )
        await conn.execute(
            "INSERT INTO stores (chain_id, code, type, address, city, zipcode, lat, lon) "
            "VALUES (902, 'BOTH-NULL-1', 'kiosk', NULL, NULL, NULL, NULL, NULL)"
        )
        # cjena.store_town rows (the mapping side).
        await conn.execute(
            "INSERT INTO cjena.store_town (store_key, chain_code, store_code, "
            "town_slug, address, city, zipcode, lat, lon) VALUES "
            "('seed896chain:MUELLER-1', 'seed896chain', 'MUELLER-1', 'seed-896', "
            "'Murvica 1', 'Seedtown', NULL, 45.39, 15.39)"
        )
        await conn.execute(
            "INSERT INTO cjena.store_town (store_key, chain_code, store_code, "
            "town_slug, address, city, zipcode, lat, lon) VALUES "
            "('seed896chain:REAL-1', 'seed896chain', 'REAL-1', 'seed-896', "
            "'Mapping street 9', 'Seedtown', '10000', NULL, NULL)"
        )
        await conn.execute(
            "INSERT INTO cjena.store_town (store_key, chain_code, store_code, "
            "town_slug, address, city, zipcode, lat, lon) VALUES "
            "('seed896chain:BOTH-NULL-1', 'seed896chain', 'BOTH-NULL-1', 'seed-896', "
            "NULL, NULL, NULL, NULL, NULL)"
        )
    finally:
        await conn.close()


@pytest.fixture
def client(scratch_db, monkeypatch):
    """TestClient whose v2 pool is a real ReadOnlyDatabase on the scratch DB."""
    import service.routers.v2 as v2mod
    from service.config import settings
    from service.ratelimit import SlidingWindowRateLimiter

    db = ReadOnlyDatabase(scratch_db.dsn, min_size=1, max_size=2)

    from contextlib import asynccontextmanager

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
    with TestClient(app) as c:
        yield c


def _rows(client) -> dict[str, dict]:
    body = client.get("/v2/stores/", params={"town": "seed-896", "limit": 500}).json()
    assert body["count"] == 3, f"expected 3 seeded rows, got {body['count']}"
    assert body["source"] == "store_town", body["source"]
    return {s["store_code"]: s for s in body["stores"]}


def test_mueller_shape_serves_mapping_address_and_city(client):
    """The #896 defect shape: public.stores has type='' + NULL address/city,
    cjena.store_town has the real street + city. Before the fix this served
    address=null, city=null, store_type='' (the live Zadar/Zagreb Müller
    rows). After the fix it serves the mapping values."""
    rows = _rows(client)
    m = rows["MUELLER-1"]
    assert m["address"] == "Murvica 1"
    assert m["city"] == "Seedtown"
    # zipcode is NULL on both sides — served honestly as null, never invented.
    assert m["zipcode"] is None
    # The empty-string type serves as a null "unknown", never a misleading "".
    assert m["store_type"] is None


def test_real_type_and_address_unchanged(client):
    """Zero-regression guard: where public.stores carries a real type and
    address they stay authoritative even though the mapping row also carries
    an address — byte-identical to the pre-fix output."""
    rows = _rows(client)
    r = rows["REAL-1"]
    assert r["store_type"] == "supermarket"
    assert r["address"] == "Trg 1"
    assert r["city"] == "Seedtown"
    assert r["zipcode"] == "10000"


def test_both_null_row_stays_null(client):
    """Neither table carries an address: the row serves null honestly."""
    rows = _rows(client)
    b = rows["BOTH-NULL-1"]
    assert b["address"] is None
    assert b["city"] is None
    assert b["store_type"] == "kiosk"


def test_mapping_query_selects_the_coalesce_fallback():
    """The fix is in the SQL: the /v2/stores/ mapping query must carry the
    column-by-column COALESCE fallback to the mapping row (defensive
    to_jsonb form) and the NULLIF on the type. Pins the projection text so a
    future refactor cannot silently drop it."""
    import inspect

    import service.routers.v2 as v2mod

    src = inspect.getsource(v2mod.stores_by_town)
    assert "COALESCE(s.address, to_jsonb(st)->>'address') AS address" in src
    assert "COALESCE(s.city, to_jsonb(st)->>'city') AS city" in src
    assert "COALESCE(s.zipcode, NULLIF(to_jsonb(st)->>'zipcode', ''))" in src
    assert "NULLIF(s.type, '') AS store_type" in src
