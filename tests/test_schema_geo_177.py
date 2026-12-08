"""issue #177 (lane 3): the geo migration + schema-readiness wiring.

Proves:
  (a) service/db/geo_migration_177.sql applies cleanly on top of the
      upstream psql.sql schema;
  (b) it is IDEMPOTENT — applying it twice changes nothing the second time
      (no duplicate constraints, no errors);
  (c) the CHECK constraints enforce the contract's allowed values
      (geo_source in chain|geocoder|town, geo_quality in exact|street|town)
      and permit NULL (existing rows stay NULL, no default);
  (d) schema_ready.REQUIRED_COLUMNS lists the new columns, and a database
      WITHOUT the migration is reported not-current by
      missing_schema_items() (fail loud, never fail silent);
  (e) after the migration, missing_schema_items() is empty for the new
      columns.

DB-backed tests use the per-run scratch-DB pattern (tests/_db_provision.py)
and never touch the live cjena DB. They SKIP without a local postgres
unless CJENA_REQUIRE_DB=1 (fail-closed rig mode, R6).
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import asyncpg
import pytest

from tests._db_provision import (
    deprovision,
    provision_scratch,
    require_local_postgres,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
MIGRATION_SQL = (REPO_ROOT / "service" / "db" / "geo_migration_177.sql").read_text()


def _su(sql: str, database: str) -> str:
    """Run SQL as the provisioning superuser; return stdout."""
    import subprocess

    cmd = ["sudo", "-n", "-u", "postgres", "psql", "-v", "ON_ERROR_STOP=1", "-tAc", sql]
    if database:
        cmd[7:7] = ["-d", database]
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, f"psql failed: {r.stderr.strip()}"
    return r.stdout


@pytest.fixture(scope="module")
def migrated_db():
    """Scratch DB with psql.sql + the geo migration applied once."""
    require_local_postgres()
    prov = provision_scratch(with_schema=True)
    try:
        _su(MIGRATION_SQL, prov.database)
        # The private role needs DML on the tables the superuser created
        # (same grant pattern as tests/test_backfill_provenance.py).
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


async def _fetch_all(dsn: str, sql: str, *args):
    conn = await asyncpg.connect(dsn)
    try:
        return await conn.fetch(sql, *args)
    finally:
        await conn.close()


def test_migration_applies_and_columns_exist(migrated_db):
    rows = asyncio.run(
        _fetch_all(
            migrated_db.dsn,
            """
        SELECT column_name, is_nullable, column_default
        FROM information_schema.columns
        WHERE table_schema = 'public' AND table_name = 'stores'
          AND column_name IN ('geo_source', 'geo_quality', 'county')
        ORDER BY column_name
        """,
        )
    )
    assert [r["column_name"] for r in rows] == ["county", "geo_quality", "geo_source"]
    for r in rows:
        # Nullable, no default (contract: existing rows stay NULL).
        assert r["is_nullable"] == "YES"
        assert r["column_default"] is None


def test_migration_is_idempotent(migrated_db):
    """Applying the migration a second time must succeed and add nothing."""
    _su(MIGRATION_SQL, migrated_db.database)  # second application
    cons = asyncio.run(
        _fetch_all(
            migrated_db.dsn,
            """
        SELECT conname, count(*) OVER () AS n
        FROM pg_constraint
        WHERE conrelid = 'public.stores'::regclass
          AND conname IN ('stores_geo_source_check',
                          'stores_geo_quality_check',
                          'stores_county_check')
        """,
        )
    )
    # Exactly one constraint per name — no duplicates from the re-run.
    assert sorted(r["conname"] for r in cons) == [
        "stores_county_check",
        "stores_geo_quality_check",
        "stores_geo_source_check",
    ]


def test_check_constraints_enforce_contract_values(migrated_db):
    async def _run():
        conn = await asyncpg.connect(migrated_db.dsn)
        try:
            chain_id = await conn.fetchval(
                "INSERT INTO chains (code) VALUES ('geo177chk') "
                "ON CONFLICT (code) DO UPDATE SET code = EXCLUDED.code "
                "RETURNING id"
            )
            # Allowed values pass.
            for src, qual in (
                ("chain", "exact"),
                ("geocoder", "street"),
                ("town", "town"),
            ):
                await conn.execute(
                    "INSERT INTO stores (chain_id, code, geo_source, "
                    "geo_quality) VALUES ($1, $2, $3, $4)",
                    chain_id,
                    f"ok-{src}",
                    src,
                    qual,
                )
            # NULL passes (existing rows stay NULL).
            await conn.execute(
                "INSERT INTO stores (chain_id, code) VALUES ($1, 'null-ok')",
                chain_id,
            )
            # Disallowed values are rejected by the CHECK constraints.
            with pytest.raises(asyncpg.PostgresError):
                await conn.execute(
                    "INSERT INTO stores (chain_id, code, geo_source) "
                    "VALUES ($1, 'bad-src', 'osm')",
                    chain_id,
                )
            with pytest.raises(asyncpg.PostgresError):
                await conn.execute(
                    "INSERT INTO stores (chain_id, code, geo_quality) "
                    "VALUES ($1, 'bad-qual', 'approximate')",
                    chain_id,
                )
            with pytest.raises(asyncpg.PostgresError):
                await conn.execute(
                    "INSERT INTO stores (chain_id, code, county) "
                    "VALUES ($1, 'bad-county', 'Zagreb County')",
                    chain_id,
                )
        finally:
            await conn.close()

    asyncio.run(_run())


def test_schema_ready_lists_the_new_columns():
    from service.db.schema_ready import REQUIRED_COLUMNS

    assert ("stores", "geo_source") in REQUIRED_COLUMNS
    assert ("stores", "geo_quality") in REQUIRED_COLUMNS
    assert ("stores", "county") in REQUIRED_COLUMNS


def test_schema_not_current_without_migration():
    """A DB with psql.sql but WITHOUT the migration must be reported
    not-current: missing_schema_items() names the three columns."""
    require_local_postgres()
    prov = provision_scratch(with_schema=True)
    try:

        async def _run():
            conn = await asyncpg.connect(prov.dsn)
            try:
                from service.db.schema_ready import missing_schema_items

                missing = await missing_schema_items(conn)
                assert "column:stores.geo_source" in missing
                assert "column:stores.geo_quality" in missing
                assert "column:stores.county" in missing
            finally:
                await conn.close()

        asyncio.run(_run())
    finally:
        deprovision(prov)


def test_schema_current_after_migration(migrated_db):
    """After the migration, the readiness check must not report the new
    columns as missing (they are part of the required set)."""

    async def _run():
        conn = await asyncpg.connect(migrated_db.dsn)
        try:
            from service.db.schema_ready import missing_schema_items

            missing = await missing_schema_items(conn)
            geo = [
                m
                for m in missing
                if "geo_source" in m or "geo_quality" in m or "county" in m
            ]
            assert geo == []
        finally:
            await conn.close()

    asyncio.run(_run())
