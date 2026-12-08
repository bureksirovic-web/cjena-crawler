"""cjena-hr#686 (S2): apply upstream #31 re-import no-op fix to prices.

``add_many_prices`` used a bare ``ON CONFLICT DO NOTHING`` on the
``INSERT ... SELECT * FROM temp_prices`` against ``prices`` whose UNIQUE
constraint is ``(chain_product_id, store_id, price_date)``
(service/db/psql.sql). That silently DISCARDED corrected rows on re-import:
a wrong price kept its wrong value forever when a later crawl carried the
corrected one. The fix replaces DO NOTHING with a guarded
``ON CONFLICT (...) DO UPDATE SET ... WHERE <each price column> IS DISTINCT
FROM EXCLUDED.<col>``: changed rows apply the correction and count in the
returned rowcount; unchanged rows stay no-ops (no row version, no index
churn, not counted), keeping the caller's ``result.split(" ")`` rowcount
semantics meaningful.

Coverage:
  * offline (always runs): the SQL text of ``add_many_prices`` carries the
    verified conflict target, the DO UPDATE over the price-bearing columns
    only, and the IS DISTINCT FROM guard; the bare DO NOTHING is gone.
  * DB-backed (scratch postgres via tests/_db_provision.py, SKIP without a
    local postgres unless CJENA_REQUIRE_DB=1 — fail-closed rig mode):
    (a) re-importing a row with a CHANGED price applies the correction and
        counts it in the rowcount;
    (b) re-importing an UNCHANGED row is a no-op: rowcount 0, value intact,
        and no new row version (xmin unchanged);
    (c) provenance columns keep their first-import values on conflict
        (conservative choice documented in psql.py);
    (d) a mixed batch: only the changed and new rows are counted.

Falsification: against the pre-fix bare DO NOTHING,
``test_reimport_changed_price_applies_correction`` FAILS (rowcount 0 and
the stale price stays), and ``test_provenance_columns_kept_on_conflict``
FAILS if a future change starts overwriting provenance. Red output is
preserved in evidence/reimport-fork-686/. The within-batch-duplicate test
falsifies the dedupe: without it, deichmann/europa92 archives raise
CardinalityViolationError (evidence/reimport-fork-686/full-suite-prefix-run.log).

All DB work for a test happens inside ONE ``asyncio.run`` because an
asyncpg pool is bound to the event loop that created it (same pattern as
tests/test_provenance_db.py).

Run (from the repo root):
    CJENA_REQUIRE_DB=1 uv run --frozen pytest tests/test_reimport_31_686.py -v
"""

from __future__ import annotations

import asyncio
import os
import subprocess
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest

from service.db.models import Chain, ChainProduct, Price, Store
from service.db.psql import PostgresDatabase

PRICE_COLUMNS = (
    "regular_price",
    "special_price",
    "unit_price",
    "best_price_30",
    "anchor_price",
    "available",
    "special_sale_type",
    "anchor_price_date",
)
PROVENANCE_COLUMNS = ("source_file", "source_row", "published_date", "source_url")


# ---------------------------------------------------------------------------
# Offline: SQL text of add_many_prices (runs everywhere, no postgres)
# ---------------------------------------------------------------------------


def _psql_py_text() -> str:
    path = Path(__file__).resolve().parents[1] / "service" / "db" / "psql.py"
    return path.read_text()


def _add_many_prices_sql() -> str:
    """Extract the INSERT statement text from add_many_prices."""
    text = _psql_py_text()
    seg = text.split("async def add_many_prices", 1)[1]
    start = seg.index("INSERT INTO prices(")
    end = seg.index('"""', start)
    return seg[start:end]


def test_add_many_prices_has_guarded_do_update():
    sql = _add_many_prices_sql()
    # The verified conflict target (psql.sql: UNIQUE (chain_product_id,
    # store_id, price_date)) — a bare DO NOTHING is gone from this method.
    assert "ON CONFLICT DO NOTHING" not in sql
    assert "ON CONFLICT (chain_product_id, store_id, price_date) DO UPDATE SET" in sql
    # Every price-bearing column is updated from EXCLUDED ...
    for col in PRICE_COLUMNS:
        assert f"{col} = EXCLUDED.{col}" in sql, f"DO UPDATE misses {col}"
    # ... and guarded by IS DISTINCT FROM so unchanged rows are no-ops.
    for col in PRICE_COLUMNS:
        assert f"prices.{col} IS DISTINCT FROM EXCLUDED.{col}" in sql, (
            f"WHERE guard misses {col}"
        )
    # Provenance columns are NOT part of the DO UPDATE / guard (the
    # conservative choice: keep first-import provenance).
    for col in PROVENANCE_COLUMNS:
        assert f"{col} = EXCLUDED.{col}" not in sql, (
            f"provenance column {col} must not be overwritten on conflict"
        )


# ---------------------------------------------------------------------------
# DB-backed: scratch postgres (SKIP without one unless CJENA_REQUIRE_DB=1)
# ---------------------------------------------------------------------------


def _su(sql: str, database: str) -> str:
    """Run SQL as the provisioning superuser (CI mode: TCP psql)."""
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


@pytest.fixture
def scratch_provision():
    """A scratch DB with the real schema, DML-granted to the private role.

    Yields the ScratchProvision; each test opens its own PostgresDatabase
    inside a single ``asyncio.run`` (asyncpg pools are loop-bound).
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


async def _setup(db: PostgresDatabase) -> tuple[int, int]:
    """Create chain/store/product fixtures; return (cp_id, store_id)."""
    chain_id = await db.add_chain(Chain(code="reimport31"))
    store_id = await db.add_store(Store(chain_id=chain_id, code="S1", lat=45.0, lon=15.0))
    product_db_id = await db.add_ean("1234567890686")
    await db.add_many_chain_products(
        [
            ChainProduct(
                chain_id=chain_id,
                product_id=product_db_id,
                code="P686",
                name="Test",
            )
        ]
    )
    cp_id = (await db.get_chain_product_map(chain_id))["P686"]
    return cp_id, store_id


def _price(cp_id: int, store_id: int, regular: str, price_date=None, **kw) -> Price:
    return Price(
        chain_product_id=cp_id,
        store_id=store_id,
        price_date=price_date or date(2026, 12, 6),
        regular_price=Decimal(regular),
        **kw,
    )


def test_reimport_changed_price_applies_correction(scratch_provision):
    """(a) A corrected price on re-import overwrites the stale value and
    is counted in the rowcount."""
    prov = scratch_provision

    async def _go():
        db = PostgresDatabase(prov.dsn, min_size=1, max_size=2)
        await db.connect()
        try:
            cp_id, store_id = await _setup(db)
            first = await db.add_many_prices([_price(cp_id, store_id, "9.99")])
            # Same key, corrected price: the whole point of the fix.
            second = await db.add_many_prices([_price(cp_id, store_id, "5.55")])
            async with db._get_conn() as conn:
                row = await conn.fetchrow(
                    "SELECT regular_price FROM prices "
                    "WHERE chain_product_id = $1 AND store_id = $2 "
                    "AND price_date = $3",
                    cp_id,
                    store_id,
                    date(2026, 12, 6),
                )
            return first, second, row["regular_price"]
        finally:
            await db.close()

    first, second, stored = _run(_go())
    assert first == 1, "initial import must count the inserted row"
    assert second == 1, "a changed re-import must count the updated row"
    assert stored == Decimal("5.55"), (
        "the corrected price must replace the stale one "
        "(pre-fix DO NOTHING kept 9.99 forever)"
    )


def test_unchanged_reimport_is_noop(scratch_provision):
    """(b) Re-importing identical values is a no-op: rowcount 0, value
    intact, and no new row version (xmin unchanged — no UPDATE fired)."""
    prov = scratch_provision

    async def _go():
        db = PostgresDatabase(prov.dsn, min_size=1, max_size=2)
        await db.connect()
        try:
            cp_id, store_id = await _setup(db)
            await db.add_many_prices([_price(cp_id, store_id, "9.99")])
            async with db._get_conn() as conn:
                xmin_before = await conn.fetchval(
                    "SELECT xmin FROM prices "
                    "WHERE chain_product_id = $1 AND store_id = $2 "
                    "AND price_date = $3",
                    cp_id,
                    store_id,
                    date(2026, 12, 6),
                )
            again = await db.add_many_prices([_price(cp_id, store_id, "9.99")])
            async with db._get_conn() as conn:
                xmin_after = await conn.fetchval(
                    "SELECT xmin FROM prices "
                    "WHERE chain_product_id = $1 AND store_id = $2 "
                    "AND price_date = $3",
                    cp_id,
                    store_id,
                    date(2026, 12, 6),
                )
                row = await conn.fetchrow(
                    "SELECT regular_price FROM prices "
                    "WHERE chain_product_id = $1 AND store_id = $2 "
                    "AND price_date = $3",
                    cp_id,
                    store_id,
                    date(2026, 12, 6),
                )
            return again, xmin_before, xmin_after, row["regular_price"]
        finally:
            await db.close()

    again, xmin_before, xmin_after, stored = _run(_go())
    assert again == 0, "an unchanged re-import must not count in rowcount"
    assert xmin_after == xmin_before, (
        "an unchanged row must not get a new row version (no UPDATE fired)"
    )
    assert stored == Decimal("9.99")


def test_provenance_columns_kept_on_conflict(scratch_provision):
    """(c) Conservative choice: provenance keeps first-import values; a
    corrected re-import updates the price but not source_file/source_row/
    published_date/source_url."""
    prov = scratch_provision

    async def _go():
        db = PostgresDatabase(prov.dsn, min_size=1, max_size=2)
        await db.connect()
        try:
            cp_id, store_id = await _setup(db)
            await db.add_many_prices(
                [
                    _price(
                        cp_id,
                        store_id,
                        "9.99",
                        source_file="file-a.csv",
                        source_row="42",
                        published_date=date(2026, 12, 1),
                        source_url="https://example.com/a",
                    )
                ]
            )
            # Corrected price from a *different* file: price updates,
            # provenance stays at first import.
            await db.add_many_prices(
                [
                    _price(
                        cp_id,
                        store_id,
                        "5.55",
                        source_file="file-b.csv",
                        source_row="77",
                        published_date=date(2026, 12, 5),
                        source_url="https://example.com/b",
                    )
                ]
            )
            async with db._get_conn() as conn:
                row = await conn.fetchrow(
                    "SELECT regular_price, source_file, source_row, "
                    "published_date, source_url FROM prices "
                    "WHERE chain_product_id = $1 AND store_id = $2 "
                    "AND price_date = $3",
                    cp_id,
                    store_id,
                    date(2026, 12, 6),
                )
            return row
        finally:
            await db.close()

    row = _run(_go())
    assert row["regular_price"] == Decimal("5.55")
    assert row["source_file"] == "file-a.csv"
    assert row["source_row"] == "42"
    assert row["published_date"] == date(2026, 12, 1)
    assert row["source_url"] == "https://example.com/a"


def test_mixed_batch_counts_only_changed_rows(scratch_provision):
    """(d) A batch with one unchanged, one changed and one new row counts
    exactly 2 (changed + new), not 3. Each row uses a distinct conflict
    key (within-batch duplicates are a separate case — see
    test_within_batch_duplicates_do_not_raise)."""
    prov = scratch_provision

    async def _go():
        db = PostgresDatabase(prov.dsn, min_size=1, max_size=2)
        await db.connect()
        try:
            cp_id, store_id = await _setup(db)
            # Seed two rows on distinct dates.
            await db.add_many_prices(
                [
                    _price(cp_id, store_id, "9.99", price_date=date(2026, 12, 6)),
                    _price(cp_id, store_id, "1.11", price_date=date(2026, 12, 7)),
                ]
            )
            batch = await db.add_many_prices(
                [
                    # unchanged -> no-op
                    _price(cp_id, store_id, "9.99", price_date=date(2026, 12, 6)),
                    # changed -> counted
                    _price(cp_id, store_id, "8.88", price_date=date(2026, 12, 7)),
                    # new row -> counted
                    _price(cp_id, store_id, "4.44", price_date=date(2026, 12, 8)),
                ]
            )
            return batch
        finally:
            await db.close()

    batch = _run(_go())
    assert batch == 2, f"expected exactly the changed + new rows, got {batch}"


def test_within_batch_duplicates_do_not_raise(scratch_provision):
    """Real archives (deichmann, europa92) carry duplicate conflict keys
    within one batch. The old bare DO NOTHING tolerated that; DO UPDATE
    raises CardinalityViolationError unless the batch is deduped first.
    First row per key wins — reproducing the old DO NOTHING semantics
    (europa92's anchored-row-wins expectation depends on it)."""
    prov = scratch_provision

    async def _go():
        db = PostgresDatabase(prov.dsn, min_size=1, max_size=2)
        await db.connect()
        try:
            cp_id, store_id = await _setup(db)
            # Same conflict key twice in ONE batch, different prices.
            n = await db.add_many_prices(
                [
                    _price(cp_id, store_id, "9.99"),
                    _price(cp_id, store_id, "5.55"),
                ]
            )
            async with db._get_conn() as conn:
                row = await conn.fetchrow(
                    "SELECT regular_price FROM prices "
                    "WHERE chain_product_id = $1 AND store_id = $2 "
                    "AND price_date = $3",
                    cp_id,
                    store_id,
                    date(2026, 12, 6),
                )
            return n, row["regular_price"]
        finally:
            await db.close()

    n, stored = _run(_go())
    assert n == 1, f"deduped batch must count one row, got {n}"
    assert stored == Decimal("9.99"), "first row per conflict key must win"


def _run(coro):
    """Run a coroutine to completion in a fresh event loop."""
    return asyncio.run(coro)