"""Availability must be judged against the LATEST row — cjena-crawler #34.

Issue #34 (F01, S1): the serving query filtered `available` BEFORE
DISTINCT ON picked the latest row per (chain_product_id, store_id), so an
older available row survived when the newest row said unavailable —
search/basket could quote an obsolete price and count that store as
complete.

Three layers of proof, the first two needing NO database:

1. SQL-structure tests capture the exact query string ``_latest_prices``
   builds (via a recording fake DB and the module constant) and assert the
   availability predicate now sits OUTSIDE the DISTINCT ON subquery, bound
   to the same ``$4`` flag parameter as before, with the ordering and the
   row shape untouched.
2. Plain-dict scenario tests run a reference model of the fixed semantics
   (latest row per group wins; the row is dropped only if THAT latest row
   says available is FALSE, unless include_unavailable=True) against the
   three scenarios from the issue: unavailable-latest-row excluded, older
   available price must NOT revive, include_unavailable=True keeps it.
3. DB-backed tests (skip when no cjena_api_test DSN — tests/conftest.py)
   run the real ``_latest_prices`` against the seeded test database and
   compare it with an explicitly written latest-row-wins probe query, plus
   a real-data check that groups whose latest row is unavailable are
   excluded by default and present with include_unavailable=True.

All values here are SYNTHETIC except the DB-backed layer, which reads the
seeded cjena_api_test slice (read-only role; the live cjena DB is never
touched).
"""

from __future__ import annotations

import asyncio
import datetime as dt
import re
from decimal import Decimal

import pytest

DAY = dt.date(2026, 12, 6)  # synthetic "today"


def _built_sql() -> str:
    """The exact SQL string _latest_prices sends (same .format call)."""
    import service.routers.v2 as v2

    return v2._LATEST_PRICES_SQL.format(eff=v2._EFF.format(a="p"))


# --------------------------------------------------------------------------
# 1. SQL structure (offline — no database)
# --------------------------------------------------------------------------


def test_availability_predicate_is_outside_the_distinct_on_subquery():
    sql = _built_sql()
    # Exactly one availability predicate in the whole query ...
    assert sql.count("available IS DISTINCT FROM FALSE") == 1
    # ... and it filters the DERIVED table (the latest-row selection), not
    # the raw prices scan: `) latest WHERE ($4::bool OR latest.available ...)`.
    m = re.search(
        r"\)\s*latest\s+WHERE\s+\(\$4::bool OR latest\.available "
        r"IS DISTINCT FROM FALSE\)",
        sql,
    )
    assert m is not None, f"availability not applied after DISTINCT ON:\n{sql}"
    # The predicate must come AFTER the inner ORDER BY (i.e. after the
    # latest row per group has been picked).
    order_by = "ORDER BY p.chain_product_id, p.store_id, p.price_date DESC"
    assert order_by in sql
    assert sql.index("latest.available") > sql.index(order_by)
    # The inner WHERE (between FROM public.prices and ORDER BY) must carry
    # NO availability filter any more — that was the bug.
    inner = sql[sql.index("FROM public.prices") : sql.index(order_by)]
    assert "available" not in inner, f"inner query still filters availability:\n{inner}"


def test_distinct_on_and_ordering_unchanged():
    sql = _built_sql()
    assert "DISTINCT ON (p.chain_product_id, p.store_id)" in sql
    assert "ORDER BY p.chain_product_id, p.store_id, p.price_date DESC" in sql
    # The latest row per group is still what the subquery selects.
    assert "SELECT DISTINCT ON" in sql


def test_flag_still_binds_at_placeholder_4_and_other_params_unchanged():
    sql = _built_sql()
    assert "p.chain_product_id = ANY($1::int[])" in sql
    assert "p.price_date <= $2::date" in sql
    assert "($3::int[] IS NULL OR p.store_id = ANY($3::int[]))" in sql
    assert "($4::bool OR latest.available IS DISTINCT FROM FALSE)" in sql


def test_latest_prices_passes_flag_as_fourth_argument(monkeypatch):
    """Runtime capture: the include_unavailable flag reaches $4 unchanged."""
    import service.routers.v2 as v2

    class RecordingDB:
        def __init__(self):
            self.calls: list[tuple[str, tuple]] = []

        async def fetch(self, sql, *args):
            self.calls.append((sql, args))
            return []

    db = RecordingDB()
    monkeypatch.setattr(v2, "_v2db", lambda: db)
    out = asyncio.run(v2._latest_prices([1, 2], DAY, None, True))
    assert out == []
    assert len(db.calls) == 1
    sql, args = db.calls[0]
    assert sql == _built_sql()
    assert args == ([1, 2], DAY, None, True)


def test_latest_prices_empty_ids_skips_the_query(monkeypatch):
    import service.routers.v2 as v2

    class RecordingDB:
        def __init__(self):
            self.calls: list[tuple[str, tuple]] = []

        async def fetch(self, sql, *args):
            self.calls.append((sql, args))
            return []

    db = RecordingDB()
    monkeypatch.setattr(v2, "_v2db", lambda: db)
    assert asyncio.run(v2._latest_prices([], DAY, None, False)) == []
    assert db.calls == []


# --------------------------------------------------------------------------
# 2. Row-selection semantics on plain dicts (offline — no database)
# --------------------------------------------------------------------------


def _select_latest(rows: list[dict], include_unavailable: bool = False) -> list[dict]:
    """Reference model of the FIXED _LATEST_PRICES_SQL semantics:

    - group by (chain_product_id, store_id) and keep only the row with the
      greatest price_date (the prices table is UNIQUE on that triple, so
      the latest row per group is deterministic);
    - drop the kept row only if THAT latest row has available is False
      (SQL `available IS DISTINCT FROM FALSE`: NULL passes as available);
    - keep everything when include_unavailable is True.
    """
    latest: dict[tuple[int, int], dict] = {}
    for r in rows:
        key = (r["chain_product_id"], r["store_id"])
        cur = latest.get(key)
        if cur is None or r["price_date"] > cur["price_date"]:
            latest[key] = r
    return [
        r for r in latest.values() if include_unavailable or r["available"] is not False
    ]


def _row(cp: int, store: int, day: dt.date, available, price: str) -> dict:
    return {
        "chain_product_id": cp,
        "store_id": store,
        "price_date": day,
        "available": available,
        "eff_price": Decimal(price),
    }


def test_unavailable_latest_row_excluded_older_price_does_not_revive():
    # The issue scenario: yesterday (12-05) available at 2.99, today
    # (12-06) the row says unavailable. Default serving must NOT quote 2.99
    # and must not count this store as carrying the product.
    rows = [
        _row(1, 10, dt.date(2026, 12, 5), True, "2.99"),
        _row(1, 10, dt.date(2026, 12, 6), False, "3.49"),
    ]
    assert _select_latest(rows) == []


def test_include_unavailable_keeps_the_latest_unavailable_row():
    rows = [
        _row(1, 10, dt.date(2026, 12, 5), True, "2.99"),
        _row(1, 10, dt.date(2026, 12, 6), False, "3.49"),
    ]
    out = _select_latest(rows, include_unavailable=True)
    assert len(out) == 1
    assert out[0]["price_date"] == dt.date(2026, 12, 6)
    assert out[0]["eff_price"] == Decimal("3.49")


def test_latest_available_row_wins_over_older_unavailable():
    rows = [
        _row(1, 10, dt.date(2026, 12, 5), False, "2.99"),
        _row(1, 10, dt.date(2026, 12, 6), True, "3.49"),
    ]
    out = _select_latest(rows)
    assert len(out) == 1
    assert out[0]["price_date"] == dt.date(2026, 12, 6)
    assert out[0]["eff_price"] == Decimal("3.49")


def test_null_available_counts_as_available():
    # `IS DISTINCT FROM FALSE` keeps NULL (unknown) — same as before.
    rows = [_row(1, 10, DAY, None, "2.99")]
    assert len(_select_latest(rows)) == 1


def test_availability_is_per_store_not_per_product():
    # Store 10's latest row is unavailable; store 20's is available. Only
    # store 20 survives the default filter (store 10 must not be counted
    # as complete, store 20 must).
    rows = [
        _row(1, 10, dt.date(2026, 12, 6), False, "3.49"),
        _row(1, 20, dt.date(2026, 12, 6), True, "2.99"),
    ]
    out = _select_latest(rows)
    assert [r["store_id"] for r in out] == [20]


# --------------------------------------------------------------------------
# 3. Real query against the seeded cjena_api_test DB (skips without a DB)
# --------------------------------------------------------------------------


@pytest.fixture()
def patched_v2_settings(monkeypatch, v2_dsn):
    """Point the REAL _v2db()/settings pool at the seeded test DB."""
    from service.config import settings

    monkeypatch.setattr(settings, "v2_db_dsn", v2_dsn)
    monkeypatch.setattr(settings, "_v2_db", None)
    yield


async def _run_latest_prices(
    cp_ids: list[int], include_unavailable: bool, date: dt.date
) -> list[dict]:
    import service.routers.v2 as v2

    db = v2._v2db()
    await db.connect()
    try:
        rows = await v2._latest_prices(cp_ids, date, None, include_unavailable)
    finally:
        await db.close()
    return rows


def _seed_max_date(dbq) -> dt.date:
    return dbq("SELECT max(price_date) AS d FROM public.prices")[0]["d"]


def test_db_latest_row_wins_equivalence(patched_v2_settings, dbq):
    """The router query returns exactly the latest row per (cp, store).

    Compared against an explicitly written latest-row-wins probe: every
    returned row's price_date equals the group's max price_date, and the
    returned (cp, store) set equals the set of groups whose LATEST row is
    available (IS DISTINCT FROM FALSE).
    """
    as_of = _seed_max_date(dbq)
    cp_ids = [
        r["chain_product_id"]
        for r in dbq(
            """
            SELECT chain_product_id FROM public.prices
            GROUP BY chain_product_id HAVING count(*) > 1
            ORDER BY chain_product_id LIMIT 25
            """
        )
    ]
    assert cp_ids, "seed DB has no multi-row chain_products — cannot test"

    got = asyncio.run(_run_latest_prices(cp_ids, False, as_of))

    expected = dbq(
        """
        WITH latest AS (
            SELECT DISTINCT ON (chain_product_id, store_id)
                   chain_product_id, store_id, price_date, available
            FROM public.prices
            WHERE chain_product_id = ANY($1::int[])
              AND price_date <= $2::date
            ORDER BY chain_product_id, store_id, price_date DESC
        )
        SELECT chain_product_id, store_id, price_date
        FROM latest
        WHERE available IS DISTINCT FROM FALSE
        """,
        cp_ids,
        as_of,
    )
    got_keys = {(r["chain_product_id"], r["store_id"]): r["price_date"] for r in got}
    exp_keys = {
        (r["chain_product_id"], r["store_id"]): r["price_date"] for r in expected
    }
    assert got_keys == exp_keys


def test_db_real_sql_string_on_synthetic_multi_day_rows(patched_v2_settings, dbq):
    """The EXACT SQL string _latest_prices builds, run against synthetic
    multi-day rows injected as a read-only CTE (the seed slice holds a
    single price_date, so the issue #34 revival scenario cannot exist in
    it). Only the table reference is swapped (public.prices -> synth);
    the DISTINCT ON selection and the outer availability filter are the
    bytes the code sends.

    Scenario: (cp 1, store 10) has 12-05 available @2.99 and 12-06
    unavailable @3.49 — the old query revived 2.99; the fixed query must
    serve NOTHING for that store by default and the 12-06 row with
    include_unavailable=True. (cp 1, store 20) is available on 12-06 and
    must survive in both modes.
    """
    synth = """
        WITH synth AS (
            SELECT * FROM (VALUES
                (1, 10, DATE '2026-12-05', TRUE,  2.99::numeric, NULL::numeric,
                 NULL::numeric, NULL::numeric, NULL::date, NULL::text, NULL::numeric),
                (1, 10, DATE '2026-12-06', FALSE, 3.49::numeric, NULL::numeric,
                 NULL::numeric, NULL::numeric, NULL::date, NULL::text, NULL::numeric),
                (1, 20, DATE '2026-12-06', TRUE,  2.50::numeric, NULL::numeric,
                 NULL::numeric, NULL::numeric, NULL::date, NULL::text, NULL::numeric)
            ) AS v(chain_product_id, store_id, price_date, available,
                   regular_price, special_price, unit_price, anchor_price,
                   anchor_price_date, special_sale_type, best_price_30)
        )
    """
    sql = synth + _built_sql().replace("public.prices", "synth")
    as_of = dt.date(2026, 12, 6)

    default_rows = dbq(sql, [1], as_of, None, False)
    assert [(r["store_id"], str(r["price_date"])) for r in default_rows] == [
        (20, "2026-12-06")
    ], "unavailable latest row revived an older available price"

    flag_rows = dbq(sql, [1], as_of, None, True)
    assert sorted((r["store_id"], str(r["price_date"])) for r in flag_rows) == [
        (10, "2026-12-06"),
        (20, "2026-12-06"),
    ]
    store10 = next(r for r in flag_rows if r["store_id"] == 10)
    assert store10["eff_price"] == Decimal("3.49")


def test_db_unavailable_latest_groups_excluded_unless_flag(patched_v2_settings, dbq):
    """Groups whose LATEST row is unavailable: absent by default, present
    with include_unavailable=True (and then carrying the latest date)."""
    as_of = _seed_max_date(dbq)
    unavailable_groups = dbq(
        """
        WITH latest AS (
            SELECT DISTINCT ON (chain_product_id, store_id)
                   chain_product_id, store_id, price_date, available
            FROM public.prices
            WHERE price_date <= $1::date
            ORDER BY chain_product_id, store_id, price_date DESC
        )
        SELECT chain_product_id, store_id, price_date
        FROM latest
        WHERE available IS FALSE
        ORDER BY chain_product_id, store_id
        LIMIT 20
        """,
        as_of,
    )
    assert unavailable_groups, (
        "seed DB has no group whose latest row is unavailable — "
        "cannot exercise the issue #34 scenario"
    )
    cp_ids = sorted({r["chain_product_id"] for r in unavailable_groups})

    default_rows = asyncio.run(_run_latest_prices(cp_ids, False, as_of))
    default_keys = {(r["chain_product_id"], r["store_id"]) for r in default_rows}
    for g in unavailable_groups:
        key = (g["chain_product_id"], g["store_id"])
        assert key not in default_keys, (
            f"stale-price revival: {key} latest row unavailable but served"
        )

    flag_rows = asyncio.run(_run_latest_prices(cp_ids, True, as_of))
    flag_keys = {
        (r["chain_product_id"], r["store_id"]): r["price_date"] for r in flag_rows
    }
    for g in unavailable_groups:
        key = (g["chain_product_id"], g["store_id"])
        assert key in flag_keys
        assert flag_keys[key] == g["price_date"]
    # The flag can only ADD rows, never remove them.
    assert default_keys <= set(flag_keys)
