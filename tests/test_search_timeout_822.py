"""Verify search recovery from PostgreSQL statement timeouts (#822)."""

from __future__ import annotations

import os
import subprocess
from contextlib import asynccontextmanager, contextmanager
from urllib.parse import urlsplit, urlunsplit

import pytest
from asyncpg import PostgresError
from fastapi import FastAPI
from fastapi.testclient import TestClient

from service.db.ro import ReadOnlyDatabase
from service.ratelimit import SlidingWindowRateLimiter
from tests._db_provision import deprovision, provision_scratch, require_local_postgres

# Both search modes can match the seeded product for the issue query.
QUERY = "secer bijeli"
NO_MATCH_QUERY = "qqqqq"
SEED_EAN = "8220000000001"
SEED_CHAIN = "s822"
SEED_STORE = "ST-822"
SEED_CP_CODE = "CP-822"
SEED_PRICE_DATE = "2026-01-01"  # strictly in the past => always <= any run date


class InjectTimeoutDB:
    """Force a PostgreSQL timeout for the selected search modes."""

    def __init__(self, real, *, fail_fuzzy=False, fail_lexical=False, other_error=None):
        self._real = real
        self.fail_fuzzy = fail_fuzzy
        self.fail_lexical = fail_lexical
        self.other_error = other_error
        self.search_calls: list[str] = []

    async def fetch(self, sql, *args, set_config=()):
        if "GROUP BY cp.product_id" in sql:
            fuzzy = "%>> lower(immutable_unaccent($1))" in sql
            self.search_calls.append("fuzzy" if fuzzy else "lexical")
            if (fuzzy and self.fail_fuzzy) or (not fuzzy and self.fail_lexical):
                await self._real.fetch(
                    "SELECT pg_sleep(1)",
                    set_config=(*set_config, ("statement_timeout", "50ms")),
                )
                pytest.fail("the test query should have timed out")
            if self.other_error is not None:
                raise self.other_error
        return await self._real.fetch(sql, *args, set_config=set_config)

    async def fetchrow(self, sql, *args):
        return await self._real.fetchrow(sql, *args)

    async def fetchval(self, sql, *args):
        return await self._real.fetchval(sql, *args)


# --------------------------------------------------------------------------
# Scratch-DB provisioning + seeding (real schema, real rows)
# --------------------------------------------------------------------------


def _superuser_sql(sql: str, database: str) -> None:
    """Run SQL as the provisioning superuser (rig: sudo; CI: CJENA_CI_DSN)."""
    admin = os.environ.get("CJENA_CI_DSN", "").strip()
    if admin:
        parts = urlsplit(admin)
        dsn = urlunsplit(parts._replace(path=f"/{database}"))
        cmd = ["psql", dsn, "-v", "ON_ERROR_STOP=1", "-tAc", sql]
    else:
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


def _seed_822(provision) -> None:
    """Seed a real product and price for both search modes."""
    role = provision.role
    sql = f"""
INSERT INTO public.chains (code) VALUES ('{SEED_CHAIN}')
    ON CONFLICT (code) DO NOTHING;
INSERT INTO public.products (ean, brand, name, quantity, unit)
VALUES ('{SEED_EAN}', 'TEST BRAND', 'Secer Bijeli', 1.0, 'kg')
    ON CONFLICT (ean) DO NOTHING;
INSERT INTO public.chain_products (chain_id, product_id, code, name, brand)
VALUES (
    (SELECT id FROM public.chains WHERE code = '{SEED_CHAIN}'),
    (SELECT id FROM public.products WHERE ean = '{SEED_EAN}'),
    '{SEED_CP_CODE}', 'Secer Bijeli 1 kg', 'TEST BRAND')
    ON CONFLICT (chain_id, code) DO NOTHING;
INSERT INTO public.stores (chain_id, code)
VALUES ((SELECT id FROM public.chains WHERE code = '{SEED_CHAIN}'), '{SEED_STORE}')
    ON CONFLICT (chain_id, code) DO NOTHING;
INSERT INTO public.prices (chain_product_id, store_id, price_date, regular_price, available)
VALUES (
    (SELECT id FROM public.chain_products WHERE code = '{SEED_CP_CODE}'),
    (SELECT id FROM public.stores WHERE code = '{SEED_STORE}'),
    '{SEED_PRICE_DATE}', 1.99, TRUE)
    ON CONFLICT (chain_product_id, store_id, price_date) DO NOTHING;
GRANT USAGE ON SCHEMA public TO {role};
GRANT SELECT ON ALL TABLES IN SCHEMA public TO {role};
"""
    _superuser_sql(sql, provision.database)


@pytest.fixture(scope="module")
def seeded_pg():
    """A fresh scratch DB with the real schema + the #822 seed row."""
    require_local_postgres()
    provision = provision_scratch(with_schema=True)
    try:
        _seed_822(provision)
        yield provision
    finally:
        deprovision(provision)


@contextmanager
def _search_client(
    provision,
    monkeypatch,
    *,
    fail_fuzzy=False,
    fail_lexical=False,
    other_error=None,
    raise_server_exceptions=True,
):
    """A TestClient on the real v2 router, pool on the scratch DB, with the
    search step wired to ``InjectTimeoutDB``. The rate limiter is widened so
    the handful of requests here never 429."""
    import service.routers.v2 as v2mod

    db = ReadOnlyDatabase(provision.dsn, min_size=1, max_size=1)
    wrapper = InjectTimeoutDB(
        db,
        fail_fuzzy=fail_fuzzy,
        fail_lexical=fail_lexical,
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
        yield client, wrapper.search_calls


# --------------------------------------------------------------------------
# 1. The core regression guard (falsifiable)
# --------------------------------------------------------------------------


def test_lexical_match_survives_without_trying_fuzzy(seeded_pg, monkeypatch):
    with _search_client(seeded_pg, monkeypatch, fail_fuzzy=True) as (client, calls):
        r = client.get("/v2/search/", params={"q": QUERY})
    assert r.status_code == 200, r.text
    assert calls == ["lexical"]
    body = r.json()
    assert "degraded" not in body
    assert "match" not in body
    assert body["products"][0]["ean"] == SEED_EAN


@pytest.mark.parametrize(
    ("query", "eans", "match"),
    [(QUERY, [SEED_EAN], "fuzzy"), (NO_MATCH_QUERY, [], None)],
)
def test_lexical_timeout_falls_back_to_fuzzy(
    seeded_pg, monkeypatch, query, eans, match
):
    with _search_client(seeded_pg, monkeypatch, fail_lexical=True) as (client, calls):
        r = client.get("/v2/search/", params={"q": query})
    assert r.status_code == 200, r.text
    assert calls == ["lexical", "fuzzy"]
    body = r.json()
    assert "degraded" not in body
    assert body.get("match") == match
    assert [product["ean"] for product in body["products"]] == eans


@pytest.mark.parametrize(
    ("query", "fail_lexical", "fuzzy", "expected_calls"),
    [
        (QUERY, True, True, ["lexical", "fuzzy"]),
        (NO_MATCH_QUERY, False, True, ["lexical", "fuzzy"]),
        (QUERY, True, False, ["lexical"]),
    ],
)
def test_search_timeout_returns_empty_degraded(
    seeded_pg, monkeypatch, query, fail_lexical, fuzzy, expected_calls
):
    with _search_client(
        seeded_pg, monkeypatch, fail_lexical=fail_lexical, fail_fuzzy=True
    ) as (client, calls):
        r = client.get("/v2/search/", params={"q": query, "fuzzy": fuzzy})
    assert r.status_code == 200, r.text
    assert calls == expected_calls
    body = r.json()
    assert body["degraded"] is True
    assert "match" not in body
    assert body["products"] == []


# --------------------------------------------------------------------------
# 2. Shape preservation + specificity (supporting guards)
# --------------------------------------------------------------------------


def test_genuine_db_error_still_raises_500(seeded_pg, monkeypatch):
    """Specificity guard: only ``QueryCanceledError`` (statement_timeout)
    degrades. A genuine DB error must still surface as a 5xx, not be swallowed
    into a degraded 200. (``PostgresError`` is the parent of
    ``QueryCanceledError``, so a bare one is NOT a cancellation.)"""
    err = PostgresError("simulated backend failure")
    with _search_client(
        seeded_pg, monkeypatch, other_error=err, raise_server_exceptions=False
    ) as (client, calls):
        r = client.get("/v2/search/", params={"q": QUERY})
    assert r.status_code == 500, (r.status_code, r.text)
    assert calls == ["lexical"]
