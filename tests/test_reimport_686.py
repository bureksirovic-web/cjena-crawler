"""cjena-hr#686: the #31 re-import no-op fix on ``prices``.

Defect: ``add_many_prices`` used a bare ``ON CONFLICT DO NOTHING`` on the
prices INSERT, so a corrected re-import was silently dropped —
rollback-by-reimport was a no-op (upstream senko/cijene-api#31; the verified
patch is ``upstream-bug/fix-31-reimport-noop.patch``, the #43 precedent at
``add_many_chain_products``).

The fix (service/db/psql.py):
  * guarded ``ON CONFLICT (chain_product_id, store_id, price_date) DO UPDATE
    SET <the 8 mutable cols> WHERE <prices cols> IS DISTINCT FROM
    <excluded cols>`` — a correction lands, an unchanged row is a zero-row
    no-op (not counted in the rowcount);
  * first-wins dedupe of the input batch on the conflict key, so two rows of
    ONE statement cannot hit the same row twice (review-60 S2: DO UPDATE
    errors "cannot affect row a second time" on intra-statement duplicates,
    which the old bare DO NOTHING silently tolerated). First-wins keeps the
    old DO NOTHING winner semantics exactly.

Coverage (scratch DB only — the live cjena DB is never touched):
  (a) a corrected re-import lands: the row updates, rowcount counts it;
  (b) an unchanged re-import is a 0-row no-op: rowcount 0, row untouched
      (same id, same values);
  (c) intra-statement duplicates do not error: one statement carrying the
      same conflict key twice lands exactly one row, the FIRST value wins
      (the old DO NOTHING winner).

Falsification: without the fix, (a) keeps the stale price and returns
rowcount 0 (the correction is dropped); the dedupe tests pin the first-wins
winner the old DO NOTHING gave (measured: a last-wins variant breaks
tests/crawler/store/test_europa92.py, which pins n_anchor == 32433).

The DB-backed tests use the per-run scratch-DB pattern
(tests/_db_provision.py) and SKIP without a local postgres unless
CJENA_REQUIRE_DB=1 (fail-closed rig mode).
"""

import asyncio
import os
import subprocess
from datetime import date
from decimal import Decimal

from service.db.models import Chain, ChainProduct, Price, Store

D1 = date(2026, 12, 7)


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


def _grant_dml(prov) -> None:
    """The private role needs DML on the tables the superuser created."""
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


async def _fixture(db) -> tuple[int, int]:
    """Create chain + store + product + chain_product; return (cp_id, store_id)."""
    chain_id = await db.add_chain(Chain(code="r686"))
    store_id = await db.add_store(Store(chain_id=chain_id, code="S1"))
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
    return cp_id, store_id


def _price(cp_id: int, store_id: int, regular: str, **kw) -> Price:
    return Price(
        chain_product_id=cp_id,
        store_id=store_id,
        price_date=D1,
        regular_price=Decimal(regular),
        **kw,
    )


def _run(coro):
    return asyncio.run(coro)


def test_corrected_reimport_lands():
    """(a) A re-import with a corrected regular_price must UPDATE the row —
    the old bare ON CONFLICT DO NOTHING dropped it silently."""
    from tests._db_provision import (
        deprovision,
        provision_scratch,
        require_local_postgres,
    )

    require_local_postgres()
    from service.db.psql import PostgresDatabase

    prov = provision_scratch(with_schema=True)
    try:
        _grant_dml(prov)

        async def _go():
            db = PostgresDatabase(prov.dsn, min_size=1, max_size=2)
            await db.connect()
            try:
                cp_id, store_id = await _fixture(db)
                n_first = await db.add_many_prices([_price(cp_id, store_id, "9.99")])
                assert n_first == 1
                # The corrected re-import: same key, different price.
                n_second = await db.add_many_prices([_price(cp_id, store_id, "10.99")])
                async with db._get_conn() as conn:
                    row = await conn.fetchrow("SELECT id, regular_price FROM prices")
                return n_second, dict(row)
            finally:
                await db.close()

        n_second, row = _run(_go())
        # The correction landed: rowcount counts the update, the stored
        # price is the corrected one (was dropped entirely before the fix).
        assert n_second == 1, (
            f"corrected re-import must count 1 updated row, got {n_second}"
        )
        assert row["regular_price"] == Decimal("10.99"), (
            f"corrected price must land, got {row['regular_price']}"
        )
    finally:
        deprovision(prov)


def test_unchanged_reimport_is_a_zero_row_noop():
    """(b) Re-importing identical data must be a no-op: rowcount 0 and the
    row untouched (same id, same values) — the guard, not DO NOTHING, is
    what keeps unchanged rows zero-cost."""
    from tests._db_provision import (
        deprovision,
        provision_scratch,
        require_local_postgres,
    )

    require_local_postgres()
    from service.db.psql import PostgresDatabase

    prov = provision_scratch(with_schema=True)
    try:
        _grant_dml(prov)

        async def _go():
            db = PostgresDatabase(prov.dsn, min_size=1, max_size=2)
            await db.connect()
            try:
                cp_id, store_id = await _fixture(db)
                await db.add_many_prices(
                    [_price(cp_id, store_id, "9.99", special_price=Decimal("7.50"))]
                )
                async with db._get_conn() as conn:
                    before = await conn.fetchrow("SELECT * FROM prices")
                n_reimport = await db.add_many_prices(
                    [_price(cp_id, store_id, "9.99", special_price=Decimal("7.50"))]
                )
                async with db._get_conn() as conn:
                    after = await conn.fetchrow("SELECT * FROM prices")
                return n_reimport, dict(before), dict(after)
            finally:
                await db.close()

        n_reimport, before, after = _run(_go())
        assert n_reimport == 0, (
            f"unchanged re-import must be a 0-row no-op, got {n_reimport}"
        )
        # Same row identity and same values: nothing was rewritten.
        assert before["id"] == after["id"]
        assert before["regular_price"] == after["regular_price"]
        assert before["special_price"] == after["special_price"]
    finally:
        deprovision(prov)


def test_intra_statement_duplicates_do_not_error():
    """(c) One statement carrying the same conflict key twice must not hit
    "cannot affect row a second time" (review-60 S2): the first-wins dedupe
    keeps exactly one row, and the FIRST value wins — the same winner the
    old bare DO NOTHING gave the first row of a duplicate pair (pinned by
    tests/crawler/store/test_europa92.py)."""
    from tests._db_provision import (
        deprovision,
        provision_scratch,
        require_local_postgres,
    )

    require_local_postgres()
    from service.db.psql import PostgresDatabase

    prov = provision_scratch(with_schema=True)
    try:
        _grant_dml(prov)

        async def _go():
            db = PostgresDatabase(prov.dsn, min_size=1, max_size=2)
            await db.connect()
            try:
                cp_id, store_id = await _fixture(db)
                # Two rows, SAME key, in ONE statement. Under DO UPDATE
                # without the dedupe this errors "cannot affect row a
                # second time"; with it the first row wins (old semantics).
                n = await db.add_many_prices(
                    [
                        _price(cp_id, store_id, "9.99"),
                        _price(cp_id, store_id, "10.99"),
                    ]
                )
                async with db._get_conn() as conn:
                    rows = await conn.fetch("SELECT regular_price FROM prices")
                return n, [dict(r) for r in rows]
            finally:
                await db.close()

        n, rows = _run(_go())
        assert len(rows) == 1, f"duplicate keys must collapse to 1 row, got {rows}"
        assert n == 1, f"the single landed row must count once, got {n}"
        assert rows[0]["regular_price"] == Decimal("9.99"), (
            f"first row per key must win (old DO NOTHING semantics), "
            f"got {rows[0]['regular_price']}"
        )
    finally:
        deprovision(prov)


def test_dedupe_winner_is_first_not_last():
    """The dedupe winner is deterministic: the FIRST occurrence per key —
    exactly what the old bare DO NOTHING did (the first row of a duplicate
    pair was inserted, later ones skipped). tests/crawler/store/
    test_europa92.py pins a real importer proof on this winner."""
    from tests._db_provision import (
        deprovision,
        provision_scratch,
        require_local_postgres,
    )

    require_local_postgres()
    from service.db.psql import PostgresDatabase

    prov = provision_scratch(with_schema=True)
    try:
        _grant_dml(prov)

        async def _go():
            db = PostgresDatabase(prov.dsn, min_size=1, max_size=2)
            await db.connect()
            try:
                cp_id, store_id = await _fixture(db)
                n = await db.add_many_prices(
                    [
                        _price(cp_id, store_id, "9.99", source_file="first.csv"),
                        _price(cp_id, store_id, "10.99", source_file="last.csv"),
                    ]
                )
                async with db._get_conn() as conn:
                    row = await conn.fetchrow(
                        "SELECT regular_price, source_file FROM prices"
                    )
                return n, dict(row)
            finally:
                await db.close()

        n, row = _run(_go())
        assert n == 1
        assert row["regular_price"] == Decimal("9.99")
        assert row["source_file"] == "first.csv"
    finally:
        deprovision(prov)
