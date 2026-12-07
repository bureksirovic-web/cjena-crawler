"""Search-recall acceptance tests for cjena-hr #226 (v1 search path).

Issue: searching "tost" did not return the demo-cart item TOST 500 g ZP
KLARA (EAN 3858881320017). Measured on the live cjena DB (977K rows)
2026-12-07: search_products("tost", limit=20) returned 20 rows without
the EAN (it sat at rank 30 once the limit was lifted to 100). Root
cause: the ranking ordered only by substring match_count with NO
tiebreaker, so noisy substring matches ("TOSTER"/"TOSTIĆ" toasters)
outranked the genuine whole-word matches and equal match_counts resolved
non-deterministically.

Fix (service/db/psql.py::search_products): rank by (1) the number of
rows where every query word appears as a WHOLE word (word-boundary
regex over the same lower+unaccented expression), then (2) match_count,
then (3) product_id so ties are deterministic. The WHERE clause is
unchanged, so the GIN trigram index still drives the scan (#56/#128
perf constraints: measured ~11 ms on the live DB, budget 2000 ms).

Test layers:
1. Unit (no DB): the generated SQL ranks word_count first, keeps the
   LIKE predicate (index compatibility), escapes regex metacharacters,
   strips LIKE wildcards, contains no product-specific literals
   (generality), and empty queries short-circuit without a DB call.
2. Test-DB acceptance (cjena_api_test, skipped without a DSN): "tost"
   returns the EAN at the DEFAULT limit 20; regressions kruh/klara/
   toast/secer/mlijeko still return results; klara/toast still include
   the EAN; response shape and limit semantics unchanged; ordering is
   deterministic across repeated calls.
3. Live-DB acceptance (skipped when the live cjena DB is unreachable):
   the issue's actual failing case — "tost" at the default limit —
   returns the EAN within the 2000 ms production budget, and the
   regression queries still return results.

Falsification notes: dropping the word_count term from ORDER BY fails
test_ranking_puts_whole_word_matches_first; dropping product_id ASC
fails test_ordering_is_deterministic on tied match_counts; not escaping
regex metacharacters fails test_metacharacters_are_escaped; hardcoding
the EAN into the SQL fails test_sql_contains_no_product_specific_
literals; reverting to match_count-only ordering fails the live "tost"
acceptance test.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import os
import time

import pytest

EAN = "3858881320017"  # TOST 500 g ZP KLARA — the demo item from #226
REGRESSION_QUERIES = ("kruh", "klara", "toast", "secer", "mlijeko")


# --------------------------------------------------------------------------
# 1. Unit: the generated SQL (no DB)
# --------------------------------------------------------------------------


class _RecordingConn:
    """Fake asyncpg connection that records the SQL it is asked to run."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple]] = []

    async def fetch(self, sql, *params):
        self.calls.append((sql, params))
        return []


def _fake_db(monkeypatch):
    from service.db.psql import PostgresDatabase

    conn = _RecordingConn()

    @contextlib.asynccontextmanager
    async def _fake_conn():
        yield conn

    db = PostgresDatabase("postgresql://unused.invalid/x")
    monkeypatch.setattr(db, "_get_conn", _fake_conn)
    return db, conn


def test_ranking_puts_whole_word_matches_first(monkeypatch):
    db, conn = _fake_db(monkeypatch)
    assert asyncio.run(db.search_products("tost")) == []
    sql, _params = conn.calls[0]
    assert "FILTER" in sql
    assert "word_count" in sql
    assert "ORDER BY word_count DESC, match_count DESC" in sql


def test_ordering_is_deterministic_with_tiebreak(monkeypatch):
    db, conn = _fake_db(monkeypatch)
    asyncio.run(db.search_products("tost"))
    sql, _params = conn.calls[0]
    # Equal match_counts must not resolve non-deterministically.
    assert "product_id ASC" in sql


def test_like_predicate_preserved_for_gin_index(monkeypatch):
    db, conn = _fake_db(monkeypatch)
    asyncio.run(db.search_products("tost"))
    sql, _params = conn.calls[0]
    # The WHERE clause must keep the LIKE form over the same
    # lower+unaccent expression so idx_chain_products_name_trgm (GIN
    # trigram) still applies (#56/#128 perf constraints).
    assert "LIKE '%' || immutable_unaccent(" in sql


def test_metacharacters_are_escaped(monkeypatch):
    db, conn = _fake_db(monkeypatch)
    asyncio.run(db.search_products("tost("))
    _sql, params = conn.calls[0]
    # Raw "tost(" in the regex would be an unbalanced group and blow up
    # at query time; the word-boundary param must arrive escaped.
    assert "tost\\(" in params


def test_wildcards_stripped_before_ranking(monkeypatch):
    db, conn = _fake_db(monkeypatch)
    asyncio.run(db.search_products("to%st"))
    _sql, params = conn.calls[0]
    assert "to%st" not in params
    # The stripped word feeds both the LIKE predicate and the
    # whole-word regex.
    assert params.count("tost") == 2


def test_multi_word_query_bounds_every_word(monkeypatch):
    db, conn = _fake_db(monkeypatch)
    asyncio.run(db.search_products("tost kruh"))
    sql, params = conn.calls[0]
    assert sql.count("LIKE '%' || immutable_unaccent(") == 2
    # Boundary params are the even positions (LIKE params take odds).
    assert "$2" in sql
    assert "$4" in sql
    assert params.count("tost") == 2
    assert params.count("kruh") == 2


def test_sql_contains_no_product_specific_literals(monkeypatch):
    # The fix must be general, not hard-coded for the demo item.
    db, conn = _fake_db(monkeypatch)
    asyncio.run(db.search_products("tost"))
    sql, params = conn.calls[0]
    assert EAN not in sql
    assert EAN not in params


def test_empty_query_short_circuits(monkeypatch):
    db, conn = _fake_db(monkeypatch)
    assert asyncio.run(db.search_products("   %  ")) == []
    assert conn.calls == []


# --------------------------------------------------------------------------
# 2. Acceptance against the seeded test DB (skipped without a DSN)
# --------------------------------------------------------------------------


def _search(dsn: str, query: str, limit: int = 20):
    """Call the real v1 search path (search_products) against `dsn`."""
    from service.db.psql import PostgresDatabase

    async def _run():
        db = PostgresDatabase(dsn, min_size=1, max_size=1)
        await db.connect()
        try:
            return await db.search_products(query, limit=limit)
        finally:
            if db.pool is not None:
                await db.pool.close()

    return asyncio.run(_run())


def test_tost_returns_demo_item_at_default_limit(v2_dsn):
    # The issue's failing case: the default limit (20) must include the
    # demo item, not just limit=100.
    rows = _search(v2_dsn, "tost", limit=20)
    assert EAN in [r.ean for r in rows]


def test_limit_is_respected(v2_dsn):
    rows = _search(v2_dsn, "tost", limit=5)
    assert 0 < len(rows) <= 5


def test_regression_queries_still_return_results(v2_dsn):
    for q in REGRESSION_QUERIES:
        rows = _search(v2_dsn, q, limit=20)
        assert rows, f"query {q!r} regressed: no results"


def test_regression_klara_and_toast_still_include_demo_item(v2_dsn):
    # Issue evidence: "klara" and "toast" returned the EAN before the
    # fix and must still do so.
    for q in ("klara", "toast"):
        rows = _search(v2_dsn, q, limit=100)
        assert EAN in [r.ean for r in rows], f"{q!r} lost the demo item"


def test_response_shape_unchanged(v2_dsn):
    rows = _search(v2_dsn, "tost", limit=5)
    assert rows
    for r in rows:
        assert {f.name for f in dataclasses.fields(r)} == {
            "id",
            "ean",
            "brand",
            "name",
            "quantity",
            "unit",
        }
        assert isinstance(r.id, int)
        assert isinstance(r.ean, str)


def test_ordering_is_deterministic(v2_dsn):
    first = [r.ean for r in _search(v2_dsn, "tost", limit=20)]
    second = [r.ean for r in _search(v2_dsn, "tost", limit=20)]
    assert first == second


# --------------------------------------------------------------------------
# 3. Live-DB acceptance (skipped when the live cjena DB is down)
# --------------------------------------------------------------------------


@pytest.fixture(scope="session")
def live_dsn(v2_dsn):
    """DSN for the LIVE cjena DB, same pattern as tests/test_search_trgm.py.

    Override with CJENA_V2_LIVE_DSN. Skipped (not failed) when
    unreachable: CI has no live DB.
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


def test_live_tost_returns_demo_item_within_budget(live_dsn):
    # The exact case from the issue, at the production default limit,
    # under the production 2000 ms statement budget (#56/#128).
    t0 = time.monotonic()
    rows = _search(live_dsn, "tost", limit=20)
    elapsed = time.monotonic() - t0
    assert EAN in [r.ean for r in rows]
    assert elapsed < 2.0, f"live search took {elapsed:.3f}s (> 2000 ms)"


def test_live_regressions_still_return_results(live_dsn):
    for q in REGRESSION_QUERIES:
        rows = _search(live_dsn, q, limit=20)
        assert rows, f"query {q!r} regressed on the live DB"
