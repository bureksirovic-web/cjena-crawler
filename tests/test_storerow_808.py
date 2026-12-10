"""Issue cjena-hr#808 (S2): GET /v2/towns/{slug}/stores/ must not return
null address/city for stores whose real data exists in ``public.stores``.

Root cause (verified against the live DB, 2026-12-08): the towns endpoint
projected ONLY the ``cjena.store_town`` mapping-table columns. 737 of 5,821
mapping rows (the coordinate-only kiosk rows, method ``geocode`` — Tisak /
iNovine) carry NULL address/city/zipcode there while ``public.stores`` holds
the real values, so the same store showed ``address: null`` on
/v2/towns/{slug}/stores/ and a real street address on /v2/stores/?town=.
The fix falls back column-by-column to the ``public.stores`` row the query
already LEFT JOINs; mapping-table values stay authoritative where present.

These tests run against the per-run scratch-DB provisioner
(tests/_db_provision.py, issue #193 pattern): a unique database + private
role per run, never the live cjena DB. They SKIP without a local postgres
unless ``CJENA_REQUIRE_DB=1`` (fail-closed rig mode, R6).

``cjena.towns`` / ``cjena.store_town`` here are minimal mirrors of
service/db/cjena_schema.sql covering only the columns the towns-stores
query reads. The public tables (chains/stores) come from
service/db/psql.sql via ``provision_scratch(with_schema=True)``.
"""

from __future__ import annotations

import asyncio

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from service.db.ro import ReadOnlyDatabase
from tests._db_provision import deprovision, provision_scratch, require_local_postgres
from tests.test_provenance_db import _su

# Minimal mirrors of service/db/cjena_schema.sql — only the columns the
# /v2/towns/{slug}/stores/ query reads. cjena.towns: _resolve_town reads id,
# slug, name, municipality, county, lat, lon. cjena.store_town: the query
# reads store_key (PK), chain_code, store_code, town_slug, address, city,
# zipcode, lat, lon.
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
    """Per-run scratch DB with the public schema + minimal cjena mirrors.

    Seeded once for the whole module; the tests only read.
    """
    require_local_postgres()
    prov = provision_scratch(with_schema=True)
    try:
        # The private role needs DML on the superuser-created public tables
        # and SELECT/INSERT on the cjena mirrors (same grant pattern as
        # tests/test_basket_store_type_800.py).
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
    """Seed one town with the four row shapes the fix must cover.

    - KIOSK-1 (the Delnice defect shape): store_town address/city/zipcode
      NULL (coordinate-only geocode row), public.stores carries the real
      street address. The endpoint must now return the public.stores values.
    - MAPPED-1 (the zero-regression guard): store_town carries a diacritic
      address, public.stores carries an ASCII-folded variant. The mapping
      table stays authoritative — the endpoint must return the store_town
      value, byte-identical to before the fix.
    - UNIMPORTED-1: store_town row with no public.stores counterpart and
      NULL address — the LEFT JOIN must keep the row (imported=false), with
      address still null (nothing to fall back to).
    - REVERSE-1: store_town carries lat/lon, public.stores has none — the
      endpoint must keep the store_town coordinates (the Delnice ina S151
      direction).
    """
    import asyncpg

    conn = await asyncpg.connect(dsn)
    try:
        await conn.execute(
            "INSERT INTO cjena.towns (id, slug, name, municipality, county, lat, lon) "
            "VALUES (1, 'seed-808', 'Seedtown', NULL, NULL, 45.4, 15.4)"
        )
        await conn.execute("INSERT INTO chains (id, code) VALUES (901, 'seed808chain')")
        await conn.execute(
            "SELECT setval(pg_get_serial_sequence('chains', 'id'), "
            "GREATEST((SELECT MAX(id) FROM chains), 1))"
        )
        # public.stores rows (the "real data" side).
        await conn.execute(
            "INSERT INTO stores (chain_id, code, type, address, city, zipcode, lat, lon) "
            "VALUES (901, 'KIOSK-1', 'kiosk', 'Supilova kod kbr 43', 'Seedtown', "
            "'51300', 45.3951215, 14.8001463)"
        )
        await conn.execute(
            "INSERT INTO stores (chain_id, code, type, address, city, zipcode, lat, lon) "
            "VALUES (901, 'MAPPED-1', 'super', 'Podstore 1', 'Seedtown', '51300', "
            "NULL, NULL)"
        )
        await conn.execute(
            "INSERT INTO stores (chain_id, code, type, address, city, zipcode, lat, lon) "
            "VALUES (901, 'REVERSE-1', 'minimarket', 'Skolska 1', 'Seedtown', "
            "NULL, NULL, NULL)"
        )
        # cjena.store_town rows (the mapping side).
        await conn.execute(
            "INSERT INTO cjena.store_town (store_key, chain_code, store_code, "
            "town_slug, address, city, zipcode, lat, lon) VALUES "
            "('seed808chain:KIOSK-1', 'seed808chain', 'KIOSK-1', 'seed-808', "
            "NULL, NULL, NULL, 45.3951215, 14.8001463)"
        )
        await conn.execute(
            "INSERT INTO cjena.store_town (store_key, chain_code, store_code, "
            "town_slug, address, city, zipcode, lat, lon) VALUES "
            "('seed808chain:MAPPED-1', 'seed808chain', 'MAPPED-1', 'seed-808', "
            "'Podštore 1', 'Seedtown', '51300', NULL, NULL)"
        )
        await conn.execute(
            "INSERT INTO cjena.store_town (store_key, chain_code, store_code, "
            "town_slug, address, city, zipcode, lat, lon) VALUES "
            "('seed808chain:UNIMPORTED-1', 'seed808chain', 'UNIMPORTED-1', "
            "'seed-808', NULL, NULL, NULL, NULL, NULL)"
        )
        await conn.execute(
            "INSERT INTO cjena.store_town (store_key, chain_code, store_code, "
            "town_slug, address, city, zipcode, lat, lon) VALUES "
            "('seed808chain:REVERSE-1', 'seed808chain', 'REVERSE-1', 'seed-808', "
            "'Skolska 1', 'Seedtown', NULL, 45.3971423, 14.7992593)"
        )
        await conn.execute("""
            INSERT INTO cjena.towns (id, slug, name, municipality, county) VALUES
                (2, 'zagreb', 'Zagreb', 'Grad Zagreb', 'Grad Zagreb'),
                (3, 'buzin', 'Buzin', 'Zagreb', 'Grad Zagreb'),
                (4, 'lucko', 'Lučko', 'Zagreb', 'Grad Zagreb'),
                (5, 'other-county', 'Other county', 'Zagreb', 'Zagrebačka županija'),
                (6, 'other-municipality', 'Other town', 'Other town', 'Grad Zagreb'),
                -- cjena-hr#46 Luna FIX: seats whose registry label uses the
                -- OTHER administrative prefixes the query strips (Općina /
                -- Town of / Municipality of) must expand to their
                -- settlements exactly like the Grad seat above. Separate
                -- counties keep the Zagreb assertions untouched.
                -- 'cross-county' shares opcina-seat's normalized
                -- municipality name but a different county — the county
                -- boundary must still exclude it.
                (7, 'opcina-seat', 'Seatville', 'Općina Seatville', 'Prefix County'),
                (8, 'opcina-member', 'Memberland', 'Seatville', 'Prefix County'),
                (9, 'townof-seat', 'Othertown', 'Town of Othertown', 'Prefix County'),
                (10, 'townof-member', 'Othermember', 'Othertown', 'Prefix County'),
                (11, 'muni-seat', 'Thirdtown', 'Municipality of Thirdtown', 'Prefix County'),
                (12, 'muni-member', 'Thirdmember', 'Thirdtown', 'Prefix County'),
                (13, 'cross-county', 'Crossland', 'Seatville', 'Other Prefix County');

            INSERT INTO cjena.store_town
                (store_key, chain_code, store_code, town_slug, city) VALUES
                ('tisak:Z', 'tisak', 'Z', 'zagreb', 'Zagreb'),
                ('tisak:B', 'tisak', 'B', 'buzin', 'Zagreb'),
                ('inovine:L', 'inovine', 'L', 'lucko', 'Zagreb'),
                ('tisak:C', 'tisak', 'C', 'other-county', 'Zagreb'),
                ('tisak:M', 'tisak', 'M', 'other-municipality', 'Zagreb'),
                ('prefx:O1', 'prefxchain', 'O1', 'opcina-seat', 'Seatville'),
                ('prefx:O2', 'prefxchain', 'O2', 'opcina-member', 'Memberland'),
                ('prefx:T1', 'prefxchain', 'T1', 'townof-seat', 'Othertown'),
                ('prefx:T2', 'prefxchain', 'T2', 'townof-member', 'Othermember'),
                ('prefx:M1', 'prefxchain', 'M1', 'muni-seat', 'Thirdtown'),
                ('prefx:M2', 'prefxchain', 'M2', 'muni-member', 'Thirdmember'),
                ('prefx:X1', 'prefxchain', 'X1', 'cross-county', 'Crossland');
        """)
    finally:
        await conn.close()


@pytest.fixture
def client(scratch_db, monkeypatch):
    """TestClient whose v2 pool is a real ReadOnlyDatabase on the scratch DB.

    The pool is connected inside the app lifespan so the asyncpg pool is
    created on the event loop TestClient runs (cross-loop use would fail).
    """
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


def _row(client, code: str) -> dict:
    body = client.get("/v2/towns/seed-808/stores/", params={"limit": 500}).json()
    assert body["count"] == 4, f"expected 4 seeded rows, got {body['count']}"
    for s in body["stores"]:
        if s["store_code"] == code:
            return s
    raise AssertionError(f"store_code {code} missing from the response")


def test_kiosk_row_falls_back_to_public_stores(client):
    """The Delnice defect shape: mapping row has NULL address/city/zipcode
    (coordinate-only geocode row); public.stores holds the real values.
    Before the fix this returned address=null, city=null and the town store
    list rendered a code-only fallback name."""
    s = _row(client, "KIOSK-1")
    assert s["address"] == "Supilova kod kbr 43"
    assert s["city"] == "Seedtown"
    assert s["zipcode"] == "51300"
    # Coordinates were present in the mapping row; the fallback must not
    # change them.
    assert s["lat"] == pytest.approx(45.3951215)
    assert s["lon"] == pytest.approx(14.8001463)
    assert s["imported"] is True


def test_mapped_row_keeps_store_town_values(client):
    """Zero-regression guard: where the mapping table carries a value it
    stays authoritative — the diacritic address is returned byte-identical
    even though public.stores holds an ASCII-folded variant."""
    s = _row(client, "MAPPED-1")
    assert s["address"] == "Podštore 1"
    assert s["city"] == "Seedtown"
    assert s["zipcode"] == "51300"


def test_unimported_row_stays_null_and_imported_false(client):
    """No public.stores counterpart: the LEFT JOIN keeps the row with
    imported=false and the address stays null (nothing to fall back to)."""
    s = _row(client, "UNIMPORTED-1")
    assert s["imported"] is False
    assert s["address"] is None
    assert s["city"] is None


def test_reverse_direction_keeps_store_town_coords(client):
    """The Delnice ina S151 direction: mapping row carries coordinates,
    public.stores has none — the mapping coordinates must survive."""
    s = _row(client, "REVERSE-1")
    assert s["lat"] == pytest.approx(45.3971423)
    assert s["lon"] == pytest.approx(14.7992593)
    assert s["address"] == "Skolska 1"


def test_municipality_seat_lists_exact_and_settlement_stores(client):
    response = client.get("/v2/towns/zagreb/stores/")
    assert response.status_code == 200
    stores = response.json()["stores"]
    assert [row["store_code"] for row in stores] == ["Z", "L", "B"]
    assert [(row["town_slug"], row["town_name"]) for row in stores] == [
        ("zagreb", "Zagreb"),
        ("lucko", "Lučko"),
        ("buzin", "Buzin"),
    ]
    assert stores[-1]["city"] == "Zagreb"
    assert stores[-1]["imported"] is False


def test_settlement_selection_stays_local(client):
    response = client.get("/v2/towns/buzin/stores/")
    assert response.status_code == 200
    assert [row["store_code"] for row in response.json()["stores"]] == ["B"]


def test_municipality_pagination_counts_chain_filtered_settlements(client):
    path = "/v2/towns/zagreb/stores/"
    first = client.get(path, params={"chains": "tisak", "limit": 1})
    second = client.get(path, params={"chains": "tisak", "limit": 1, "offset": 1})
    assert first.status_code == second.status_code == 200
    first_page, second_page = first.json(), second.json()
    assert [row["store_code"] for row in first_page["stores"]] == ["Z"]
    assert [row["store_code"] for row in second_page["stores"]] == ["B"]
    assert first_page["total"] == second_page["total"] == 2
    assert first_page["has_more"] is True
    assert second_page["has_more"] is False


def test_opcina_prefix_seat_lists_settlement_stores(client):
    # cjena-hr#46 Luna FIX: an "Općina <seat>" registry label is stripped
    # by the query's normalization, so this seat lists its settlements
    # exactly like the Grad seat above. 'cross-county' shares the
    # normalized municipality name but sits in a different county — the
    # county boundary must still exclude it (only O1 + O2 come back).
    response = client.get("/v2/towns/opcina-seat/stores/")
    assert response.status_code == 200
    stores = response.json()["stores"]
    assert [row["store_code"] for row in stores] == ["O1", "O2"]
    assert [(row["town_slug"], row["town_name"]) for row in stores] == [
        ("opcina-seat", "Seatville"),
        ("opcina-member", "Memberland"),
    ]
    assert stores[-1]["imported"] is False


def test_town_of_prefix_seat_lists_settlement_stores(client):
    # Same normalization coverage for the "Town of " prefix.
    response = client.get("/v2/towns/townof-seat/stores/")
    assert response.status_code == 200
    stores = response.json()["stores"]
    assert [row["store_code"] for row in stores] == ["T1", "T2"]
    assert [row["town_slug"] for row in stores] == ["townof-seat", "townof-member"]


def test_municipality_of_prefix_seat_lists_settlement_stores(client):
    # Same normalization coverage for the "Municipality of " prefix.
    response = client.get("/v2/towns/muni-seat/stores/")
    assert response.status_code == 200
    stores = response.json()["stores"]
    assert [row["store_code"] for row in stores] == ["M1", "M2"]
    assert [row["town_slug"] for row in stores] == ["muni-seat", "muni-member"]
