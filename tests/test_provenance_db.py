"""cjena-hr#660 part 1: provenance columns on ``prices`` + importer populates them.

crawler #110 (c747023) added optional per-price provenance fields
(source_file, source_row, published_date, source_url) to the Product model
and four matching columns to PRICE_COLUMNS in crawler/store/output.py. The
normalized CSVs carry them; this lane persists them in the DB.

Coverage:
  * schema: psql.sql declares the four columns (CREATE TABLE + the
    ALTER TABLE ... ADD COLUMN IF NOT EXISTS migration pattern the file
    already uses), and a scratch DB built from psql.sql actually has them;
  * importer (offline): process_prices populates the fields from a CSV that
    carries provenance, and tolerates archives without the columns at all
    (older archives) or with empty cells — the same ``.get() or ""``
    pattern the existing optional columns use;
  * importer (scratch DB): add_many_prices round-trips provenance values
    and stores NULL when the Price has none.

The DB-backed tests use the per-run scratch-DB pattern
(tests/_db_provision.py) and SKIP without a local postgres unless
CJENA_REQUIRE_DB=1 (fail-closed rig mode). The offline tests always run.
"""

import asyncio
import importlib
import subprocess
from datetime import date
from decimal import Decimal

import pytest

# "import" is a keyword, so the module can't be imported with a statement
importer = importlib.import_module("service.db.import")

from service.db.models import Chain, ChainProduct, Price, Store  # noqa: E402

PROVENANCE_COLUMNS = ("source_file", "source_row", "published_date", "source_url")

# The header archives carried before crawler #110 (process_prices requires
# price/unit_price/best_price_30; the rest are optional via .get()).
OLD_HEADER = (
    "store_id,product_id,price,unit_price,best_price_30,anchor_price,special_price"
)


# ---------------------------------------------------------------------------
# Offline: schema text
# ---------------------------------------------------------------------------


def _psql_sql_text() -> str:
    from pathlib import Path

    path = Path(__file__).resolve().parents[1] / "service" / "db" / "psql.sql"
    return path.read_text()


def test_psql_sql_declares_provenance_columns():
    sql = _psql_sql_text()
    # CREATE TABLE prices carries them ...
    create = sql.split("CREATE TABLE IF NOT EXISTS prices", 1)[1].split(
        "ALTER TABLE prices ALTER COLUMN", 1
    )[0]
    for col in PROVENANCE_COLUMNS:
        assert col in create, f"prices CREATE TABLE is missing {col}"
    # ... and the migration ALTER adds them to databases that predate them.
    alter = sql.split("ALTER TABLE prices\nADD COLUMN IF NOT EXISTS", 1)
    assert len(alter) == 2, "psql.sql lost its ADD COLUMN IF NOT EXISTS migration"
    for col in PROVENANCE_COLUMNS:
        assert f"ADD COLUMN IF NOT EXISTS {col}" in "ALTER TABLE prices\n" + alter[1]


def test_schema_ready_requires_provenance_columns():
    from service.db import schema_ready

    for col in PROVENANCE_COLUMNS:
        assert ("prices", col) in schema_ready.REQUIRED_COLUMNS


# ---------------------------------------------------------------------------
# Offline: importer logic (fake DB, no postgres needed)
# ---------------------------------------------------------------------------


class _FakeDatabase:
    """Minimal stand-in: records what add_many_prices receives."""

    def __init__(self):
        self.prices = []

    async def add_many_prices(self, prices):
        self.prices.extend(prices)
        return len(prices)


@pytest.fixture
def fake_db(monkeypatch):
    fake = _FakeDatabase()
    monkeypatch.setattr(importer, "db", fake)
    return fake


def _write_prices_csv(tmp_path, header: str, rows: list[str]):
    path = tmp_path / "prices.csv"
    path.write_text(header + "\n" + "\n".join(rows) + "\n")
    return path


def test_process_prices_populates_provenance(fake_db, tmp_path):
    header = OLD_HEADER + ",source_file,source_row,published_date,source_url"
    path = _write_prices_csv(
        tmp_path,
        header,
        [
            "1,100,9.99,9.99,10.50,11.00,,file-a.csv,42,2026-12-01,"
            "https://example.com/price-list"
        ],
    )
    summary = asyncio.run(
        importer.process_prices(
            price_date=date(2026, 12, 7),
            prices_path=path,
            chain_id=1,
            store_map={"1": 1},
            chain_product_map={"100": 7},
        )
    )
    assert summary.inserted == 1
    (p,) = fake_db.prices
    assert p.chain_product_id == 7
    assert p.source_file == "file-a.csv"
    assert p.source_row == "42"
    assert p.published_date == date(2026, 12, 1)
    assert p.source_url == "https://example.com/price-list"


def test_process_prices_missing_provenance_columns(fake_db, tmp_path):
    """Archives written before crawler #110 carry no provenance columns."""
    path = _write_prices_csv(tmp_path, OLD_HEADER, ["1,100,9.99,9.99,10.50,11.00,"])
    summary = asyncio.run(
        importer.process_prices(
            price_date=date(2026, 12, 7),
            prices_path=path,
            chain_id=1,
            store_map={"1": 1},
            chain_product_map={"100": 7},
        )
    )
    assert summary.inserted == 1
    (p,) = fake_db.prices
    assert p.source_file is None
    assert p.source_row is None
    assert p.published_date is None
    assert p.source_url is None


def test_process_prices_empty_provenance_values_become_none(fake_db, tmp_path):
    header = OLD_HEADER + ",source_file,source_row,published_date,source_url"
    path = _write_prices_csv(tmp_path, header, ["1,100,9.99,9.99,10.50,11.00,,,,"])
    summary = asyncio.run(
        importer.process_prices(
            price_date=date(2026, 12, 7),
            prices_path=path,
            chain_id=1,
            store_map={"1": 1},
            chain_product_map={"100": 7},
        )
    )
    assert summary.inserted == 1
    (p,) = fake_db.prices
    assert p.source_file is None
    assert p.source_row is None
    assert p.published_date is None
    assert p.source_url is None


# ---------------------------------------------------------------------------
# Scratch DB: real schema + real INSERT round-trip
# ---------------------------------------------------------------------------


def _su(sql: str, database: str) -> str:
    """Run SQL as the provisioning superuser (CI mode: TCP psql)."""
    import os

    admin = os.environ.get("CJENA_CI_DSN", "").strip()
    if admin:
        from urllib.parse import urlsplit, urlunsplit

        parts = urlsplit(admin)
        dsn = urlunsplit(parts._replace(path=f"/{database}"))
        cmd = ["psql", dsn, "-v", "ON_ERROR_STOP=1", "-tAc", sql]
    else:
        cmd = [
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
        ]
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
    if r.returncode != 0:
        raise RuntimeError(f"psql failed: {r.stderr.strip()}")
    return r.stdout.strip()


def test_scratch_schema_has_provenance_columns(monkeypatch):
    from tests._db_provision import (
        deprovision,
        provision_scratch,
        require_local_postgres,
    )

    require_local_postgres()
    from service.db.psql import PostgresDatabase

    prov = provision_scratch(with_schema=True)
    try:
        # information_schema.columns only shows tables the connecting role
        # can read; the superuser created them, so grant SELECT first.
        _su(f"GRANT USAGE ON SCHEMA public TO {prov.role}", prov.database)
        _su(
            f"GRANT SELECT ON ALL TABLES IN SCHEMA public TO {prov.role}",
            prov.database,
        )

        async def _go():
            db = PostgresDatabase(prov.dsn, min_size=1, max_size=2)
            await db.connect()
            try:
                async with db._get_conn() as conn:
                    rows = await conn.fetch(
                        "SELECT column_name, data_type, is_nullable "
                        "FROM information_schema.columns "
                        "WHERE table_name = 'prices' "
                        "AND column_name = ANY($1::text[])",
                        list(PROVENANCE_COLUMNS),
                    )
                return {
                    r["column_name"]: (r["data_type"], r["is_nullable"]) for r in rows
                }
            finally:
                await db.close()

        found = asyncio.run(_go())
        assert set(found) == set(PROVENANCE_COLUMNS)
        # Nullable: chains that publish no provenance leave them NULL.
        for col, (_dtype, nullable) in found.items():
            assert nullable == "YES", f"{col} must be nullable"
        assert found["source_file"][0] == "text"
        assert found["source_row"][0] == "text"
        assert found["published_date"][0] == "date"
        assert found["source_url"][0] == "text"
    finally:
        deprovision(prov)


def test_add_many_prices_roundtrips_provenance(monkeypatch):
    from tests._db_provision import (
        deprovision,
        provision_scratch,
        require_local_postgres,
    )

    require_local_postgres()
    from service.db.psql import PostgresDatabase

    prov = provision_scratch(with_schema=True)
    try:
        # The private role needs DML on the tables the superuser created.
        _su(f"GRANT USAGE ON SCHEMA public TO {prov.role}", prov.database)
        _su(
            f"GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES "
            f"IN SCHEMA public TO {prov.role}",
            prov.database,
        )
        _su(
            f"GRANT USAGE, UPDATE ON ALL SEQUENCES IN SCHEMA public TO {prov.role}",
            prov.database,
        )

        async def _go():
            db = PostgresDatabase(prov.dsn, min_size=1, max_size=2)
            await db.connect()
            try:
                chain_id = await db.add_chain(Chain(code="provtest"))
                store_id = await db.add_store(Store(chain_id=chain_id, code="S1"))
                # ChainProduct.product_id is a non-Optional int; create the
                # product row first (add_ean is idempotent per issue #112).
                product_db_id = await db.add_ean("1234567890123")
                await db.add_many_chain_products(
                    [
                        ChainProduct(
                            chain_id=chain_id,
                            product_id=product_db_id,
                            code="P1",
                            name="Test",
                        )
                    ]
                )
                cp_id = (await db.get_chain_product_map(chain_id))["P1"]
                n = await db.add_many_prices(
                    [
                        Price(
                            chain_product_id=cp_id,
                            store_id=store_id,
                            price_date=date(2026, 12, 7),
                            regular_price=Decimal("9.99"),
                            source_file="file-a.csv",
                            source_row="42",
                            published_date=date(2026, 12, 1),
                            source_url="https://example.com/price-list",
                        ),
                        # No provenance at all: must land as NULL, not crash.
                        Price(
                            chain_product_id=cp_id,
                            store_id=store_id,
                            price_date=date(2026, 12, 8),
                            regular_price=Decimal("8.99"),
                        ),
                    ]
                )
                assert n == 2
                async with db._get_conn() as conn:
                    rows = await conn.fetch(
                        "SELECT price_date, source_file, source_row, "
                        "published_date, source_url FROM prices "
                        "ORDER BY price_date"
                    )
                return [dict(r) for r in rows]
            finally:
                await db.close()

        rows = asyncio.run(_go())
        assert len(rows) == 2
        first, second = rows
        assert first["source_file"] == "file-a.csv"
        assert first["source_row"] == "42"
        assert first["published_date"] == date(2026, 12, 1)
        assert first["source_url"] == "https://example.com/price-list"
        assert second["source_file"] is None
        assert second["source_row"] is None
        assert second["published_date"] is None
        assert second["source_url"] is None
    finally:
        deprovision(prov)
