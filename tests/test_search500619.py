"""Regression tests for cjena-hr#619 (S2 bug).

Symptom
-------
``GET /v2/search/?town=virovitica&q=pasta%20za%20zube`` returned HTTP 500
("Internal Server Error", text/plain) on the live deployment, so the client
page fell back to "Veza s API-jem cijena nije dostupna." even though the
catalog plainly contains dental paste.

Root cause
----------
The v2 search runs every fuzzy query through a pg_trgm ``%`` operator whose
similarity threshold is the pool-wide ``pg_trgm.similarity_threshold``.
Since issues #166/#167 the router RAISES that threshold transaction-locally
to 0.3 for queries of <=5 base characters, because at the historic 0.15
default a short query shares trigrams with most of the 977K-row table and
the candidate-set explosion is cancelled by the 2 s ``statement_timeout``.

A MULTI-WORD query ("pasta za zube") hits the same explosion: several common
words together match a huge candidate set at 0.15 (measured on the live DB:
296,194 index rows, a 2.44 s heap scan), so the query is cancelled at 2.0 s
and surfaces as HTTP 500. The short-query rule only looked at length, so a
12-character multi-word query fell through to 0.15.

Fix
---
``_fuzzy_set_config`` now raises the threshold to 0.3 for multi-word queries
too (same override the short queries have used since #166/#167). Single long
words keep the 0.15 pool default, so the typo tolerance that
tests/test_v2_public.py::test_search_typo_tolerance_and_chain_filter relies
on is unchanged. Raising to 0.3 keeps the SAME top-ranked results for the
issue repro (verified identical top-24 on the live DB).

These tests pin the policy deterministically (no DB required) and add
integration + live-DB timing proofs that skip when their DB is unavailable.
"""

from __future__ import annotations

import asyncio
import os
import time

import pytest

# The issue repro plus sibling multi-word queries that exhibit the same
# candidate-set explosion at the 0.15 pool default (all measured > 2 s on the
# live 977K-row DB before the fix; see evidence/search500-619/).
MULTIWORD_QUERIES = [
    "pasta za zube",
    "ulje za suhu kosu",
    "sapun za ruke",
    "bicikl za djecu",
    "bezna kava",
]

# Single-word queries that MUST keep running at the 0.15 pool default so the
# typo tolerance guarantee (tests/test_v2_public.py) is untouched.
SINGLE_WORD_LONG = ["mljeko", "mlijeko", "abcdef"]


# --------------------------------------------------------------------------
# 1. Unit: the threshold-selection rule (no DB) — the core regression guard
# --------------------------------------------------------------------------


def test_multiword_queries_take_the_threshold_override():
    """Core regression guard (no DB): every multi-word query is raised to
    0.3. If the multi-word branch of ``_fuzzy_set_config`` is removed, the
    issue query 'pasta za zube' would run at 0.15 and time out (500) again.
    """
    from service.routers.v2 import (
        _SHORT_QUERY_FUZZY_THRESHOLD,
        _fuzzy_set_config,
    )

    expected = (("pg_trgm.similarity_threshold", _SHORT_QUERY_FUZZY_THRESHOLD),)
    for q in MULTIWORD_QUERIES:
        assert _fuzzy_set_config(q) == expected, q
    # The exact issue repro string, spelled out.
    assert _fuzzy_set_config("pasta za zube") == expected


def test_single_long_word_keeps_pool_default():
    """The typo guarantee for long SINGLE-word queries is unchanged: no
    override, so they still run at the 0.15 pool default. This mirrors
    tests/test_search_trgm.py::test_fuzzy_threshold_rule_boundaries and
    guards against over-broadly raising the threshold (which would narrow
    typo tolerance for long words).
    """
    from service.routers.v2 import _fuzzy_set_config

    for q in SINGLE_WORD_LONG:
        assert _fuzzy_set_config(q) == (), q


def test_short_and_multiword_boundaries():
    """Boundary cases around the two rules:
    - <=5 base chars -> override (short-query rule, #166/#167);
    - a single 6-char word -> no override (pool default);
    - any multi-word query -> override regardless of total length (#619).
    """
    from service.routers.v2 import (
        _SHORT_QUERY_FUZZY_THRESHOLD,
        _fuzzy_set_config,
    )

    expected = (("pg_trgm.similarity_threshold", _SHORT_QUERY_FUZZY_THRESHOLD),)
    # short single word -> override
    assert _fuzzy_set_config("abcde") == expected
    # 6-char single word -> no override
    assert _fuzzy_set_config("abcdef") == ()
    # multi-word, short total length but >1 token -> override
    assert _fuzzy_set_config("za zube") == expected
    # runs of whitespace still count as separate tokens
    assert _fuzzy_set_config("pasta   za    zube") == expected


def test_nfd_multiword_query_takes_the_override():
    """Encoding-independence for the multi-word rule: a diacritic query sent
    NFD-composed still classifies as multi-word (whitespace tokens are
    unaffected by combining marks), so it takes the 0.3 override just like
    its NFC form.
    """
    import unicodedata

    from service.routers.v2 import (
        _SHORT_QUERY_FUZZY_THRESHOLD,
        _fuzzy_set_config,
    )

    expected = (("pg_trgm.similarity_threshold", _SHORT_QUERY_FUZZY_THRESHOLD),)
    nfc = unicodedata.normalize("NFC", "šuma za pse")
    nfd = unicodedata.normalize("NFD", "šuma za pse")
    assert _fuzzy_set_config(nfc) == expected
    assert _fuzzy_set_config(nfd) == expected


# --------------------------------------------------------------------------
# 2. Wiring: the override actually reaches the DB call (no DB)
# --------------------------------------------------------------------------


def test_search_passes_override_for_multiword_fuzzy(monkeypatch):
    """Wiring guard (no DB): ``_search_matched_product_ids`` must hand the
    threshold override to the DB for a multi-word FUZZY query, and must NOT
    for ``fuzzy=False`` (the LIKE-only path does not use the trigram
    threshold, and the kwarg must stay absent so duck-typed fake DBs without
    the parameter keep working — tests/test_v2_akcija_wiring.py::FakeDB).
    """
    import service.routers.v2 as v2mod

    seen: list[dict] = []

    class RecordingDB:
        async def fetch(self, sql, *args, **kwargs):
            seen.append(kwargs)
            return []

    monkeypatch.setattr(v2mod, "_v2db", lambda: RecordingDB())

    async def run():
        # Multi-word + fuzzy=true: override present.
        await v2mod._search_matched_product_ids("pasta za zube", 20, None, True)
        # Multi-word + fuzzy=false: no override (LIKE path).
        await v2mod._search_matched_product_ids("pasta za zube", 20, None, False)

    asyncio.run(run())
    assert len(seen) == 2
    assert seen[0].get("set_config") == (("pg_trgm.similarity_threshold", "0.3"),), (
        f"multi-word fuzzy query must carry the 0.3 override, got {seen[0]}"
    )
    assert seen[1] == {}, f"fuzzy=false must pass no kwargs, got {seen[1]}"


# --------------------------------------------------------------------------
# 3. Integration against the seeded test DB (skipped without a DSN)
# --------------------------------------------------------------------------


def test_multiword_queries_answer_200_on_test_db(client):
    """Every multi-word query answers 200 (no 500) through the real HTTP
    endpoint on the test DB. The test DB is smaller than live, so this is a
    wiring smoke test rather than the timing proof (which is section 4)."""
    for q in MULTIWORD_QUERIES:
        r = client.get("/v2/search/", params={"q": q})
        assert r.status_code == 200, (q, r.status_code, r.text)


def test_issue_repro_with_town_answers_200(client):
    """The exact issue repro — q='pasta za zube' with town=virovitica —
    answers 200 through the endpoint (town tiering included)."""
    r = client.get("/v2/search/", params={"q": "pasta za zube", "town": "virovitica"})
    assert r.status_code == 200, (r.status_code, r.text)


# --------------------------------------------------------------------------
# 4. Live-DB timing proof (skipped when the live DB is down)
# --------------------------------------------------------------------------


@pytest.fixture(scope="session")
def live_dsn(v2_dsn):
    """DSN for the LIVE cjena DB (977K rows), same cjena_ro credential.

    Override with CJENA_V2_LIVE_DSN. Skipped (not failed) when unreachable:
    CI has no live DB. The live DB is read-only for these tests (cjena_ro,
    SELECT-only). Mirrors tests/test_search_trgm.py::live_dsn.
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


def test_live_multiword_queries_within_statement_timeout(live_dsn, monkeypatch):
    """The timing proof for #619: every multi-word query, through the REAL
    router code path (``_search_matched_product_ids`` incl. the threshold
    policy), completes against the live read-only DB inside the production
    2000 ms ``statement_timeout``. At the old pool-wide 0.15 these were
    cancelled at ~2.0-2.4 s (measured, evidence/search500-619/)."""
    import service.routers.v2 as v2mod
    from service.db.ro import ReadOnlyDatabase

    async def run():
        db = ReadOnlyDatabase(live_dsn, statement_timeout_ms=2000)
        await db.connect()
        try:
            # monkeypatch.setattr keeps ty happy: direct module-attribute
            # assignment of a lambda fails the callable-type check.
            monkeypatch.setattr(v2mod, "_v2db", lambda: db)
            results = {}
            for q in MULTIWORD_QUERIES:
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
            f"(cjena-hr#619 must stay inside it)"
        )
