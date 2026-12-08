"""Regression tests for multi-word queries that used to exceed the statement timeout (#619)."""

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
    assert seen[0].get("set_config") == (
        ("pg_trgm.strict_word_similarity_threshold", "0.45"),
    ), seen[0]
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
