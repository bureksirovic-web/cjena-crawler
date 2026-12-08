#!/usr/bin/env python3
"""Scratch-DB import proof for the Europa 92 adapter (issue #539).

Runs the REAL importer (service/db/import.py) against a scratch database
provisioned by tests/_db_provision.py, never the live cjena DB, and
prints the row counts read back. Same pattern as the Intersport proof
(evidence/adapter-intersport-543/scratch-import.py) and the inline
proof in tests/crawler/store/test_europa92.py.

Run from the repository root with the project environment:

    PYTHONPATH=. uv run --frozen python \
        evidence/adapter-europa92-539/scratch-import.py

The two store fixtures (tests/fixtures/europa92/) are parsed with the
adapter itself and written through ChainWriter, exactly as a crawl run
would. The directory page used for store identity is the saved evidence
copy (objavacjenika_europa92_20261208.html), fetched 2026-12-08.

Measured result 2026-12-08 (run with CJENA_REQUIRE_DB=1, local postgres):

    failed: []
    n_prices   => 32433   (12417 + 22626 declared; the importer collapses
                           the duplicate product codes the chain publishes
                           within each file — 610 extra rows in prod=7,
                           2000 in prod=22 — via UNIQUE(chain_product_id,
                           store_id, price_date); same price and anchor,
                           different barcodes)
    n_stores   => 2
    n_products => 23262   (products.csv dedupes by product ID)
    n_fresh    => 1       (cjena.fold_runs stand-in row)
    n_anchor   => 32433   (every inserted price carries an anchor price;
                           the one row without BaznaCijena shares its
                           barcode with a row that has one)
    n_city     => 2       (cities parsed from the published file names)
"""

import asyncio
import importlib
import logging
import subprocess
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))

logging.basicConfig(level=logging.WARNING)

from crawler.store.europa92 import Europa92Crawler  # noqa: E402
from crawler.store.output import ChainWriter, create_archive  # noqa: E402
from tests._db_provision import (  # noqa: E402
    deprovision,
    provision_scratch,
    require_local_postgres,
)

importer = importlib.import_module("service.db.import")

FIXTURES = REPO / "tests" / "fixtures" / "europa92"

STORES = [
    # (store id, page naziv, published file name, fixture file)
    (
        "7",
        "Importanne",
        "38824657464_Prodavaonica_Zagreb_Trg_A._Starčevića_1_POSL4_ROBA_340_20261207_1100.csv",
        FIXTURES / "prod_7_roba_20261207.csv",
    ),
    (
        "22",
        "Split Joker",
        "38824657464_Prodavaonica_Split_Put_brodarice_6_POSL15_ROBA_340_20261207_1100.csv",
        FIXTURES / "prod_22_roba_20261207.csv",
    ),
]


def su(sql: str, database: str) -> str:
    r = subprocess.run(
        [
            "sudo",
            "-n",
            "-u",
            "postgres",
            "psql",
            "-d",
            database,
            "-v",
            "ON_ERROR_STOP=1",
            "-tAc",
            sql,
        ],
        capture_output=True,
        text=True,
        timeout=120,
    )
    if r.returncode != 0:
        raise RuntimeError(f"psql failed: {r.stderr.strip()}")
    return r.stdout.strip()


def main() -> None:
    require_local_postgres()
    from service.db.psql import PostgresDatabase

    prov = provision_scratch(with_schema=True)
    assert "cjena_scratch" in prov.dsn, prov.dsn
    try:
        # DML on the superuser-created tables + the minimal cjena.fold_runs
        # mirror the importer's freshness gate (#129) writes to.
        su(f"GRANT USAGE ON SCHEMA public TO {prov.role}", prov.database)
        su(
            f"GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES "
            f"IN SCHEMA public TO {prov.role}",
            prov.database,
        )
        su(
            f"GRANT USAGE, UPDATE ON ALL SEQUENCES IN SCHEMA public TO {prov.role}",
            prov.database,
        )
        su("CREATE SCHEMA IF NOT EXISTS cjena", prov.database)
        su(
            "CREATE TABLE IF NOT EXISTS cjena.fold_runs ("
            "chain_id INTEGER NOT NULL REFERENCES chains(id), "
            "price_date DATE NOT NULL, "
            "folded_at TIMESTAMPTZ NOT NULL, "
            "verdict TEXT NOT NULL, "
            "gate_reason TEXT, "
            "prices_in INTEGER, "
            "n_stores INTEGER, "
            "PRIMARY KEY (chain_id, price_date))",
            prov.database,
        )
        su(f"GRANT USAGE ON SCHEMA cjena TO {prov.role}", prov.database)
        su(
            f"GRANT SELECT, INSERT, UPDATE ON ALL TABLES IN SCHEMA cjena "
            f"TO {prov.role}",
            prov.database,
        )

        crawler = Europa92Crawler()
        tmp = Path(tempfile.mkdtemp())
        day = tmp / "2026-12-07"
        writer = ChainWriter(day / "europa92")
        for store_id, name, filename, fixture in STORES:
            content = fixture.read_text(encoding="utf-8-sig")
            products = crawler.parse_csv(content, delimiter=";")
            store = crawler.build_store(store_id, name, filename)
            store.items = products
            writer.add(store)
        writer.finish()

        archive = tmp / "2026-12-07.zip"
        create_archive(day, archive)

        db = PostgresDatabase(prov.dsn, min_size=1, max_size=2)
        # Point the real importer at the scratch DSN, never the live DB.
        # setattr, not attribute assignment: importer is a ModuleType from
        # importlib and ty cannot resolve a bare attribute write on it.
        setattr(importer, "db", db)

        async def go():
            await db.connect()
            try:
                failed = await importer.import_archive(
                    archive, compute_stats_flag=False
                )
                print(f"failed: {failed}")
                async with db._get_conn() as conn:
                    counts = {
                        "n_prices": await conn.fetchval("SELECT count(*) FROM prices"),
                        "n_stores": await conn.fetchval("SELECT count(*) FROM stores"),
                        "n_products": await conn.fetchval(
                            "SELECT count(*) FROM chain_products WHERE chain_id = "
                            "(SELECT id FROM chains WHERE code = 'europa92')"
                        ),
                        "n_fresh": await conn.fetchval(
                            "SELECT count(*) FROM cjena.fold_runs WHERE chain_id = "
                            "(SELECT id FROM chains WHERE code = 'europa92')"
                        ),
                        "n_anchor": await conn.fetchval(
                            "SELECT count(*) FROM prices WHERE anchor_price IS NOT NULL"
                        ),
                        "n_city": await conn.fetchval(
                            "SELECT count(*) FROM stores WHERE city != ''"
                        ),
                    }
                return failed, counts
            finally:
                await db.close()

        failed, counts = asyncio.run(go())
        for key, value in counts.items():
            print(f"{key} => {value}")
        if failed:
            sys.exit(1)
    finally:
        deprovision(prov)


if __name__ == "__main__":
    main()
