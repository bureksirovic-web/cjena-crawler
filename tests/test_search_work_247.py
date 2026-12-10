"""Regression for town search work after catalog and price history growth."""

import asyncio
import datetime as dt
import json

import asyncpg
import pytest

from service.routers.v2 import _search_match_sql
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
