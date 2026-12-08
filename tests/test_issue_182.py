import argparse
import asyncio
from datetime import date, timedelta

import pytest

from service.db import clean_prices
from service.db.psql import PostgresDatabase
from tests._db_provision import _pg, deprovision, provision_scratch


def test_issue_182_retention_floor():
    with pytest.raises(argparse.ArgumentTypeError, match="15 to 360"):
        clean_prices.keep_days("14")
    assert clean_prices.keep_days("15") == 15


@pytest.fixture
def issue_182_database():
    provision = provision_scratch(with_schema=True)
    try:
        _pg(
            f"GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public "
            f"TO {provision.role}; GRANT USAGE ON ALL SEQUENCES IN SCHEMA public "
            f"TO {provision.role}",
            database=provision.database,
        )
        yield PostgresDatabase(provision.dsn, min_size=1, max_size=2)
    finally:
        deprovision(provision)


def test_issue_182_retention_cutoffs(issue_182_database, monkeypatch):
    db = issue_182_database
    monkeypatch.setattr(clean_prices, "db", db)

    async def run():
        today = date.today()
        dates = [today - timedelta(days=age) for age in (91, 90, 36, 35)]
        await db.connect()
        try:
            async with db._get_conn() as conn:
                chain_id = await conn.fetchval(
                    "INSERT INTO chains (code) VALUES ('active') RETURNING id"
                )
                store_id = await conn.fetchval(
                    "INSERT INTO stores (chain_id, code) VALUES ($1, 's') RETURNING id",
                    chain_id,
                )
                product_id = await conn.fetchval(
                    "INSERT INTO chain_products (chain_id, code, name) "
                    "VALUES ($1, 'p', 'Test price') RETURNING id",
                    chain_id,
                )
                for day in dates:
                    await conn.execute(
                        "INSERT INTO prices (chain_product_id, store_id, price_date, regular_price) "
                        "VALUES ($1, $2, $3, 1)",
                        product_id,
                        store_id,
                        day,
                    )
                    await conn.execute(
                        "INSERT INTO chain_prices (chain_product_id, price_date, min_price, "
                        "max_price, avg_price) VALUES ($1, $2, 1, 1, 1)",
                        product_id,
                        day,
                    )
                    await conn.execute(
                        "INSERT INTO chain_stats (chain_id, price_date, price_count, store_count) "
                        "VALUES ($1, $2, 1, 1)",
                        chain_id,
                        day,
                    )
            await clean_prices.clean_prices(35, dry_run=True)
            assert await db._fetchval("SELECT count(*) FROM prices") == 4
            assert await db._fetchval("SELECT count(*) FROM chain_prices") == 4
            await clean_prices.clean_prices(35, dry_run=False)
            assert (
                await db._fetchval(
                    "SELECT array_agg(price_date ORDER BY price_date) FROM prices"
                )
                == dates[3:]
            )
            assert (
                await db._fetchval(
                    "SELECT array_agg(price_date ORDER BY price_date) FROM chain_prices"
                )
                == dates[1:]
            )
            assert await db._fetchval("SELECT count(*) FROM chain_stats") == 4
        finally:
            await db.close()

    asyncio.run(run())
