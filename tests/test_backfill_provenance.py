"""cjena-hr#675 (S2): provenance backfill for rows imported before crawler #110.

ops/backfill_provenance.py re-imports archived normalized CSVs with
ON CONFLICT DO UPDATE on the PROVENANCE columns ONLY. Coverage required by
the lane brief:

  (a) backfill sets source_file/source_row on a pre-#110 row;
  (b) it does NOT overwrite existing non-null provenance or price values;
  (c) it is idempotent (re-run = no-op);
  (d) price values unchanged after backfill.

Plus: the dry run writes nothing, missing chains/stores/products are
skipped and counted, and a price row absent from the DB is inserted (the
re-import branch).

The DB-backed tests use the per-run scratch-DB pattern
(tests/_db_provision.py) and SKIP without a local postgres unless
CJENA_REQUIRE_DB=1 (fail-closed rig mode). HARD RULE (cjena-hr#675): these
tests never touch the live cjena DB — every write goes to a per-run
``cjena_scratchdb_*`` database with a private role. The offline tests
always run.
"""

import asyncio
import importlib.util
import sys
import zipfile
from contextlib import asynccontextmanager
from datetime import date
from decimal import Decimal
from pathlib import Path

import asyncpg
import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]


@asynccontextmanager
async def _conn(dsn: str):
    """asyncpg.connect is a coroutine, not an async context manager."""
    c = await asyncpg.connect(dsn)
    try:
        yield c
    finally:
        await c.close()


# "ops" is not a package; load the script by file location. Registering it
# in sys.modules first is required so dataclass type introspection can
# resolve the module's namespace.
_spec = importlib.util.spec_from_file_location(
    "backfill_provenance", REPO_ROOT / "ops" / "backfill_provenance.py"
)
assert _spec is not None
assert _spec.loader is not None
bf = importlib.util.module_from_spec(_spec)
sys.modules["backfill_provenance"] = bf
_spec.loader.exec_module(bf)

# The header the archives carried before crawler #110 (process_prices in
# service/db/import.py requires price/unit_price/best_price_30; the rest
# are optional via .get()). The 2026-12-06/07 archives also carry
# available/special_sale_type/anchor_price_date but no provenance columns.
OLD_HEADER = (
    "store_id,product_id,price,unit_price,best_price_30,anchor_price,special_price"
)
FULL_HEADER = OLD_HEADER + ",available,special_sale_type,anchor_price_date"


# ---------------------------------------------------------------------------
# Offline tests (no postgres needed)
# ---------------------------------------------------------------------------


def test_price_date_from_archive():
    assert bf.price_date_from_archive(Path("2026-12-06.zip")) == date(2026, 12, 6)
    with pytest.raises(ValueError):
        bf.price_date_from_archive(Path("not-a-date.zip"))


def test_source_file_label_format():
    assert (
        bf.source_file_label(
            Path("/mnt/e/cjena/archive/2026-12-06.zip"), "lidl/prices.csv"
        )
        == "2026-12-06.zip:lidl/prices.csv"
    )


def test_price_entry_regex():
    assert bf._PRICE_ENTRY_RE.match("lidl/prices.csv").group("chain") == "lidl"
    assert bf._PRICE_ENTRY_RE.match("archive-info.txt") is None
    assert bf._PRICE_ENTRY_RE.match("lidl/stores.csv") is None
    assert bf._PRICE_ENTRY_RE.match("lidl/") is None


def test_clean_price_mirrors_importer():
    assert bf._clean_price("") is None
    assert bf._clean_price(None) is None
    assert bf._clean_price("0") is None
    assert bf._clean_price("9.99") == Decimal("9.99")
    assert bf._clean_price("abc") is None


def test_clean_date():
    assert bf._clean_date("2026-12-01") == date(2026, 12, 1)
    assert bf._clean_date("") is None
    assert bf._clean_date(None) is None
    assert bf._clean_date("nonsense") is None


def test_main_requires_dsn(monkeypatch):
    """No DSN => exit 1; the script never falls back to a default DB."""
    monkeypatch.delenv("CJENA_BACKFILL_DSN", raising=False)
    assert bf.main([]) == 1


def test_upsert_sql_touches_only_provenance_columns():
    """The DO UPDATE SET list must contain exactly the four provenance
    columns — no price column may appear (cjena-hr#675 hard requirement)."""
    sql = bf._UPSERT_SQL
    set_clause = sql.split("DO UPDATE SET", 1)[1].split("WHERE", 1)[0]
    assigned = {
        line.split("=")[0].strip() for line in set_clause.split(",") if "=" in line
    }
    assert assigned == {
        "source_file",
        "source_row",
        "published_date",
        "source_url",
    }
    # The WHERE guard restricts updates to rows with no provenance at all
    # (the pre-#110 case) — this is also what makes re-runs idempotent.
    assert "prices.source_file IS NULL" in sql
    assert "prices.source_row IS NULL" in sql
    # price_date is part of the conflict key, never updated.
    assert "ON CONFLICT (chain_product_id, store_id, price_date)" in sql


# ---------------------------------------------------------------------------
# Scratch DB tests (real schema, real rows; never the live cjena DB)
# ---------------------------------------------------------------------------


def _su(sql: str, database: str) -> str:
    """Run SQL as the provisioning superuser (CI mode: TCP psql).

    Delegates to the same helper tests/test_provenance_db.py uses.
    """
    from tests.test_provenance_db import _su as _su_impl

    return _su_impl(sql, database)


@pytest.fixture(scope="module")
def scratch_db():
    """One provisioned scratch DB for the whole module (schema + grants).

    Each test clears ``prices`` and seeds its own chain/store/product rows;
    the chain codes are per-test unique so tests cannot interfere.
    """
    from tests._db_provision import (
        deprovision,
        provision_scratch,
        require_local_postgres,
    )

    require_local_postgres()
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
        yield prov
    finally:
        deprovision(prov)


async def _seed_price_row(dsn: str, *, with_provenance: bool = False) -> int:
    """Seed chain 'bfmain' + store 'S1' + product 'P1' + one prices row
    (price_date 2026-12-06, regular_price 9.99). Returns the prices.id.

    ``with_provenance=True`` simulates a row imported AFTER crawler #110
    (provenance already set, different price values).
    """
    conn = await asyncpg.connect(dsn)
    try:
        await conn.execute("DELETE FROM prices")
        chain_id = await conn.fetchval(
            "INSERT INTO chains (code) VALUES ('bfmain') "
            "ON CONFLICT (code) DO UPDATE SET code = EXCLUDED.code RETURNING id"
        )
        store_id = await conn.fetchval(
            "INSERT INTO stores (chain_id, code) VALUES ($1, 'S1') "
            "ON CONFLICT (chain_id, code) DO UPDATE SET code = EXCLUDED.code "
            "RETURNING id",
            chain_id,
        )
        product_db_id = await conn.fetchval(
            "INSERT INTO products (ean) VALUES ('BFILL-PROD-1') "
            "ON CONFLICT (ean) DO UPDATE SET ean = EXCLUDED.ean RETURNING id"
        )
        cp_id = await conn.fetchval(
            "INSERT INTO chain_products (chain_id, product_id, code, name) "
            "VALUES ($1, $2, 'P1', 'Test product') "
            "ON CONFLICT (chain_id, code) DO UPDATE SET name = EXCLUDED.name "
            "RETURNING id",
            chain_id,
            product_db_id,
        )
        if with_provenance:
            row_id = await conn.fetchval(
                """
                INSERT INTO prices (
                    chain_product_id, store_id, price_date, regular_price,
                    source_file, source_row, published_date, source_url
                ) VALUES ($1, $2, '2026-12-06', 1.11, 'keep-me.csv', '42',
                         '2026-11-01', 'https://example.com/keep')
                RETURNING id
                """,
                cp_id,
                store_id,
            )
        else:
            row_id = await conn.fetchval(
                """
                INSERT INTO prices (
                    chain_product_id, store_id, price_date, regular_price
                ) VALUES ($1, $2, '2026-12-06', 9.99)
                RETURNING id
                """,
                cp_id,
                store_id,
            )
        return row_id
    finally:
        await conn.close()


def _fetch_prices(dsn: str) -> list[tuple]:
    """Full snapshot of prices (all columns, ordered by id)."""

    async def _go():
        conn = await asyncpg.connect(dsn)
        try:
            rows = await conn.fetch(
                """
                SELECT id, chain_product_id, store_id, price_date,
                       regular_price, special_price, unit_price,
                       best_price_30, anchor_price, available,
                       special_sale_type, anchor_price_date,
                       source_file, source_row, published_date, source_url
                FROM prices ORDER BY id
                """
            )
            return [tuple(r) for r in rows]
        finally:
            await conn.close()

    return asyncio.run(_go())


def _fetch_row(dsn: str, row_id: int) -> dict:
    async def _go():
        conn = await asyncpg.connect(dsn)
        try:
            r = await conn.fetchrow("SELECT * FROM prices WHERE id = $1", row_id)
            return dict(r)
        finally:
            await conn.close()

    return asyncio.run(_go())


def _make_archive(tmp_path: Path, chain: str, header: str, rows: list[str]) -> Path:
    """A minimal crawl archive: one chain directory with a prices.csv."""
    path = tmp_path / "2026-12-06.zip"
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr(f"{chain}/prices.csv", header + "\n" + "\n".join(rows) + "\n")
    return path


def test_backfill_sets_source_file_and_row_on_pre110_row(scratch_db, tmp_path):
    """(a) A pre-#110 row (provenance NULL) gets source_file/source_row."""
    row_id = asyncio.run(_seed_price_row(scratch_db.dsn))
    archive = _make_archive(tmp_path, "bfmain", OLD_HEADER, ["S1,P1,9.99,,,,,"])
    summary = asyncio.run(bf.backfill_archive(scratch_db.dsn, archive, apply=True))
    assert summary.applied is True
    assert summary.rows_written == 1
    row = _fetch_row(scratch_db.dsn, row_id)
    assert row["source_file"] == "2026-12-06.zip:bfmain/prices.csv"
    assert row["source_row"] == "1"
    # published_date/source_url are NOT recoverable from the archives.
    assert row["published_date"] is None
    assert row["source_url"] is None
    # The price value itself is untouched.
    assert row["regular_price"] == Decimal("9.99")


def test_backfill_does_not_overwrite_existing_provenance_or_prices(
    scratch_db, tmp_path
):
    """(b) A row that already has provenance keeps it; price values are
    never overwritten (the DO UPDATE list has no price columns)."""
    row_id = asyncio.run(_seed_price_row(scratch_db.dsn, with_provenance=True))
    # The archive claims a DIFFERENT price (9.99) for the same key — the
    # stored 1.11 must survive.
    archive = _make_archive(tmp_path, "bfmain", OLD_HEADER, ["S1,P1,9.99,,,,,"])
    summary = asyncio.run(bf.backfill_archive(scratch_db.dsn, archive, apply=True))
    # Row excluded by the WHERE guard => nothing written at all.
    assert summary.rows_written == 0
    row = _fetch_row(scratch_db.dsn, row_id)
    assert row["source_file"] == "keep-me.csv"
    assert row["source_row"] == "42"
    assert row["published_date"] == date(2026, 11, 1)
    assert row["source_url"] == "https://example.com/keep"
    assert row["regular_price"] == Decimal("1.11")


def test_backfill_is_idempotent(scratch_db, tmp_path):
    """(c) Re-run = no-op: second apply writes 0 rows and changes nothing."""
    row_id = asyncio.run(_seed_price_row(scratch_db.dsn))
    archive = _make_archive(tmp_path, "bfmain", OLD_HEADER, ["S1,P1,9.99,,,,,"])
    first = asyncio.run(bf.backfill_archive(scratch_db.dsn, archive, apply=True))
    assert first.rows_written == 1
    before = _fetch_prices(scratch_db.dsn)
    second = asyncio.run(bf.backfill_archive(scratch_db.dsn, archive, apply=True))
    assert second.rows_written == 0
    after = _fetch_prices(scratch_db.dsn)
    assert before == after
    row = _fetch_row(scratch_db.dsn, row_id)
    assert row["source_file"] == "2026-12-06.zip:bfmain/prices.csv"


def test_backfill_price_values_unchanged(scratch_db, tmp_path):
    """(d) Every price column keeps its stored value even when the archive
    CSV carries different ones (the backfill only fills provenance)."""

    async def _seed_full():
        async with _conn(scratch_db.dsn) as conn:
            await conn.execute("DELETE FROM prices")
            chain_id = await conn.fetchval(
                "INSERT INTO chains (code) VALUES ('bfmain') "
                "ON CONFLICT (code) DO UPDATE SET code = EXCLUDED.code "
                "RETURNING id"
            )
            store_id = await conn.fetchval(
                "INSERT INTO stores (chain_id, code) VALUES ($1, 'S1') "
                "ON CONFLICT (chain_id, code) DO UPDATE SET code = EXCLUDED.code "
                "RETURNING id",
                chain_id,
            )
            product_db_id = await conn.fetchval(
                "INSERT INTO products (ean) VALUES ('BFILL-PROD-1') "
                "ON CONFLICT (ean) DO UPDATE SET ean = EXCLUDED.ean RETURNING id"
            )
            cp_id = await conn.fetchval(
                "INSERT INTO chain_products (chain_id, product_id, code, name) "
                "VALUES ($1, $2, 'P1', 'Test product') "
                "ON CONFLICT (chain_id, code) DO UPDATE SET name = EXCLUDED.name "
                "RETURNING id",
                chain_id,
                product_db_id,
            )
            row_id = await conn.fetchval(
                """
                INSERT INTO prices (
                    chain_product_id, store_id, price_date, regular_price,
                    special_price, unit_price, best_price_30, anchor_price,
                    available, special_sale_type, anchor_price_date
                ) VALUES (
                    $1, $2, '2026-12-06', 2.50, 1.99, 0.50, 3.00, 4.00,
                    TRUE, 'akcija', '2026-05-02'
                ) RETURNING id
                """,
                cp_id,
                store_id,
            )
            return row_id

    row_id = asyncio.run(_seed_full())
    # The archive CSV carries DIFFERENT values for every price column.
    archive = _make_archive(
        tmp_path,
        "bfmain",
        FULL_HEADER,
        ["S1,P1,9.99,8.88,7.77,6.66,5.55,0,rasprodaja,2026-01-01"],
    )
    summary = asyncio.run(bf.backfill_archive(scratch_db.dsn, archive, apply=True))
    assert summary.rows_written == 1
    row = _fetch_row(scratch_db.dsn, row_id)
    assert row["regular_price"] == Decimal("2.50")
    assert row["special_price"] == Decimal("1.99")
    assert row["unit_price"] == Decimal("0.50")
    assert row["best_price_30"] == Decimal("3.00")
    assert row["anchor_price"] == Decimal("4.00")
    assert row["available"] is True
    assert row["special_sale_type"] == "akcija"
    assert row["anchor_price_date"] == date(2026, 5, 2)
    # Provenance was filled, though.
    assert row["source_file"] == "2026-12-06.zip:bfmain/prices.csv"
    assert row["source_row"] == "1"


def test_dry_run_writes_nothing(scratch_db, tmp_path):
    """Default mode (apply=False) reports exact counts but commits nothing."""
    row_id = asyncio.run(_seed_price_row(scratch_db.dsn))
    archive = _make_archive(tmp_path, "bfmain", OLD_HEADER, ["S1,P1,9.99,,,,,"])
    summary = asyncio.run(bf.backfill_archive(scratch_db.dsn, archive, apply=False))
    assert summary.applied is False
    assert summary.rows_written == 1  # would-write count
    row = _fetch_row(scratch_db.dsn, row_id)
    assert row["source_file"] is None
    assert row["source_row"] is None


def test_missing_chain_store_product_are_skipped(scratch_db, tmp_path):
    """A chain absent from the DB, an unknown store and an unknown product
    are skipped and counted; known rows still backfill."""
    row_id = asyncio.run(_seed_price_row(scratch_db.dsn))
    archive_path = tmp_path / "2026-12-06.zip"
    with zipfile.ZipFile(archive_path, "w") as zf:
        # 'ghost' chain is not in the DB at all.
        zf.writestr("ghost/prices.csv", OLD_HEADER + "\nS1,P1,9.99,,,,,\n")
        # Known chain, but rows for an unknown store and an unknown product.
        zf.writestr(
            "bfmain/prices.csv",
            OLD_HEADER + "\nS1,P1,9.99,,,,,\nS9,P1,9.99,,,,,\nS1,P9,9.99,,,,,\n",
        )
    summary = asyncio.run(bf.backfill_archive(scratch_db.dsn, archive_path, apply=True))
    assert "ghost" in summary.chains_skipped
    # The ghost chain is skipped before its CSV is read, so only the
    # bfmain rows are counted.
    assert summary.rows_read == 3
    assert summary.rows_skipped_unknown_store == 1
    assert summary.rows_skipped_unknown_product == 1
    assert summary.rows_written == 1
    row = _fetch_row(scratch_db.dsn, row_id)
    assert row["source_row"] == "1"  # first data row of bfmain/prices.csv


def test_price_row_absent_from_db_is_inserted(scratch_db, tmp_path):
    """The re-import branch: a key missing from prices is INSERTed with the
    archive's values plus provenance."""

    async def _seed_entities_only():
        async with _conn(scratch_db.dsn) as conn:
            await conn.execute("DELETE FROM prices")
            chain_id = await conn.fetchval(
                "INSERT INTO chains (code) VALUES ('bfmain') "
                "ON CONFLICT (code) DO UPDATE SET code = EXCLUDED.code "
                "RETURNING id"
            )
            await conn.execute(
                "INSERT INTO stores (chain_id, code) VALUES ($1, 'S1') "
                "ON CONFLICT (chain_id, code) DO NOTHING",
                chain_id,
            )
            product_db_id = await conn.fetchval(
                "INSERT INTO products (ean) VALUES ('BFILL-PROD-1') "
                "ON CONFLICT (ean) DO UPDATE SET ean = EXCLUDED.ean RETURNING id"
            )
            await conn.execute(
                "INSERT INTO chain_products (chain_id, product_id, code, name) "
                "VALUES ($1, $2, 'P1', 'Test product') "
                "ON CONFLICT (chain_id, code) DO UPDATE SET name = EXCLUDED.name",
                chain_id,
                product_db_id,
            )

    asyncio.run(_seed_entities_only())
    archive = _make_archive(tmp_path, "bfmain", OLD_HEADER, ["S1,P1,9.99,0.50,,,,"])
    summary = asyncio.run(bf.backfill_archive(scratch_db.dsn, archive, apply=True))
    assert summary.rows_written == 1
    rows = _fetch_prices(scratch_db.dsn)
    assert len(rows) == 1
    (row,) = rows
    assert row[4] == Decimal("9.99")  # regular_price from the archive
    assert row[6] == Decimal("0.50")  # unit_price from the archive
    assert row[12] == "2026-12-06.zip:bfmain/prices.csv"  # source_file
    assert row[13] == "1"  # source_row
