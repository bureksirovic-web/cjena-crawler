"""Threat-control tests for the public v2 API (plan-v2 §11, P14 sketch).

Assets: the cjena database (public prices only — no personal data), the
public API surface itself, ops credibility (badges must not lie).
Entry points: unauthenticated GET /v2/*, one basket list, one product list.
Abuse paths covered here:
  - enumeration / scraping      -> rate limit (429 + Retry-After), per-IP key
  - unbounded result sets       -> hard caps (limit le=..., 400 on ranges)
  - runaway/expensive queries   -> server-side statement_timeout (2 s) kills
  - SQL injection               -> $n parameterisation everywhere; probes
  - write via the read role     -> cjena_ro has no write grant AND the v2
    pool forces default_transaction_read_only=on
  - zip-bomb/oversized CSV      -> NOT an API surface (the crawler importer
    is ops-side, gated by the issue-#12 checks); noted in the report, tested
    in the ETL lane.
  - cache abuse                 -> v2 sends no user-specific content; CDN
    guidance lives in the deploy runbook (ops), out of API scope.

Run (from fork/):
    CJENA_REQUIRE_V2_DB=1 uv run --frozen pytest tests/test_threat_controls.py -v
"""

from __future__ import annotations

import asyncio

import asyncpg
import pytest

from service.ratelimit import SlidingWindowRateLimiter


# --------------------------------------------------------------------------
# Rate limiting (enumeration / scraping)
# --------------------------------------------------------------------------


def test_rate_limiter_unit():
    """Pure sliding-window semantics: allow up to N, then deny with retry."""
    lim = SlidingWindowRateLimiter(3, window_seconds=10.0)
    t0 = 1000.0
    assert all(lim.allow("ip", now=t0)[0] for _ in range(3))
    ok, retry = lim.allow("ip", now=t0 + 1)
    assert ok is False and 0 < retry <= 10
    # A different key is unaffected.
    assert lim.allow("other", now=t0 + 1)[0] is True
    # The window slides: after it passes, the key is allowed again.
    assert lim.allow("ip", now=t0 + 11)[0] is True


def test_rate_limit_returns_429_with_retry_after(client):
    import service.routers.v2 as v2mod

    original = v2mod._limiter
    v2mod._limiter = SlidingWindowRateLimiter(5, window_seconds=60.0)
    try:
        codes = [client.get("/v2/chains/").status_code for _ in range(9)]
        assert codes[:5] == [200] * 5
        assert all(c == 429 for c in codes[5:]), codes
        r = client.get("/v2/chains/")
        assert r.status_code == 429
        assert r.headers.get("Retry-After", "").isdigit()
        assert int(r.headers["Retry-After"]) >= 1
    finally:
        v2mod._limiter = original


# --------------------------------------------------------------------------
# Runaway queries: server-side statement_timeout on the v2 pool
# --------------------------------------------------------------------------


def test_statement_timeout_is_enforced_on_v2_pool(client):
    """A query heavier than the 2 s budget is cancelled, not run to death.

    Probes with a FRESH ReadOnlyDatabase built from the same patched
    settings: the app's pool lives on TestClient's own event loop and
    cannot be touched from this loop, but the class + settings are exactly
    what the app's pool is built from (service/routers/v2.py: v2db =
    settings.get_v2_db()).
    """
    from service.config import settings
    from service.db.ro import ReadOnlyDatabase

    async def probe():
        db = ReadOnlyDatabase(
            settings.v2_db_dsn,
            statement_timeout_ms=settings.v2_statement_timeout_ms,
        )
        await db.connect()
        try:
            mode = await db.fetchval("SHOW default_transaction_read_only")
            timeout = await db.fetchval("SHOW statement_timeout")
            try:
                await db.fetchval("SELECT count(*) FROM generate_series(1, 1000000000)")
                killed = None
            except Exception as exc:  # asyncpg.QueryCanceledError expected
                killed = exc
            return mode, timeout, killed
        finally:
            await db.close()

    mode, timeout, killed = asyncio.run(probe())
    assert mode == "on", "v2 pool must run read-only"
    assert timeout not in ("0", None), f"statement_timeout not set (got {timeout})"
    assert isinstance(killed, asyncpg.QueryCanceledError) or (
        killed is not None and "cancel" in str(killed).lower()
    ), f"expensive query was not cancelled: {killed!r}"


# --------------------------------------------------------------------------
# SQL injection: every user string is a bound parameter
# --------------------------------------------------------------------------


def test_sql_injection_probes(client, dbq):
    before = dbq("SELECT count(*) AS n FROM public.products")[0]["n"]
    probes = [
        "'; DROP TABLE products;--",
        "1 OR 1=1",
        "' UNION SELECT username, password FROM users--",
        "mlijeko' AND 1=1::text::int--",
    ]
    for q in probes:
        r = client.get("/v2/search/", params={"q": q, "limit": 5})
        assert r.status_code == 200, (q, r.status_code, r.text)
        assert "products" in r.json()
    # Sub-3-char probes (the LIKE wildcards "%" and "_"): the trigram floor
    # from #56 rejects them with 422 before any SQL runs — injection-safe by
    # construction. No trigram can be extracted from <3 chars, so the GIN
    # index would otherwise return 100% of the table (measured: a 1-char
    # substring query cost ~1.6 s vs ~15 ms at 3+ chars). Resolution handed
    # to this lane by fold-visibility; proposal notified to http-logging
    # (file owner) before editing.
    for q in ["%", "_"]:
        r = client.get("/v2/search/", params={"q": q, "limit": 5})
        assert r.status_code == 422, (q, r.status_code, r.text)
    after = dbq("SELECT count(*) AS n FROM public.products")[0]["n"]
    assert before == after, "products table changed during injection probes"

    # Injection in the basket EAN list is treated as an unknown EAN, not SQL.
    r = client.get(
        "/v2/basket/",
        params={"town": "zagreb", "eans": "'); DROP TABLE prices;--"},
    )
    assert r.status_code == 200
    assert r.json()["unknown_eans"]
    assert dbq("SELECT count(*) AS n FROM public.prices")[0]["n"] > 0


# --------------------------------------------------------------------------
# Issue #54: the public API refuses to run on the writer credential
# --------------------------------------------------------------------------


def test_v2_refuses_writer_and_empty_dsn():
    """V2_DB_DSN unset (or pointed at cjena_rw/postgres) must NOT fall back
    to DB_DSN — connect() fails loudly instead of serving the public API on
    the writer key."""
    from service.db.ro import ReadOnlyDatabase, assert_public_safe_dsn

    with pytest.raises(RuntimeError, match="V2_DB_DSN"):
        asyncio.run(ReadOnlyDatabase("").connect())
    with pytest.raises(RuntimeError, match="cjena_rw"):
        asyncio.run(
            ReadOnlyDatabase(
                "postgresql://cjena_rw:secret@127.0.0.1:5432/cjena"
            ).connect()
        )
    with pytest.raises(RuntimeError, match="postgres"):
        assert_public_safe_dsn("postgresql://postgres:postgres@127.0.0.1:5432/cjena")
    # A cjena_ro DSN passes the guard (no connection attempted here).
    assert_public_safe_dsn("postgresql://cjena_ro:x@127.0.0.1:5432/cjena")

    # config.py must not fall back to db_dsn either (the #54 root cause).
    import os
    from service.config import Settings

    saved = os.environ.pop("V2_DB_DSN", None)
    try:
        s = Settings()
        assert s.v2_db_dsn == "", (
            "Settings must not default V2_DB_DSN to the writer DB_DSN (issue #54)"
        )
    finally:
        if saved is not None:
            os.environ["V2_DB_DSN"] = saved


# --------------------------------------------------------------------------
# Unbounded result sets: hard caps at the boundary
# --------------------------------------------------------------------------


def test_list_endpoints_are_capped(client):
    assert (
        client.get("/v2/products/list/", params={"limit": 100_000}).status_code == 422
    )
    assert client.get("/v2/products/list/", params={"limit": 0}).status_code == 422
    assert (
        client.get("/v2/towns/", params={"q": "zagreb", "limit": 50}).status_code == 422
    )
    assert (
        client.get("/v2/towns/zagreb/stores/", params={"limit": 5_000}).status_code
        == 422
    )
    assert (
        client.get("/v2/search/", params={"q": "mlijeko", "limit": 1_001}).status_code
        == 422
    )


def test_history_range_is_capped(client, seeded_ean):
    r = client.get(
        "/v2/history/",
        params={"product": seeded_ean, "from": "2019-01-01", "to": "2026-12-06"},
    )
    assert r.status_code == 400
    assert "1095" in r.json()["detail"]


@pytest.fixture(scope="module")
def seeded_ean(dbq):
    row = dbq("SELECT ean FROM public.products ORDER BY id LIMIT 1")
    if not row:
        pytest.skip("no products in seed DB")
    return row[0]["ean"]


# --------------------------------------------------------------------------
# The read role cannot write — belt AND braces with the pool's read-only mode
# --------------------------------------------------------------------------


def test_cjena_ro_cannot_write(v2_dsn):
    async def probe():
        conn = await asyncpg.connect(v2_dsn)
        try:
            await conn.execute(
                "INSERT INTO public.chains (code) VALUES ('threat-probe')"
            )
            return None
        except Exception as exc:
            return exc
        finally:
            await conn.close()

    exc = asyncio.run(probe())
    # The contract is "the write FAILS" — never accept "no exception": a
    # silently-unenforced write would otherwise pass.
    assert exc is not None, "cjena_ro was able to write?! (no exception raised)"
    # Stale-assertion fix (issue #60 lane http-logging, agreed with the
    # ro-hardening lane): since #64 the role carries
    # default_transaction_read_only=on, so the GUC layer rejects the write
    # BEFORE the grants layer. Exactly two enforcement layers are accepted:
    #   - GUC:    ReadOnlySQLTransactionError ("read-only transaction")
    #   - grants: asyncpg.InsufficientPrivilegeError ("permission denied")
    # A third error class (e.g. an auth failure masquerading as a write
    # error) must still fail this test.
    assert isinstance(exc, asyncpg.InsufficientPrivilegeError) or (
        isinstance(exc, asyncpg.ReadOnlySQLTransactionError)
        and "read-only transaction" in str(exc)
    ), f"write failed at an unexpected layer: {exc!r}"
    assert "threat-probe" not in str(exc)


def test_v2_router_has_no_mutating_routes(client):
    # Issue #66 changed the invariant: POST /v2/users/ (registration) is a
    # sanctioned mutating /v2 route. Issue #89 added a second one:
    # POST /v2/basket/plan/ — pure computation over already-published prices
    # (no writes; bounded input; rate-limited; read-only SQL with a 2 s
    # statement_timeout; response carries public price data only).
    # Issue #278 added a third: POST /v2/basket/lines — generic-line basket
    # comparison, same threat class as #89 (pure computation over published
    # prices; read-only cjena_ro pool; bounded input <=50 lines / qty,amount
    # <=999 else 422; router-level rate limiting; public price data only).
    # Issue #602 added a fourth: POST /v2/basket-lines/ — THIN alias of
    # /v2/basket/lines (town as query parameter, body {lines}) for the
    # frontend's call shape; SAME handler, so the #278 threat class covers
    # it verbatim (no new logic, no new bounds).
    # Any new mutating route must be listed here deliberately — the
    # assertion fails closed on surprises.
    import service.main as main

    sanctioned_post = {
        "/v2/users/",
        "/v2/basket/plan/",
        "/v2/basket/lines",
        "/v2/basket-lines/",
    }
    for route in main.app.routes:
        path = getattr(route, "path", "")
        if path.startswith("/v2"):
            methods = getattr(route, "methods", set()) or set()
            assert methods <= {"GET", "HEAD", "OPTIONS", "POST"}, (path, methods)
            if "POST" in methods:
                assert path in sanctioned_post, (path, methods)
