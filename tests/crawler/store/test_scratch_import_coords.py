"""Issue #93 proof: the crawler's stores.csv output ingests into the store
model WITH coordinates when the source publishes them and NULL when it does
not — never a fabricated value — against a scratch DB only.

Uses tests/_db_provision.py (per-call unique role + database, #193 pattern);
the live cjena DB is never touched. Skips with a visible reason when no local
postgres is reachable; set CJENA_REQUIRE_DB=1 on the rig to fail closed.

The ingestion path proven end to end:

1. A stores.csv in the NEW crawler format (lat/lon columns present, values
   for one store, empty cells for another) -> DB rows carry the coordinates
   as floats and a generated earth_point; the empty-cell store stays NULL.
2. A stores.csv in the OLD archive format (no lat/lon columns at all, the
   2026-12-06 shape) -> DB rows have NULL lat/lon. Absence is not faked.
3. Re-importing the no-coordinate file over the chain with coordinates does
   not erase them (the importer's COALESCE), so a later crawl without coords
   cannot regress an earlier one that had them.
"""

from __future__ import annotations

import asyncio
import importlib
import tempfile
from pathlib import Path

import asyncpg
import pytest

from service.db.psql import PostgresDatabase

from tests._db_provision import (
    deprovision,
    provision_scratch,
    require_local_postgres,
    _pg,
)

# "import" is a keyword, so the module can't be imported with a statement.
importer = importlib.import_module("service.db.import")

NEW_FORMAT = (
    "store_id,type,address,city,zipcode,lat,lon\n"
    "S1,supermarket,Testna 1,Zagreb,10000,45.815399,15.966595\n"
    "S2,supermarket,Testna 2,Split,21000,,\n"
)
OLD_FORMAT = (
    "store_id,type,address,city,zipcode\nS1,supermarket,Testna 1,Zagreb,10000\n"
)


@pytest.fixture(scope="module")
def scratch():
    require_local_postgres()
    provision = provision_scratch(with_schema=True)
    # The schema tables are owned by the postgres superuser; the private
    # role needs DML rights and sequence usage to run the importer.
    _pg(
        f"GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES "
        f"IN SCHEMA public TO {provision.role}",
        database=provision.database,
    )
    _pg(
        f"GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO {provision.role}",
        database=provision.database,
    )
    try:
        yield provision
    finally:
        deprovision(provision)


def _run_import(dsn: str, chain_code: str, stores_csv: str) -> None:
    """Run the real importer's process_stores against the scratch DB."""
    from service.db.models import Chain

    async def go():
        db = PostgresDatabase(dsn, min_size=1, max_size=2)
        await db.connect()
        # process_stores reads the module-global `db`; point it at scratch.
        # (setattr/getattr: `importer` is a ModuleType, so ty cannot see the
        # attribute statically — same indirection tests/test_freshness_import.py
        # uses via monkeypatch.setattr.)
        original = getattr(importer, "db", None)
        setattr(importer, "db", db)
        try:
            chain_id = await db.add_chain(Chain(code=chain_code))
            with tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "stores.csv"
                path.write_text(stores_csv, encoding="utf-8")
                await importer.process_stores(path, chain_id)
        finally:
            setattr(importer, "db", original)
            await db.close()

    asyncio.run(go())


def _fetch_stores(dsn: str, chain_code: str) -> list[dict]:
    async def go():
        conn = await asyncpg.connect(dsn)
        try:
            rows = await conn.fetch(
                """
                SELECT s.code, s.lat, s.lon,
                       (s.earth_point IS NOT NULL) AS has_point
                FROM stores s JOIN chains c ON c.id = s.chain_id
                WHERE c.code = $1
                ORDER BY s.code
                """,
                chain_code,
            )
            return [dict(r) for r in rows]
        finally:
            await conn.close()

    return asyncio.run(go())


def test_import_stores_with_and_without_coordinates(scratch):
    dsn = scratch.dsn

    # 1. New crawler format: coordinates present for S1, empty for S2.
    _run_import(dsn, "coords93new", NEW_FORMAT)
    rows = _fetch_stores(dsn, "coords93new")
    assert [r["code"] for r in rows] == ["S1", "S2"]
    assert rows[0]["lat"] == pytest.approx(45.815399)
    assert rows[0]["lon"] == pytest.approx(15.966595)
    assert rows[0]["has_point"] is True  # usable by the radius ranking
    # Empty cells stay NULL: absence is never filled with a guess.
    assert rows[1]["lat"] is None
    assert rows[1]["lon"] is None
    assert rows[1]["has_point"] is False

    # 2. Old archive format: no lat/lon columns at all -> NULL, not faked.
    _run_import(dsn, "coords93old", OLD_FORMAT)
    rows = _fetch_stores(dsn, "coords93old")
    assert rows[0]["lat"] is None
    assert rows[0]["lon"] is None
    assert rows[0]["has_point"] is False

    # 3. A later crawl without coordinates must not erase earlier ones.
    _run_import(dsn, "coords93new", OLD_FORMAT)
    rows = _fetch_stores(dsn, "coords93new")
    assert rows[0]["lat"] == pytest.approx(45.815399)
    assert rows[0]["lon"] == pytest.approx(15.966595)
