"""cjena-hr#1210 (S2): statement_timeout cancellations on the town-resolution
and price-assembly paths of GET /v2/search/ must degrade to an honest 200
(``degraded: true``, partial-results notice in the UI), never escape as 500.

Prod evidence (fix-1210-timeout-report.md): 2026-12-10 13:57:36
``q=kikiriki+maslac&town=djakovo`` → 500 from a cancelled town-slug PK lookup
(``_product_store_scope`` → ``_resolve_town_with_mapping``), 13:59:04 → 500
from ``_town_store_ids``, 14:15:31 → 500 from ``_latest_prices``. The
trigram-match step already degraded (#822, tests/test_search_timeout_822.py);
this file pins the same convention for the two previously unguarded steps.
"""

from __future__ import annotations

from contextlib import asynccontextmanager, contextmanager

import pytest
from asyncpg import PostgresError
from fastapi import FastAPI
from fastapi.testclient import TestClient

from service.db.ro import ReadOnlyDatabase
from service.ratelimit import SlidingWindowRateLimiter
from tests._db_provision import (
    _pg,
    deprovision,
    provision_scratch,
    reload_cjena_schema,
    require_local_postgres,
)

QUERY = "kikiriki maslac"
TOWN = "djakovo"
SEED_EAN = "1210000000001"
SEED_CHAIN = "s1210"
SEED_STORE = "s1210"
SEED_CP_CODE = "CP-1210"
SEED_PRICE_DATE = "2026-01-01"  # strictly in the past => always <= any run date

# SQL markers for the injection points, all verified unique to the intended
# call sites in service/routers/v2.py at the time of writing:
#   "cjena.towns WHERE slug"  -> _resolve_town / _resolve_town_with_mapping
#                                (fetchrow, the 13:57:36 prod frame)
#   "cjena.v_store_town"      -> _town_store_ids (fetch, the 13:59:04 frame)
#   "p.chain_product_id = ANY($1::int[])" -> _latest_prices (fetch, the
#                                14:15:31 frame). PR #237 / #180 S2 switched
#                                _latest_prices from the "AS listing(id)"
#                                history probe to the materialised
#                                cjena.current_store_prices projection, whose
#                                WHERE clause is p.chain_product_id =
#                                ANY($1::int[]). The search SQL correlates
#                                (p.chain_product_id = cp.id) and the nearby
#                                probe keys on listing.id, so this fragment is
#                                unique to the _latest_prices fetch.
TOWN_LOOKUP_MARKER = "cjena.towns WHERE slug"
TOWN_STORES_MARKER = "cjena.v_store_town"
LATEST_PRICES_MARKER = "p.chain_product_id = ANY($1::int[])"


class InjectTimeoutDB:
    """Force real statement_timeout cancellations on selected search steps.

    The cancellation is genuine, not a mocked exception: the wrapped fetch
    runs ``pg_sleep(1)`` under a 50 ms transaction-local statement_timeout
    so asyncpg raises ``QueryCanceledError`` exactly as the saturated prod
    pool did (same mechanism as tests/test_search_timeout_822.py).
    """

    def __init__(
        self,
        real,
        *,
        fail_town_lookup=False,
        fail_town_stores=False,
        fail_latest_prices=False,
        other_error=None,
    ):
        self._real = real
        self.fail_town_lookup = fail_town_lookup
        self.fail_town_stores = fail_town_stores
        self.fail_latest_prices = fail_latest_prices
        self.other_error = other_error
        self.calls: list[str] = []

    async def _cancel(self, set_config=()) -> None:
        await self._real.fetch(
            "SELECT pg_sleep(1)",
            set_config=(*set_config, ("statement_timeout", "50ms")),
        )
        pytest.fail("the injected statement should have timed out")

    async def fetch(self, sql, *args, set_config=()):
        if TOWN_STORES_MARKER in sql and self.fail_town_stores:
            self.calls.append("town_stores")
            if self.other_error is not None:
                raise self.other_error
            await self._cancel(set_config)
        if LATEST_PRICES_MARKER in sql and self.fail_latest_prices:
            self.calls.append("latest_prices")
            if self.other_error is not None:
                raise self.other_error
            await self._cancel(set_config)
        return await self._real.fetch(sql, *args, set_config=set_config)

    async def fetchrow(self, sql, *args):
        if TOWN_LOOKUP_MARKER in sql and self.fail_town_lookup:
            self.calls.append("town_lookup")
            if self.other_error is not None:
                raise self.other_error
            await self._cancel()
        return await self._real.fetchrow(sql, *args)

    async def fetchval(self, sql, *args):
        return await self._real.fetchval(sql, *args)


# --------------------------------------------------------------------------
# Scratch-DB provisioning + seeding (real schema, real rows, real town)
# --------------------------------------------------------------------------


def _seed_1210(provision) -> None:
    """Seed the cjena schema, the Djakovo town mapping and one priced product."""
    reload_cjena_schema(provision)
    _pg(
        f"""
INSERT INTO cjena.towns (slug, name) VALUES ('{TOWN}', 'Đakovo');
INSERT INTO public.chains (code) VALUES ('{SEED_CHAIN}')
    ON CONFLICT (code) DO NOTHING;
INSERT INTO public.products (ean, brand, name, quantity, unit)
VALUES ('{SEED_EAN}', 'TEST BRAND', 'Kikiriki Maslac 385 g', 0.385, 'kg')
    ON CONFLICT (ean) DO NOTHING;
INSERT INTO public.chain_products (chain_id, product_id, code, name, brand)
VALUES (
    (SELECT id FROM public.chains WHERE code = '{SEED_CHAIN}'),
    (SELECT id FROM public.products WHERE ean = '{SEED_EAN}'),
    '{SEED_CP_CODE}', 'Kikiriki Maslac 385 g', 'TEST BRAND')
    ON CONFLICT (chain_id, code) DO NOTHING;
INSERT INTO public.stores (chain_id, code)
VALUES ((SELECT id FROM public.chains WHERE code = '{SEED_CHAIN}'), '{SEED_STORE}')
    ON CONFLICT (chain_id, code) DO NOTHING;
INSERT INTO cjena.store_town
    (store_key, chain_code, store_code, town_slug, method, confidence)
VALUES ('{SEED_STORE}', '{SEED_CHAIN}', '{SEED_STORE}', '{TOWN}', 'manual', 1)
    ON CONFLICT DO NOTHING;
INSERT INTO public.prices (chain_product_id, store_id, price_date, regular_price, available)
VALUES (
    (SELECT id FROM public.chain_products WHERE code = '{SEED_CP_CODE}'),
    (SELECT id FROM public.stores WHERE code = '{SEED_STORE}'),
    '{SEED_PRICE_DATE}', 2.49, TRUE)
    ON CONFLICT (chain_product_id, store_id, price_date) DO NOTHING;
GRANT USAGE ON SCHEMA public, cjena TO {provision.role};
GRANT SELECT ON ALL TABLES IN SCHEMA public, cjena TO {provision.role};
""",
        database=provision.database,
    )


@pytest.fixture(scope="module")
def seeded_pg():
    """A fresh scratch DB with the real schema + the #1210 seed rows."""
    require_local_postgres()
    provision = provision_scratch(with_schema=True)
    try:
        _seed_1210(provision)
        yield provision
    finally:
        deprovision(provision)


@contextmanager
def _search_client(
    provision,
    monkeypatch,
    *,
    fail_town_lookup=False,
    fail_town_stores=False,
    fail_latest_prices=False,
    other_error=None,
    raise_server_exceptions=True,
):
    """A TestClient on the real v2 router, pool on the scratch DB, with the
    injected cancellation points wired. Rate limiter widened so the handful
    of requests here never 429."""
    import service.routers.v2 as v2mod

    db = ReadOnlyDatabase(provision.dsn, min_size=1, max_size=1)
    wrapper = InjectTimeoutDB(
        db,
        fail_town_lookup=fail_town_lookup,
        fail_town_stores=fail_town_stores,
        fail_latest_prices=fail_latest_prices,
        other_error=other_error,
    )
    monkeypatch.setattr(v2mod, "_v2db", lambda: wrapper)
    monkeypatch.setattr(v2mod, "_limiter", SlidingWindowRateLimiter(1_000_000))

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        await db.connect()
        try:
            yield
        finally:
            await db.close()

    app = FastAPI(lifespan=lifespan)
    app.include_router(v2mod.router, prefix="/v2")
    with TestClient(app, raise_server_exceptions=raise_server_exceptions) as client:
        yield client, wrapper.calls


# --------------------------------------------------------------------------
# 1. Baseline: the seeded town-scoped search works without injection
# --------------------------------------------------------------------------


def test_town_scoped_search_baseline_returns_priced_product(seeded_pg, monkeypatch):
    """Falsifiability guard: with no cancellation injected the town-scoped
    search returns the seeded priced product and NO degraded marker — the
    degraded 200s below are caused by the injections, not by the seed."""
    with _search_client(seeded_pg, monkeypatch) as (client, calls):
        r = client.get("/v2/search/", params={"q": QUERY, "town": TOWN})
    assert r.status_code == 200, r.text
    assert calls == []
    body = r.json()
    assert "degraded" not in body
    assert [product["ean"] for product in body["products"]] == [SEED_EAN]
    priced = [
        ch["min_price"]
        for ch in body["products"][0]["chains"]
        if ch.get("min_price") is not None
    ]
    assert priced == [pytest.approx(2.49)]


# --------------------------------------------------------------------------
# 2. The regression guards: cancellations degrade to honest 200s, never 500s
# --------------------------------------------------------------------------


def test_town_lookup_timeout_degrades_to_200(seeded_pg, monkeypatch):
    """The issue's exact failure (prod 13:57:36): cancellation on the
    town-slug PK lookup in _product_store_scope -> _resolve_town_with_mapping
    yields an honest empty-but-200 with degraded=true, not HTTP 500."""
    with _search_client(seeded_pg, monkeypatch, fail_town_lookup=True) as (
        client,
        calls,
    ):
        r = client.get("/v2/search/", params={"q": QUERY, "town": TOWN})
    assert r.status_code == 200, r.text
    assert calls == ["town_lookup"]
    body = r.json()
    assert body["degraded"] is True
    assert body["products"] == []
    assert body["query"] == QUERY
    assert body["town"] == TOWN


def test_town_store_ids_timeout_degrades_to_200(seeded_pg, monkeypatch):
    """Same guard for the sibling cancellation site (prod 13:59:04):
    _town_store_ids cancelled inside _product_store_scope."""
    with _search_client(seeded_pg, monkeypatch, fail_town_stores=True) as (
        client,
        calls,
    ):
        r = client.get("/v2/search/", params={"q": QUERY, "town": TOWN})
    assert r.status_code == 200, r.text
    assert calls == ["town_stores"]
    body = r.json()
    assert body["degraded"] is True
    assert body["products"] == []


def test_latest_prices_timeout_degrades_to_200(seeded_pg, monkeypatch):
    """Price assembly (prod 14:15:31): cancellation on the scoped
    _latest_prices fetch inside _build_products_response yields the same
    honest degraded 200 — the trigram match itself completed."""
    with _search_client(seeded_pg, monkeypatch, fail_latest_prices=True) as (
        client,
        calls,
    ):
        r = client.get("/v2/search/", params={"q": QUERY, "town": TOWN, "limit": 100})
    assert r.status_code == 200, r.text
    assert calls == ["latest_prices"]
    body = r.json()
    assert body["degraded"] is True
    assert body["products"] == []


# --------------------------------------------------------------------------
# 3. Specificity: only QueryCanceledError degrades; genuine DB errors 500
# --------------------------------------------------------------------------


def test_genuine_error_on_town_lookup_still_raises_500(seeded_pg, monkeypatch):
    """``PostgresError`` (parent of ``QueryCanceledError``) is NOT a
    cancellation: a genuine backend failure on the town lookup must still
    surface as 500, not be swallowed into a degraded 200."""
    err = PostgresError("simulated backend failure")
    with _search_client(
        seeded_pg,
        monkeypatch,
        fail_town_lookup=True,
        other_error=err,
        raise_server_exceptions=False,
    ) as (client, calls):
        r = client.get("/v2/search/", params={"q": QUERY, "town": TOWN})
    assert r.status_code == 500, (r.status_code, r.text)
    assert calls == ["town_lookup"]


def test_genuine_error_on_town_store_ids_still_raises_500(seeded_pg, monkeypatch):
    """Luna review finding on PR #252: the injection wrapper only offered
    ``other_error`` on the town-lookup and latest-price paths, while
    ``_town_store_ids`` always ran the timeout injection — the genuine-error
    specificity coverage missed that cancellation site. A genuine
    ``PostgresError`` on the ``cjena.v_store_town`` fetch must still surface
    as 500: the ``except QueryCanceledError`` guard around
    ``_product_store_scope`` catches only cancellations, not genuine backend
    failures."""
    err = PostgresError("simulated backend failure")
    with _search_client(
        seeded_pg,
        monkeypatch,
        fail_town_stores=True,
        other_error=err,
        raise_server_exceptions=False,
    ) as (client, calls):
        r = client.get("/v2/search/", params={"q": QUERY, "town": TOWN})
    assert r.status_code == 500, (r.status_code, r.text)
    assert calls == ["town_stores"]


def test_genuine_error_on_latest_prices_still_raises_500(seeded_pg, monkeypatch):
    err = PostgresError("simulated backend failure")
    with _search_client(
        seeded_pg,
        monkeypatch,
        fail_latest_prices=True,
        other_error=err,
        raise_server_exceptions=False,
    ) as (client, calls):
        r = client.get("/v2/search/", params={"q": QUERY, "town": TOWN})
    assert r.status_code == 500, (r.status_code, r.text)
    assert calls == ["latest_prices"]
