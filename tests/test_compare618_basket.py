"""Regression tests for bureksirovic-web/cjena-hr#618 (S2).

Issue: "incomplete basket is labelled cheapest, and the three-store fuel
estimate omits one store." Repro data (Virovitica, EANs 8594163901493,
4750456005079, 3856025806502): zero complete single stores and zero
complete pairs in the town — only a three-store combination completes the
basket.

The crawler/API side contracts these tests pin down:

1. An incomplete basket is NEVER labelled cheapest: ``/v2/basket/`` returns
   ``ranking`` containing COMPLETE stores only and ``cheapest`` is the first
   ranked store or ``null``. With no complete store, ``cheapest`` is null —
   the web hero must then render the honest "best partial" label (the web
   label bug itself is filed against cjena-hr; see compare-618-report.md).
2. The three-store plan includes ALL THREE stores: ``/v2/basket/plan/``
   returns ``three_store`` with ``store_a``, ``store_b`` AND ``store_c``
   present and distinct, and the plan ``note`` names all three stores. (The
   web fuel-estimate path that measures only two of the three is filed
   against cjena-hr; the API already carries every store the estimate needs.)

The scenario is seeded deterministically into a private scratch database
(same pattern as tests/test_radius_spatial.py): three stores, three items,
each store carries exactly ONE item — no complete store, no complete pair,
only the three-store combination completes. Public data only; the live
``cjena`` database is never touched.

Run:
    CJENA_REQUIRE_DB=1 uv run --frozen pytest tests/test_compare618_basket.py -v
"""

from __future__ import annotations

import subprocess
from contextlib import asynccontextmanager
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from service.db.ro import ReadOnlyDatabase
from tests._db_provision import deprovision, provision_scratch, require_local_postgres

# The three EANs from the issue repro (public product data).
EAN_A = "8594163901493"
EAN_B = "4750456005079"
EAN_C = "3856025806502"
EANS = [EAN_A, EAN_B, EAN_C]

TOWN_SLUG = "seed618"
TOWN_NAME = "Seed 618"

# One chain+store per item: store A carries EAN_A only, B carries EAN_B
# only, C carries EAN_C only. Prices are distinct so the three-store total
# is unambiguous (1.11 + 2.22 + 3.33 = 6.66).
STORES = [
    ("s618a", "S-A", "Seed Store A", "1.11"),
    ("s618b", "S-B", "Seed Store B", "2.22"),
    ("s618c", "S-C", "Seed Store C", "3.33"),
]
EXPECTED_TOTAL = "6.66"


def _pg_superuser(sql: str, database: str) -> None:
    """Run SQL as the postgres superuser via sudo; fail loudly on error."""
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
    """Seed the #618 scenario: 3 stores x 3 items, each store missing 2.

    - public.chains/stores/products/chain_products/prices come from the real
      psql.sql schema (applied by provision_scratch).
    - cjena.towns / cjena.store_town are minimal stand-ins carrying only the
      columns the router queries (same approach as test_radius_spatial.py).
    """
    role = provision.role
    chain_rows = ",\n    ".join(f"('{code}')" for code, _, _, _ in STORES)
    store_rows = ",\n    ".join(
        f"((SELECT id FROM public.chains WHERE code = '{code}'), '{scode}', "
        f"'{name}', 45.83, 17.38)"
        for code, scode, name, _ in STORES
    )
    # chain_products: chain X carries item X. products insert first.
    product_rows = ",\n    ".join(
        f"('{ean}', 'Seed Brand {i}', 'Seed Item {i}', 1.0, 'kom')"
        for i, ean in enumerate(EANS)
    )
    cp_rows = ",\n    ".join(
        f"((SELECT id FROM public.chains WHERE code = '{code}'), "
        f"(SELECT id FROM public.products WHERE ean = '{ean}'), "
        f"'CP-{code}', 'Seed Item {code}')"
        for (code, _, _, _), ean in zip(STORES, EANS)
    )
    price_rows = ",\n    ".join(
        f"((SELECT id FROM public.chain_products WHERE code = 'CP-{code}'), "
        f"(SELECT id FROM public.stores WHERE code = '{scode}'), "
        f"CURRENT_DATE, {price}, TRUE)"
        for (code, scode, _, price) in STORES
    )
    mapping_rows = ",\n    ".join(
        f"('{code}:{scode}', '{TOWN_SLUG}', '{code}', '{scode}')"
        for code, scode, _, _ in STORES
    )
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
    city VARCHAR(100),
    zipcode VARCHAR(20),
    lat DOUBLE PRECISION,
    lon DOUBLE PRECISION
);
INSERT INTO public.chains (code) VALUES
    {chain_rows}
    ON CONFLICT (code) DO NOTHING;
INSERT INTO public.stores (chain_id, code, address, lat, lon) VALUES
    {store_rows};
INSERT INTO public.products (ean, brand, name, quantity, unit) VALUES
    {product_rows};
INSERT INTO public.chain_products (chain_id, product_id, code, name) VALUES
    {cp_rows};
INSERT INTO public.prices (chain_product_id, store_id, price_date, regular_price, available) VALUES
    {price_rows};
INSERT INTO cjena.towns (slug, name, lat, lon) VALUES
    ('{TOWN_SLUG}', '{TOWN_NAME}', 45.83, 17.38);
INSERT INTO cjena.store_town (store_key, town_slug, chain_code, store_code) VALUES
    {mapping_rows};
GRANT USAGE ON SCHEMA cjena TO {role};
GRANT USAGE ON SCHEMA public TO {role};
GRANT SELECT ON ALL TABLES IN SCHEMA cjena TO {role};
GRANT SELECT ON ALL TABLES IN SCHEMA public TO {role};
"""
    _pg_superuser(sql, provision.database)


@pytest.fixture(scope="module")
def seeded_pg():
    """Scratch DB with the real schema + the #618 scenario seeded."""
    require_local_postgres()
    provision = provision_scratch(with_schema=True)
    try:
        _seed_scratch_db(provision)
        yield provision
    finally:
        deprovision(provision)


@pytest.fixture
def seeded_client(seeded_pg, monkeypatch):
    """TestClient whose v2 pool is a real ReadOnlyDatabase on the scratch DB."""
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


def test_scenario_is_genuinely_incomplete(seeded_client):
    """Sanity: the seeded town reproduces the issue shape — no complete
    store, no complete pair, cheapest is null. If this fails, the other two
    tests prove nothing."""
    r = seeded_client.get(f"/v2/basket/?town={TOWN_SLUG}&eans={','.join(EANS)}")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["items_requested"] == 3
    assert body["unknown_eans"] == []
    stores = body["stores"]
    assert len(stores) == 3
    # Every store is incomplete (each carries exactly one of the three).
    for s in stores:
        assert s["complete"] is False, s
        assert s["total"] is None, s
        assert s["missing_count"] == 2, s
        assert sorted(s["missing_eans"]) == sorted(
            e
            for e in EANS
            if e not in {i["ean"] for i in s["items"] if i["price"] is not None}
        )
    # The API contract that keeps an incomplete basket out of "cheapest":
    # ranking holds COMPLETE stores only; with none complete, both are empty.
    assert body["ranking"] == []
    assert body["cheapest"] is None


def test_incomplete_basket_never_labelled_cheapest(seeded_client):
    """#618 part 1: with no complete store, the API must not name a cheapest.

    ``cheapest`` is null (not the best partial store), so the web hero cannot
    take a complete-basket label from it; the honest partial label lives on
    the web side (filed against cjena-hr).
    """
    r = seeded_client.get(f"/v2/basket/?town={TOWN_SLUG}&eans={','.join(EANS)}")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["cheapest"] is None
    assert body["ranking"] == []
    # Belt and braces: no ranked row may be incomplete, ever.
    for row in body["ranking"]:
        assert row["complete"] is True


def test_three_store_plan_includes_all_three_stores(seeded_client):
    """#618 part 2: the plan must carry ALL THREE stores of the combination.

    The web fuel estimate dropped the third store because it only measured
    two; the API response is the input the estimate must use. Here store_a,
    store_b AND store_c are all present and distinct, the total is the sum
    of the three prices, and the note names all three stores.
    """
    r = seeded_client.post(
        "/v2/basket/plan/",
        json={
            "town": TOWN_SLUG,
            "items": [{"ean": e, "qty": 1} for e in EANS],
        },
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["items_requested"] == 3
    assert body["unknown_eans"] == []
    # No single store and no pair completes: only the three-store plan can.
    assert body["single"] is None
    assert body["pair"] is None
    three = body["three_store"]
    assert three is not None, "three-store plan missing entirely"
    refs = [three["store_a"], three["store_b"], three["store_c"]]
    assert all(ref is not None for ref in refs), refs
    ids = {ref["store_id"] for ref in refs}
    assert len(ids) == 3, f"store refs not distinct: {refs}"
    # Total is the sum of the three seeded prices.
    assert str(three["total"]) == EXPECTED_TOTAL, three["total"]
    # The note must name all three stores (web translates it; the crawler
    # side must not drop one — the exact defect #618 part 2 hit on web).
    note = body["note"]
    for ref in refs:
        assert ref["address"] in note, f"note omits store {ref['address']}: {note}"
