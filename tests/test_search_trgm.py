"""Fuzzy-search threshold policy (cjena-hr #166/#167).

Root cause: the v2 pool ran EVERY query at pg_trgm.similarity_threshold=0.15
(service/db/ro.py server_settings). Short queries (<=5 chars) share trigrams
with most of the live 977K-row chain_products table, so the candidate set
exploded and every issue query (secer, sir, sabun, sok, sace, sce, scec,
pastu) was cancelled by the 2000 ms statement_timeout — GET /v2/search/
returned 500.

Fix: the pool keeps the historic 0.15 default (long queries — and the typo
tolerance tests that depend on them — are untouched), and the router raises
the threshold transaction-locally to 0.3 (the pg_trgm default) for queries
<=5 chars, where 0.15 was measured to blow the timeout (worst case at 0.3:
0.8 s vs the 2.0 s budget). Tradeoff: a typo inside a <=5-char query may
miss (documented in search-fuzzy-166-report.md).

Test layers:
1. Unit: the threshold-selection rule is a pure function — no DB needed.
2. Integration (test DB cjena_api_test, skipped without a DSN): endpoint
   regressions, typo tolerance, and the set_config plumbing (override
   applies, never leaks to the next query on the same pooled connection).
3. Live-DB timing proof (skipped when the live cjena DB is unreachable):
   the REAL router code path runs every issue query against the live
   read-only DB with the production statement_timeout of 2000 ms. The
   test DB (155K rows) answers everything in <0.6 s, so it cannot
   reproduce the timeout — only the live DB can prove criterion 1.
"""

from __future__ import annotations

import asyncio
import os
import time

import pytest

# The queries from issues #166/#167: all <=5 chars, all cancelled at 2.0 s
# at the old pool-wide 0.15 threshold on the live DB.
ISSUE_QUERIES = [
    "secer",
    "sir",
    "sabun",
    "sok",
    "sace",
    "šećer",
    "sce",
    "scec",
    "pastu",
]

# Criterion 2: common queries that must keep returning results.
REGRESSION_QUERIES = ["mlijeko", "kruh", "jaja", "ulje", "sol"]

# Measured on the seeded test DB at threshold 0.3: these issue queries still
# match products (sce/scec/sace/pastu match nothing there at 0.3 — they are
# timing-only criteria). On the live DB all nine complete well within the
# timeout (test_live_issue_queries below).
TEST_DB_NONEMPTY_ISSUE_QUERIES = ["secer", "sir", "sabun", "sok", "šećer"]


# --------------------------------------------------------------------------
# 1. Unit: the threshold-selection rule (no DB)
# --------------------------------------------------------------------------


def test_fuzzy_threshold_rule_boundaries():
    from service.routers.v2 import (
        _SHORT_QUERY_FUZZY_THRESHOLD,
        _SHORT_QUERY_MAX_LEN,
        _fuzzy_set_config,
    )

    assert _SHORT_QUERY_MAX_LEN == 5
    assert _SHORT_QUERY_FUZZY_THRESHOLD == "0.3"

    # Every issue query is short: raised to 0.3 via transaction-local
    # override (at 0.15 they were all cancelled at 2.0 s on the live DB).
    for q in ISSUE_QUERIES:
        assert len(q.strip()) <= 5, q
        assert _fuzzy_set_config(q) == (("pg_trgm.similarity_threshold", "0.3"),), q
    # Long queries keep the historic pool default 0.15 (typo tolerance).
    assert _fuzzy_set_config("mljeko") == ()
    assert _fuzzy_set_config("mlijeko") == ()
    # The boundary itself: 5 chars -> override, 6 chars -> none.
    assert _fuzzy_set_config("abcde") == (("pg_trgm.similarity_threshold", "0.3"),)
    assert _fuzzy_set_config("abcdef") == ()


def test_pool_default_threshold_is_historic_value():
    from service.db.ro import DEFAULT_TRGM_SIMILARITY_THRESHOLD

    # The pool default stays at the historic 0.15: long-query behaviour
    # (and the typo test in tests/test_v2_public.py) is unchanged.
    assert DEFAULT_TRGM_SIMILARITY_THRESHOLD == "0.15"


def test_nfd_composed_short_query_takes_the_override():
    """S2 fix (review of PR #16): 'šećer' sent NFD-composed is 7 code
    points (s + U+030C + e + c + U+0301 + e + r). Raw len(q) would classify
    it as long and run it at 0.15, which timed out at 2.001 s on the live
    DB. The rule measures the unaccented base length, so NFD and NFC forms
    both take the 0.3 override."""
    import unicodedata

    from service.routers.v2 import _fuzzy_set_config

    nfc = unicodedata.normalize("NFC", "šećer")
    nfd = unicodedata.normalize("NFD", "šećer")
    assert len(nfc) == 5
    assert len(nfd) == 7  # the trap: raw code-point count says "long"
    expected = (("pg_trgm.similarity_threshold", "0.3"),)
    assert _fuzzy_set_config(nfc) == expected
    assert _fuzzy_set_config(nfd) == expected


def test_short_non_fuzzy_query_skips_the_override(monkeypatch):
    """Pin: the substring (fuzzy=false) path NEVER receives a set_config
    override — the trigram threshold is irrelevant for LIKE queries, and
    the kwarg must stay absent so duck-typed fake DBs without the
    parameter keep working (tests/test_v2_akcija_wiring.py::FakeDB)."""
    import service.routers.v2 as v2mod

    seen: list[dict] = []

    class RecordingDB:
        async def fetch(self, sql, *args, **kwargs):
            seen.append(kwargs)
            return []

    monkeypatch.setattr(v2mod, "_v2db", lambda: RecordingDB())

    async def run():
        # Short query + fuzzy=false: no override (v2.py `if fuzzy else ()`).
        await v2mod._search_matched_product_ids("sir", 20, None, False)
        # Short query + fuzzy=true: override present.
        await v2mod._search_matched_product_ids("sir", 20, None, True)

    asyncio.run(run())
    assert len(seen) == 2
    assert seen[0] == {}, f"fuzzy=false must pass no kwargs, got {seen[0]}"
    assert seen[1].get("set_config") == (("pg_trgm.similarity_threshold", "0.3"),), (
        seen[1]
    )


# --------------------------------------------------------------------------
# 2. Integration against the seeded test DB (skipped without a DSN)
# --------------------------------------------------------------------------


def test_issue_queries_complete_on_test_db(client):
    """Every issue query answers 200 (no 500) on the test DB."""
    for q in ISSUE_QUERIES:
        r = client.get("/v2/search/", params={"q": q})
        assert r.status_code == 200, (q, r.status_code, r.text)


def test_issue_queries_still_match_on_test_db(client):
    """The issue queries that have real matches there still return them."""
    for q in TEST_DB_NONEMPTY_ISSUE_QUERIES:
        r = client.get("/v2/search/", params={"q": q})
        assert r.status_code == 200, (q, r.status_code, r.text)
        assert r.json()["products"], f"{q!r} returned no products"


def test_regression_common_queries_still_return_results(client):
    """Criterion 2: mlijeko, kruh, jaja, ulje, sol keep returning results."""
    for q in REGRESSION_QUERIES:
        r = client.get("/v2/search/", params={"q": q})
        assert r.status_code == 200, (q, r.status_code, r.text)
        assert r.json()["products"], f"{q!r} returned no products"


def test_typo_tolerance_unchanged_for_long_queries(client):
    """Criterion 3: 'mljeko' (6 chars) still runs at 0.15 and still matches
    the products 'mlijeko' finds — the same guarantee the pre-fix pool gave
    (tests/test_v2_public.py::test_search_typo_tolerance_and_chain_filter
    asserts the same overlap; this test pins the threshold policy behind
    it)."""
    typo = client.get("/v2/search/", params={"q": "mljeko", "limit": 5})
    exact = client.get("/v2/search/", params={"q": "mlijeko", "limit": 5})
    assert typo.status_code == 200 and exact.status_code == 200
    assert typo.json()["products"], "'mljeko' returned no products"
    assert {p["ean"] for p in typo.json()["products"]} & {
        p["ean"] for p in exact.json()["products"]
    }, "typo query no longer overlaps the exact query's results"


def test_set_config_override_applies_and_never_leaks(v2_dsn):
    """The ro.py plumbing: a transaction-local pg_trgm threshold override
    changes the current query and is rolled back, so the NEXT query on the
    same pooled connection runs at the pool default again.

    On the seeded test DB the best similarity for 'mljeko' is 0.25, so at
    the pool default 0.15 it matches plenty and at 0.3 it matches nothing —
    a sharp instrument for proving both the override and the rollback."""
    from service.db.ro import ReadOnlyDatabase

    async def run():
        db = ReadOnlyDatabase(v2_dsn, statement_timeout_ms=2000)
        await db.connect()
        try:
            query = """
                SELECT cp.product_id
                FROM public.chain_products cp
                WHERE cp.product_id IS NOT NULL
                  AND lower(immutable_unaccent(cp.name || ' ' || COALESCE(cp.brand, '')))
                      % immutable_unaccent($1)
                LIMIT 50
            """
            default_rows = await db.fetch(query, "mljeko")
            override_rows = await db.fetch(
                query,
                "mljeko",
                set_config=(("pg_trgm.similarity_threshold", "0.3"),),
            )
            # Leak check: with no override the query uses the pool default
            # again — a leaked GUC would make the counts differ.
            after_rows = await db.fetch(query, "mljeko")
            return len(default_rows), len(override_rows), len(after_rows)
        finally:
            await db.close()

    n_default, n_override, n_after = asyncio.run(run())
    assert n_default > 0, (
        f"pool default 0.15 should match 'mljeko' products (got {n_default})"
    )
    assert n_override == 0, (
        f"0.3 override should match nothing for 'mljeko' (got {n_override})"
    )
    assert n_after == n_default, f"override leaked to the next query ({n_after})"


# --------------------------------------------------------------------------
# 3. Live-DB timing proof (criterion 1; skipped when the live DB is down)
# --------------------------------------------------------------------------


@pytest.fixture(scope="session")
def live_dsn(v2_dsn):
    """DSN for the LIVE cjena DB (977K rows), same cjena_ro credential.

    Override with CJENA_V2_LIVE_DSN. Skipped (not failed) when unreachable:
    CI has no live DB, and the acceptance criteria allow synthetic proofs
    there. The live DB is read-only for these tests (cjena_ro, SELECT-only).
    """
    dsn = os.environ.get("CJENA_V2_LIVE_DSN")
    if not dsn:
        base, sep, db = v2_dsn.rpartition("/")
        if not sep or db != os.environ.get("TEST_DB", "cjena_api_test"):
            pytest.skip("cannot derive a live-DB DSN from the test DSN")
        dsn = f"{base}/cjena"

    import asyncpg

    async def probe():
        conn = await asyncio.wait_for(asyncpg.connect(dsn), timeout=5)
        await conn.close()

    try:
        asyncio.run(probe())
    except Exception as exc:  # noqa: BLE001 - any connect failure => skip
        pytest.skip(f"live cjena DB unreachable: {exc}")
    return dsn


def test_live_issue_queries_within_statement_timeout(live_dsn, monkeypatch):
    """Criterion 1: every issue query, through the REAL router code path
    (_search_matched_product_ids incl. the threshold policy), completes
    against the live read-only DB inside the production 2000 ms
    statement_timeout. At the old pool-wide 0.15 all of these were
    cancelled at 2.0 s (measured, evidence/search-fuzzy-166/). The NFD
    composition of 'šećer' is included: raw len() would have classified
    it as long (7 code points) and it timed out at 2.001 s (review S2)."""
    import unicodedata

    import service.routers.v2 as v2mod
    from service.db.ro import ReadOnlyDatabase

    queries = [*ISSUE_QUERIES, unicodedata.normalize("NFD", "šećer")]

    async def run():
        db = ReadOnlyDatabase(live_dsn, statement_timeout_ms=2000)
        await db.connect()
        try:
            # monkeypatch.setattr keeps ty happy: direct module-attribute
            # assignment of a lambda fails the callable-type check.
            monkeypatch.setattr(v2mod, "_v2db", lambda: db)
            results = {}
            for q in queries:
                t0 = time.perf_counter()
                rows = await v2mod._search_matched_product_ids(q, 20, None, True)
                results[q] = (time.perf_counter() - t0, len(rows))
            return results
        finally:
            await db.close()

    results = asyncio.run(run())
    report = "\n".join(
        f"  {q!r}: {elapsed:.3f} s, {n} matched products"
        for q, (elapsed, n) in results.items()
    )
    print(f"live-DB timings (statement_timeout=2000ms):\n{report}")
    for q, (elapsed, _n) in results.items():
        assert elapsed < 2.0, (
            f"{q!r} took {elapsed:.2f} s — over the 2 s statement_timeout "
            f"(issues #166/#167 must stay inside it)"
        )
