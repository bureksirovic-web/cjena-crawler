"""Regression for town search work after catalog and price history growth."""

import asyncio
import datetime as dt
import json

import asyncpg
import pytest

from service.routers.v2 import _LATEST_LISTING_STORE_SQL, _search_match_sql
from tests._db_provision import _pg, deprovision, provision_scratch


@pytest.fixture(scope="module")
def search_db():
    provision = provision_scratch(with_schema=True)
    try:
        # Many lexical hits have historical prices, but their latest offer
        # says unavailable. Other lexical hits belong to an out-of-town chain.
        _pg(
            """
            INSERT INTO chains (id, code) VALUES (1, 'spar'), (2, 'emmezeta');
            INSERT INTO stores (id, chain_id, code)
            VALUES (1, 1, 'zagreb'), (2, 2, 'split');
            INSERT INTO products (id, ean)
            SELECT n, n::text FROM generate_series(1, 5000) AS n;
            INSERT INTO chain_products (id, chain_id, product_id, code, name)
            SELECT n, CASE WHEN n <= 2500 THEN 1 ELSE 2 END, n, n::text,
                   CASE WHEN n % 2 = 1 THEN 'KAVA ' ELSE 'SUNCOKRETOVO ULJE ' END || n
            FROM generate_series(1, 5000) AS n;
            INSERT INTO prices (chain_product_id, store_id, price_date, regular_price, available)
            SELECT cp.id, cp.chain_id, DATE '2026-12-10' - age, 2,
                   age > 0 OR cp.id IN (1, 2)
            FROM chain_products cp CROSS JOIN generate_series(0, 44) AS age;
            ANALYZE;
            GRANT USAGE ON SCHEMA public TO """
            + provision.role
            + "; GRANT SELECT ON ALL TABLES IN SCHEMA public TO "
            + provision.role,
            database=provision.database,
        )
        yield provision.dsn
    finally:
        deprovision(provision)


@pytest.mark.parametrize(("query", "expected"), [("kava", 1), ("ulje", 2)])
def test_town_search_price_work_is_bounded(search_db, query, expected):
    sql, args = _search_match_sql(
        query, 3, None, False, scoped=True, basket_patterns=None, ranked=True
    )
    args.extend(([1], dt.date(2026, 12, 10), False))

    async def probe():
        conn = await asyncpg.connect(search_db, server_settings={"jit": "off"})
        try:
            rows = await conn.fetch(sql, *args)
            raw = await conn.fetchval(
                "EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) " + sql, *args
            )
            return [row["product_id"] for row in rows], json.loads(raw)[0]["Plan"]
        finally:
            await conn.close()

    ids, plan = asyncio.run(probe())
    assert ids == [expected]
    blocks = plan["Shared Hit Blocks"] + plan["Shared Read Blocks"]
    # Count logical I/O so CI host load and filesystem caching do not affect
    # the budget. A latest-row probe per local listing fits comfortably.
    assert blocks < 20_000, f"{query} touched {blocks:,} shared blocks"


def test_latest_listing_store_lookup_picks_row_on_or_before_date(search_db):
    # Luna BLOCK on PR #249: the diff excerpt did not include the definition
    # of _LATEST_LISTING_STORE_SQL, so the latest-row-per-(listing, store)
    # semantics could not be verified from the excerpt alone. This pins the
    # contract directly: for listing 1 / store 1 the fixture has a price on
    # every day from 2026-10-27 through 2026-12-10, so
    #   - a mid-history date resolves to that exact day's row,
    #   - a future date clamps to the newest row on or before it,
    #   - a date before any data returns nothing.
    sql = _LATEST_LISTING_STORE_SQL.format(listing_id="1", store_id="1", date="{date}")

    async def probe(requested: str):
        conn = await asyncpg.connect(search_db, server_settings={"jit": "off"})
        try:
            # Production binds the date as an asyncpg parameter ($N::date);
            # here we inline a quoted literal so the SQL is self-contained.
            row = await conn.fetchrow(sql.format(date=f"'{requested}'"))
            return None if row is None else row["price_date"]
        finally:
            await conn.close()

    # Mid-history: the requested day's own row is the latest on or before it.
    assert asyncio.run(probe("2026-11-15")) == dt.date(2026, 11, 15)
    # Future date: clamps to the newest available row (2026-12-10), never a
    # later-dated row that does not exist yet.
    assert asyncio.run(probe("2026-12-25")) == dt.date(2026, 12, 10)
    # Before any data: no row, so the lateral join yields nothing (the search
    # treats that listing/store as having no price for that day).
    assert asyncio.run(probe("2026-10-01")) is None
