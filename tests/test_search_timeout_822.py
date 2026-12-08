"""Regression tests for cjena-hr#822 (S2): GET /v2/search/ statement_timeout 500.

Symptom
-------
``GET /v2/search/?q=secer+bijeli`` (and similar two-word queries) returned
HTTP 500 on the live deployment: the fuzzy trigram predicate over the
~977K-row ``chain_products`` table was cancelled by the pool's 2 s
``statement_timeout``, and the unhandled ``asyncpg.QueryCanceledError``
surfaced as a generic outage banner.

Why #619 was not enough
-----------------------
#619 raised ``pg_trgm.similarity_threshold`` to 0.3 for short and multi-word
queries. That only SHRINKS the candidate set, it does not CAP it: a
high-frequency word pair, catalog growth, or load can still push a fuzzy
query past the 2 s budget, and before #822 any such query hard-500ed.

Fix (this lane)
---------------
``search_products`` now catches ``QueryCanceledError`` (SQLSTATE 57014) around
the match step and degrades gracefully: it retries with the bounded
substring-only branch (the LIKE predicate alone, no ``%`` operator) and flags
the envelope ``degraded: true``. If the fallback ALSO times out, it returns an
empty list with the flag rather than a 500. Only ``QueryCanceledError`` is
caught — a genuine DB error still surfaces as a 5xx.

How these tests stay non-vacuous and non-flaky
----------------------------------------------
The timeout is FORCED deterministically: a wrapper DB raises
``QueryCanceledError`` on the fuzzy search call, so the guard does not depend
on data volume or wall-clock timing. The bounded fallback then runs against a
REAL scratch database (provisioned by ``tests/_db_provision.py``), so the
"capped result" is genuine, not canned.

Falsification
-------------
Revert the ``try/except QueryCanceledError`` in
``service/routers/v2.py::search_products`` and
``test_fuzzy_timeout_degrades_with_capped_result`` plus
``test_both_timeouts_return_empty_degraded`` FAIL: the ``QueryCanceledError``
propagates and the endpoint answers HTTP 500 instead of 200 + ``degraded``.
"""

from __future__ import annotations

import os
import subprocess
from contextlib import asynccontextmanager, contextmanager
from urllib.parse import urlsplit, urlunsplit

import pytest
from asyncpg import PostgresError, QueryCanceledError
from fastapi import FastAPI
from fastapi.testclient import TestClient

from service.db.ro import ReadOnlyDatabase
from service.ratelimit import SlidingWindowRateLimiter
from tests._db_provision import deprovision, provision_scratch, require_local_postgres

# The issue query (ASCII form of "šećer bijeli") and a seed product whose name
# contains it as a substring, so the bounded LIKE-only fallback matches it.
QUERY = "secer bijeli"
SEED_EAN = "8220000000001"
SEED_CHAIN = "s822"
SEED_STORE = "ST-822"
SEED_CP_CODE = "CP-822"
SEED_PRICE_DATE = "2026-01-01"  # strictly in the past => always <= any run date


# --------------------------------------------------------------------------
# SQL-shape predicates: which search call is which branch
# --------------------------------------------------------------------------


def _is_search_sql(sql: str) -> bool:
    """True for either search SQL shape (both GROUP BY cp.product_id)."""
    return "GROUP BY cp.product_id" in sql


def _is_fuzzy_search_sql(sql: str) -> bool:
    """True when the search SQL uses the pg_trgm ``%`` operator (fuzzy branch).

    The LIKE-only branch has no ``%`` operator; the fuzzy branch ORs it next to
    the substring match. ``immutable_unaccent($1)`` appears in both (ORDER BY
    score), so the ``%`` operator is the discriminator.
    """
    return "% immutable_unaccent($1)" in sql


class InjectTimeoutDB:
    """Wraps a real read-only DB and injects failures into the search step.

    ``fail_fuzzy`` makes the FUZZY search call raise ``QueryCanceledError``
    (the statement_timeout the issue reports). ``fail_substring`` makes the
    LIKE-only fallback raise it too. ``other_error`` injects a non-cancellation
    DB error to prove the router does not swallow genuine failures. Every
    non-search query passes through to the wrapped DB unchanged, so the rest of
    the response assembly is real.
    """

    def __init__(
        self, real, *, fail_fuzzy=False, fail_substring=False, other_error=None
    ):
        self._real = real
        self.fail_fuzzy = fail_fuzzy
        self.fail_substring = fail_substring
        self.other_error = other_error
        self.search_calls: list[str] = []

    async def fetch(self, sql, *args, set_config=()):
        if _is_search_sql(sql):
            # The fuzzy branch carries the pg_trgm threshold override via
            # set_config for short/multi-word queries; the SQL also carries the
            # `%` operator. Either marker identifies the fuzzy call.
            fuzzy = _is_fuzzy_search_sql(sql) or bool(set_config)
            self.search_calls.append("fuzzy" if fuzzy else "substring")
            if fuzzy and self.fail_fuzzy:
                raise QueryCanceledError("canceling statement due to statement timeout")
            if (not fuzzy) and self.fail_substring:
                raise QueryCanceledError("canceling statement due to statement timeout")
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
    """Seed one chain/store/product/chain_product/price so the bounded LIKE
    fallback has a genuine row to return. Read-only role needs SELECT only."""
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
    fail_substring=False,
    other_error=None,
    raise_server_exceptions=True,
):
    """A TestClient on the real v2 router, pool on the scratch DB, with the
    search step wired to ``InjectTimeoutDB``. The rate limiter is widened so
    the handful of requests here never 429."""
    import service.routers.v2 as v2mod

    db = ReadOnlyDatabase(provision.dsn, min_size=1, max_size=2)
    wrapper = InjectTimeoutDB(
        db,
        fail_fuzzy=fail_fuzzy,
        fail_substring=fail_substring,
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
        yield client


# --------------------------------------------------------------------------
# 1. The core regression guard (falsifiable)
# --------------------------------------------------------------------------


def test_fuzzy_timeout_degrades_with_capped_result(seeded_pg, monkeypatch):
    """#822 core: a statement_timeout on the FUZZY branch must degrade to the
    bounded substring-only branch and answer 200 with ``degraded: true`` and a
    non-empty (capped) result — not a 500. Reverting the try/except makes the
    QueryCanceledError propagate and this test FAIL (500)."""
    with _search_client(seeded_pg, monkeypatch, fail_fuzzy=True) as client:
        r = client.get("/v2/search/", params={"q": QUERY})
    assert r.status_code == 200, (r.status_code, r.text)
    body = r.json()
    assert body.get("degraded") is True, body
    # The bounded LIKE-only fallback matched the seeded row => a real, capped
    # result (not an empty list, not a 500).
    assert len(body["products"]) >= 1, body
    assert body["products"][0]["ean"] == SEED_EAN, body


def test_both_timeouts_return_empty_degraded(seeded_pg, monkeypatch):
    """If the bounded fallback ALSO times out, the endpoint must still answer
    200 with ``degraded: true`` and an EMPTY product list — never a 500."""
    with _search_client(
        seeded_pg, monkeypatch, fail_fuzzy=True, fail_substring=True
    ) as client:
        r = client.get("/v2/search/", params={"q": QUERY})
    assert r.status_code == 200, (r.status_code, r.text)
    body = r.json()
    assert body.get("degraded") is True, body
    assert body["products"] == [], body


# --------------------------------------------------------------------------
# 2. Shape preservation + specificity (supporting guards)
# --------------------------------------------------------------------------


def test_normal_search_has_no_degraded_key(seeded_pg, monkeypatch):
    """Shape preservation: a search that does NOT time out must not carry the
    additive ``degraded`` key — normal responses stay byte-identical to the
    pre-#822 shape."""
    with _search_client(seeded_pg, monkeypatch) as client:
        r = client.get("/v2/search/", params={"q": QUERY})
    assert r.status_code == 200, (r.status_code, r.text)
    body = r.json()
    assert "degraded" not in body, body


def test_genuine_db_error_still_raises_500(seeded_pg, monkeypatch):
    """Specificity guard: only ``QueryCanceledError`` (statement_timeout)
    degrades. A genuine DB error must still surface as a 5xx, not be swallowed
    into a degraded 200. (``PostgresError`` is the parent of
    ``QueryCanceledError``, so a bare one is NOT a cancellation.)"""
    err = PostgresError("simulated backend failure")
    with _search_client(
        seeded_pg, monkeypatch, other_error=err, raise_server_exceptions=False
    ) as client:
        r = client.get("/v2/search/", params={"q": QUERY})
    assert r.status_code == 500, (r.status_code, r.text)
