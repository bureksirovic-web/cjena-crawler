"""Issue #800 (S3): basket rows must carry `store_type` so the F7 petrol-station
filter can distinguish store types.

Root cause: the GET /v2/basket ranking rows and the POST /v2/basket/plan
single/pair/three_store store objects did not carry `store_type` — the SELECTs
did not join ``public.stores`` for its ``type`` column (the column already
exists and is exposed by the /stores endpoint and, since cjena-hr#562, by the
GET /v2/basket ``stores`` rows).

The fix (API side only) selects ``s.type AS store_type`` off the
``public.stores`` join in:
- GET /v2/basket: the ``ranking`` rows (and ``cheapest``, which is
  ``ranking[0]``);
- POST /v2/basket/plan: every store object the plan returns (``single``,
  ``pair.store_a``/``store_b``, ``three_store.store_a``/``store_b``/``store_c``),
  which all go through ``_store_ref``.

These tests run against the project's per-run scratch-DB provisioner
(tests/_db_provision.py, issue #193 pattern): a unique database + private role
per run, never the live cjena DB. They SKIP without a local postgres unless
``CJENA_REQUIRE_DB=1`` (fail-closed rig mode, R6).

``cjena.towns`` / ``cjena.store_town`` here are minimal mirrors of
service/db/cjena_schema.sql covering only the columns the basket endpoints
read (the full cjena schema is heavier than this regression needs). The public
tables (chains/stores/products/chain_products/prices) come from
service/db/psql.sql via ``provision_scratch(with_schema=True)``.
"""

from __future__ import annotations

import asyncio
import datetime as dt
from decimal import Decimal
from unittest import mock

import asyncpg
import pytest

from tests._db_provision import (
    deprovision,
    provision_scratch,
    require_local_postgres,
)
from tests.test_provenance_db import _su

import service.routers.v2 as v2
from service.routers.v2 import BasketPlanItem, BasketPlanRequest

# Minimal mirrors of service/db/cjena_schema.sql — only the columns the basket
# endpoints read. cjena.towns: _resolve_town / _resolve_town_with_mapping read
# id, slug, name, municipality, county, lat, lon. cjena.store_town: the store
# queries read town_slug, chain_code, store_code, address, lat, lon.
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
        # tests/test_freshness_36of36.py).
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
    """Seed three towns, one per plan shape the fix must cover.

    - scratch-single: one store that carries the only item -> the store is
      COMPLETE, so GET /v2/basket ranks it and POST /basket/plan recommends
      "single".
    - scratch-pair: two stores, each carrying one of two items -> no single
      store completes, a two-store visit is a completion claim -> "pair".
    - scratch-three: three stores, each carrying one of three items -> no
      single, no pair completes, a three-store visit is the completion ->
      "multi" (three_store).

    Every store is seeded with a real ``public.stores.type`` so the assertions
    can require a NON-NULL store_type equal to the seeded value (proving the
    value comes from the join, not an invented map).
    """
    conn = await asyncpg.connect(dsn)
    try:
        # A date strictly before today so `price_date <= today` always holds,
        # regardless of when the suite runs.
        price_date = dt.date.today() - dt.timedelta(days=1)

        async def chain(code: str) -> int:
            row = await conn.fetchrow("SELECT id FROM chains WHERE code = $1", code)
            if row:
                return row["id"]
            return await conn.fetchval(
                "INSERT INTO chains (code) VALUES ($1) RETURNING id", code
            )

        async def store(chain_id: int, code: str, stype: str | None) -> int:
            return await conn.fetchval(
                "INSERT INTO stores (chain_id, code, type) VALUES ($1, $2, $3) "
                "RETURNING id",
                chain_id,
                code,
                stype,
            )

        async def product(ean: str) -> int:
            return await conn.fetchval(
                "INSERT INTO products (ean) VALUES ($1) RETURNING id", ean
            )

        async def chain_product(chain_id: int, product_id: int, code: str) -> int:
            return await conn.fetchval(
                "INSERT INTO chain_products (chain_id, product_id, code, name) "
                "VALUES ($1, $2, $3, $4) RETURNING id",
                chain_id,
                product_id,
                code,
                f"cp {code}",
            )

        async def price(cp_id: int, store_id: int, amount: str) -> None:
            await conn.execute(
                "INSERT INTO prices (chain_product_id, store_id, price_date, "
                "regular_price) VALUES ($1, $2, $3, $4)",
                cp_id,
                store_id,
                price_date,
                Decimal(amount),
            )

        async def town(tid: int, slug: str, name: str) -> None:
            await conn.execute(
                "INSERT INTO cjena.towns (id, slug, name, lat, lon) "
                "VALUES ($1, $2, $3, $4, $5)",
                tid,
                slug,
                name,
                45.8,
                15.9,
            )

        async def mapping(
            store_key: str, chain_code: str, store_code: str, town_slug: str
        ) -> None:
            await conn.execute(
                "INSERT INTO cjena.store_town (store_key, chain_code, store_code, "
                "town_slug) VALUES ($1, $2, $3, $4)",
                store_key,
                chain_code,
                store_code,
                town_slug,
            )

        # --- scratch-single: one complete store ------------------------------
        await town(1, "scratch-single", "Single Town")
        alpha = await chain("alpha")
        s1 = await store(alpha, "S1", "benzinska_postaja")
        await mapping("alpha:S1", "alpha", "S1", "scratch-single")
        p_single = await product("E_SINGLE")
        cp_single = await chain_product(alpha, p_single, "CP_SINGLE")
        await price(cp_single, s1, "5.00")

        # --- scratch-pair: two stores, one item each -------------------------
        await town(2, "scratch-pair", "Pair Town")
        beta = await chain("beta")
        gamma = await chain("gamma")
        sb = await store(beta, "SB", "super")
        sg = await store(gamma, "SG", "kiosk")
        await mapping("beta:SB", "beta", "SB", "scratch-pair")
        await mapping("gamma:SG", "gamma", "SG", "scratch-pair")
        p_x = await product("E_X")
        p_y = await product("E_Y")
        cp_x = await chain_product(beta, p_x, "CP_X")
        cp_y = await chain_product(gamma, p_y, "CP_Y")
        await price(cp_x, sb, "5.00")
        await price(cp_y, sg, "5.00")

        # --- scratch-three: three stores, one item each ----------------------
        await town(3, "scratch-three", "Three Town")
        delta = await chain("delta")
        eps = await chain("eps")
        zeta = await chain("zeta")
        sd = await store(delta, "SD", "super")
        se = await store(eps, "SE", "kiosk")
        sz = await store(zeta, "SZ", "benzinska_postaja")
        await mapping("delta:SD", "delta", "SD", "scratch-three")
        await mapping("eps:SE", "eps", "SE", "scratch-three")
        await mapping("zeta:SZ", "zeta", "SZ", "scratch-three")
        p_p = await product("E_P")
        p_q = await product("E_Q")
        p_r = await product("E_R")
        cp_p = await chain_product(delta, p_p, "CP_P")
        cp_q = await chain_product(eps, p_q, "CP_Q")
        cp_r = await chain_product(zeta, p_r, "CP_R")
        await price(cp_p, sd, "5.00")
        await price(cp_q, se, "5.00")
        await price(cp_r, sz, "5.00")
    finally:
        await conn.close()


def _call(dsn: str, coro_factory):
    """Run an endpoint coroutine against the scratch DB (no HTTP server).

    Mirrors tests/test_freshness_36of36.py::_freshness: the v2 pool is faked
    with a thin asyncpg-backed double exposing fetch/fetchrow.
    """

    async def _go():
        conn = await asyncpg.connect(dsn)
        try:

            class _DB:
                async def fetch(self, sql, *args, **kw):
                    return await conn.fetch(sql, *args, **kw)

                async def fetchrow(self, sql, *args, **kw):
                    return await conn.fetchrow(sql, *args, **kw)

            db = _DB()
            with mock.patch.object(v2, "_v2db", lambda: db):
                return await coro_factory()
        finally:
            await conn.close()

    return asyncio.run(_go())


# ---------------------------------------------------------------------------
# GET /v2/basket — every store row (and every ranking row) carries store_type
# ---------------------------------------------------------------------------


def test_basket_store_rows_carry_non_null_store_type(scratch_db):
    """Every store row in the basket response carries a non-null store_type
    equal to the REAL public.stores.type (the seeded value), not an invented
    map."""
    body = _call(
        scratch_db.dsn,
        lambda: v2.basket(
            town="scratch-single",
            eans="E_SINGLE",
            chains=None,
            include_unavailable=False,
        ),
    )
    stores = body["stores"]
    assert stores, "expected at least one store row"
    for s in stores:
        assert "store_type" in s, "store_type key must be present"
        assert s["store_type"] is not None, (
            f"store {s['store_code']} has a null store_type (#800 regression)"
        )
        assert s["store_type"] == "benzinska_postaja"


def test_basket_ranking_rows_carry_non_null_store_type(scratch_db):
    """The ranking rows (and `cheapest`, which is ranking[0]) carry the same
    non-null store_type — the gap #800 names for GET /v2/basket."""
    body = _call(
        scratch_db.dsn,
        lambda: v2.basket(
            town="scratch-single",
            eans="E_SINGLE",
            chains=None,
            include_unavailable=False,
        ),
    )
    # The single store is complete (it carries the only item), so it ranks.
    assert body["ranking"], "a complete store must appear in the ranking"
    for r in body["ranking"]:
        assert "store_type" in r, "ranking row must carry store_type"
        assert r["store_type"] is not None, "ranking store_type must be non-null"
        assert r["store_type"] == "benzinska_postaja"
    assert body["cheapest"] is not None
    assert body["cheapest"]["store_type"] == "benzinska_postaja"


# ---------------------------------------------------------------------------
# POST /v2/basket/plan — single / pair / three_store objects carry store_type
# ---------------------------------------------------------------------------


def test_plan_single_object_carries_store_type(scratch_db):
    body = _call(
        scratch_db.dsn,
        lambda: v2.basket_plan(
            BasketPlanRequest(
                town="scratch-single",
                items=[BasketPlanItem(ean="E_SINGLE", qty=1)],
            )
        ),
    )
    assert body["recommendation"] == "single"
    assert body["single"] is not None
    assert body["single"]["store_type"] == "benzinska_postaja"


def test_plan_pair_objects_carry_store_type(scratch_db):
    """No single store completes; the two-store completion claim carries
    store_type on both store_a and store_b."""
    body = _call(
        scratch_db.dsn,
        lambda: v2.basket_plan(
            BasketPlanRequest(
                town="scratch-pair",
                items=[
                    BasketPlanItem(ean="E_X", qty=1),
                    BasketPlanItem(ean="E_Y", qty=1),
                ],
            )
        ),
    )
    assert body["recommendation"] == "pair"
    assert body["pair"] is not None
    types = set()
    for key in ("store_a", "store_b"):
        obj = body["pair"][key]
        assert "store_type" in obj, f"pair.{key} must carry store_type"
        assert obj["store_type"] is not None, f"pair.{key} store_type must be non-null"
        types.add(obj["store_type"])
    assert types == {"super", "kiosk"}


def test_plan_three_store_objects_carry_store_type(scratch_db):
    """No single, no pair completes; the three-store completion claim carries
    store_type on store_a, store_b and store_c."""
    body = _call(
        scratch_db.dsn,
        lambda: v2.basket_plan(
            BasketPlanRequest(
                town="scratch-three",
                items=[
                    BasketPlanItem(ean="E_P", qty=1),
                    BasketPlanItem(ean="E_Q", qty=1),
                    BasketPlanItem(ean="E_R", qty=1),
                ],
            )
        ),
    )
    assert body["recommendation"] == "multi"
    assert body["three_store"] is not None
    types = set()
    for key in ("store_a", "store_b", "store_c"):
        obj = body["three_store"][key]
        assert "store_type" in obj, f"three_store.{key} must carry store_type"
        assert obj["store_type"] is not None, (
            f"three_store.{key} store_type must be non-null"
        )
        types.add(obj["store_type"])
    assert types == {"super", "kiosk", "benzinska_postaja"}


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-v"]))
