"""Regression coverage for the current-offers read and publication paths."""

from __future__ import annotations

import asyncio
import json
from datetime import date
from decimal import Decimal

import asyncpg
import pytest

from service.db.base import Price
from service.db.psql import PostgresDatabase
from service.db.ro import ReadOnlyDatabase
from service.routers import v2
from tests._db_provision import (
    _pg,
    deprovision,
    load_current_store_prices,
    provision_scratch,
)


def test_latest_prices_starts_from_projection(monkeypatch):
    class RecordingDB:
        async def fetch(self, sql, *args):
            assert "FROM cjena.current_store_prices" in sql
            assert "DISTINCT ON" not in sql
            return []

    monkeypatch.setattr(v2, "_v2db", RecordingDB)
    for stores in (None, [1]):
        assert asyncio.run(v2._latest_prices([1], date(2026, 12, 8), stores)) == []


@pytest.fixture
def offers_db():
    provision = provision_scratch(with_schema=True)
    try:
        _pg(
            f"""
            INSERT INTO chains (id, code) VALUES (1, 'a'), (2, 'b');
            INSERT INTO stores (id, chain_id, code) VALUES (1, 1, 'a'), (2, 2, 'b');
            INSERT INTO products (id, ean) VALUES (1, '100'), (2, '200');
            INSERT INTO chain_products (id, chain_id, product_id, code, name)
            VALUES (1, 1, 1, 'a', 'Mlijeko'), (2, 2, 2, 'b', 'Kruh');
            INSERT INTO prices (chain_product_id, store_id, price_date, regular_price)
            VALUES (1, 1, '2026-12-06', 3), (2, 2, '2026-12-08', 5);
            TRUNCATE cjena.current_store_prices;
            GRANT SELECT, INSERT, UPDATE, DELETE ON prices TO {provision.role};
            GRANT SELECT ON chain_products TO {provision.role};
            GRANT USAGE ON SEQUENCE prices_id_seq TO {provision.role};
            ALTER TABLE cjena.current_store_prices ADD CHECK (regular_price < 10);
            """,
            database=provision.database,
        )
        load_current_store_prices(provision.database)
        yield provision
    finally:
        deprovision(provision)


def test_projection_import_correction_and_rollback(offers_db, monkeypatch):
    async def run():
        db = PostgresDatabase(offers_db.dsn, min_size=1, max_size=1)
        await db.connect()
        reader = ReadOnlyDatabase(offers_db.dsn, min_size=1, max_size=1)
        await reader.connect()
        monkeypatch.setattr(v2, "_v2db", lambda: reader)
        day = date(2026, 12, 8)
        prior = date(2026, 12, 7)

        def milk(day, regular, **fields):
            return Price(
                chain_product_id=1,
                store_id=1,
                price_date=day,
                regular_price=Decimal(regular),
                **fields,
            )

        try:
            assert (
                await db._fetchval("SELECT count(*) FROM cjena.current_store_prices")
                == 2
            )
            assert await db.add_many_prices([milk(day, 4, available=False)]) == 1
            assert await db.add_many_prices([milk(prior, 2)]) == 1
            assert await v2._latest_prices([1], day, None) == []
            flagged = await v2._latest_prices([1], day, [1, 1], True)
            assert [(r["price_date"], r["eff_price"]) for r in flagged] == [(day, 4)]
            historic = await v2._latest_prices([1], prior, [1])
            assert [(r["price_date"], r["eff_price"]) for r in historic] == [(prior, 2)]
            assert (await v2._latest_prices([2], day, None))[0]["eff_price"] == 5

            corrected = milk(
                day,
                4,
                available=True,
                special_price=Decimal("3.50"),
                anchor_price_date=prior,
            )
            assert await db.add_many_prices([corrected]) == 1
            assert await db.add_many_prices([corrected]) == 0
            [offer] = await v2._latest_prices([1], day, None)
            assert offer["eff_price"] == Decimal("3.50")
            assert offer["anchor_price_date"] == prior

            with pytest.raises(asyncpg.CheckViolationError):
                await db.add_many_prices([milk(day, 11)])
            assert (
                await db._fetchval(
                    "SELECT regular_price FROM prices WHERE chain_product_id = 1 AND price_date = $1",
                    day,
                )
                == 4
            )
            assert (await v2._latest_prices([1], day, None))[0] == offer

            _pg(
                "UPDATE chain_products SET product_id = 2 WHERE id = 1;"
                "DELETE FROM prices WHERE chain_product_id = 1 AND price_date = '2026-12-08';",
                database=offers_db.database,
            )
            assert (await v2._latest_prices([1], day, None))[0]["price_date"] == prior
            assert (
                await db._fetchval(
                    "SELECT product_id FROM cjena.current_store_prices WHERE chain_product_id = 1"
                )
                == 2
            )
        finally:
            await reader.close()
            await db.close()

    asyncio.run(run())


def test_current_lookup_does_not_execute_history_probe(dbq):
    row = dbq(
        "SELECT chain_product_id, store_id, max(price_date) OVER () AS day "
        "FROM cjena.current_store_prices LIMIT 1"
    )[0]
    plan = dbq(
        "EXPLAIN (ANALYZE, FORMAT JSON) " + v2._SCOPED_LATEST_PRICES_SQL,
        [row["chain_product_id"]],
        row["day"],
        [row["store_id"]],
        True,
    )[0]["QUERY PLAN"]
    root = json.loads(plan)[0]["Plan"]

    def nodes(node):
        yield node
        for child in node.get("Plans", []):
            yield from nodes(child)

    all_nodes = list(nodes(root))
    history_nodes = [
        node for node in all_nodes if node.get("Relation Name") == "prices"
    ]
    assert history_nodes and all(node["Actual Loops"] == 0 for node in history_nodes)
    assert root["Actual Rows"] == 1


def test_concurrent_backdated_insert_is_visible_after_head_delete(offers_db):
    async def run():
        head = date(2026, 12, 8)
        prior = date(2026, 12, 7)
        writer = await asyncpg.connect(offers_db.dsn)
        correction = await asyncpg.connect(offers_db.dsn)
        try:
            insert = """
                INSERT INTO prices (chain_product_id, store_id, price_date, regular_price)
                VALUES (1, 1, $1, 4)
            """
            await writer.execute(insert, head)
            async with writer.transaction():
                await writer.execute(insert, prior)
                deleting = asyncio.create_task(
                    correction.execute(
                        "DELETE FROM prices WHERE chain_product_id = 1 AND price_date = $1",
                        head,
                    )
                )
                async with asyncio.timeout(5):
                    while not await writer.fetchval(
                        "SELECT $1::int = ANY(pg_blocking_pids($2))",
                        writer.get_server_pid(),
                        correction.get_server_pid(),
                    ):
                        await asyncio.sleep(0.01)

            assert await asyncio.wait_for(deleting, 5) == "DELETE 1"
            assert (
                await writer.fetchval(
                    "SELECT price_date FROM cjena.current_store_prices WHERE chain_product_id = 1"
                )
                == prior
            )
        finally:
            await correction.close()
            await writer.close()

    asyncio.run(run())
