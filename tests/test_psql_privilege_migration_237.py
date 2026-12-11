"""Regression coverage for PR #237 (issue #180 S2, Luna VERDICT: FIX).

``PostgresDatabase.create_tables()`` runs the #180 projection migration check
(``to_regclass('cjena.current_store_prices')`` -> apply
``migrations/2026-12-10_current_store_prices.sql``) AFTER the schema DDL. When
PostgreSQL refuses that DDL for privilege reasons (the importer role ``cjena_rw``
is not the schema owner, issue #58) the handler verified the base schema and
then **returned early — skipping the migration check**. On an existing database
whose role lacks DDL rights the ``cjena.current_store_prices`` projection was
never created, and the current-offers readers failed.

The fix runs the migration check on the privilege-refused path too (the early
return now happens only after the check). These tests mock ``_get_conn`` with a
fake connection that raises ``InsufficientPrivilegeError`` on the psql.sql DDL,
mirroring the pattern in ``tests/test_search_recall_226.py``.
"""

from __future__ import annotations

import asyncio
import contextlib

import asyncpg
import pytest

from service.db import schema_ready
from service.db.psql import PostgresDatabase


class _FakeConn:
    """Fake asyncpg connection for a role that cannot run the base DDL.

    * ``execute`` refuses the psql.sql bootstrap (contains
      ``CREATE TABLE IF NOT EXISTS users``) with ``InsufficientPrivilegeError``,
      exactly as PostgreSQL answers ``cjena_rw``; every other execute (the
      projection migration) succeeds and is recorded.
    * ``fetch`` answers the read-only ``schema_ready`` verification queries.
      ``missing_items`` simulates a base schema that is NOT current.
    * ``fetchval`` answers the ``to_regclass`` probe with ``projection_present``.
    """

    def __init__(
        self,
        projection_present: bool,
        missing_items: list[str] | None = None,
        ddl_allowed: bool = False,
    ):
        self.projection_present = projection_present
        self.missing_items = missing_items or []
        self.ddl_allowed = ddl_allowed
        self.executed: list[str] = []
        self.verified = False

    async def execute(self, sql, *args):
        self.executed.append(sql)
        if "CREATE TABLE IF NOT EXISTS users" in sql and not self.ddl_allowed:
            # psql.sql bootstrap DDL — refused for the non-owner role (#58).
            raise asyncpg.exceptions.InsufficientPrivilegeError(
                "permission denied for schema public"
            )
        return "OK"

    async def fetch(self, sql, *params):
        # schema_ready.assert_schema_current: the read-only probes. The
        # proconfig probe (missing_function_proconfig) always comes back
        # clean; the object probe (MISSING_SQL) reports ``missing_items``.
        if "proconfig" in sql:
            return []
        self.verified = True
        return [{"missing": item} for item in self.missing_items]

    async def fetchval(self, sql, *params):
        if "to_regclass('cjena.current_store_prices')" in sql:
            return "oid" if self.projection_present else None
        return None


def _fake_db(monkeypatch, conn):
    db = PostgresDatabase("postgresql://unused.invalid/x")

    @contextlib.asynccontextmanager
    async def _fake_conn():
        yield conn

    monkeypatch.setattr(db, "_get_conn", _fake_conn)
    return db


def _migration_calls(conn):
    return [s for s in conn.executed if "cjena.current_store_prices" in s]


def test_privilege_refused_path_applies_missing_projection(monkeypatch):
    """THE #237 FINDING: existing DB without the projection, DDL refused.

    The migration must still be applied on the privilege-refused path — the
    early return used to skip it, leaving readers querying a missing table.
    """
    conn = _FakeConn(projection_present=False)
    asyncio.run(_fake_db(monkeypatch, conn).create_tables())

    # The read-only verification still ran first (fail-loud gate intact)...
    assert conn.verified
    # ...and the projection migration was applied despite the refusal.
    migration = _migration_calls(conn)
    assert migration, "projection migration never executed on privilege path"
    assert "CREATE TABLE IF NOT EXISTS cjena.current_store_prices" in migration[0]
    assert "CREATE OR REPLACE TRIGGER current_store_prices_insert" in migration[0]


def test_privilege_refused_path_skips_migration_when_projection_present(monkeypatch):
    """Idempotence: projection already there -> check runs, no migration."""
    conn = _FakeConn(projection_present=True)
    asyncio.run(_fake_db(monkeypatch, conn).create_tables())

    assert conn.verified
    assert _migration_calls(conn) == []


def test_privilege_refused_path_still_fails_loud_on_stale_schema(monkeypatch):
    """The #58 fail-loud behaviour is unchanged: a not-current base schema
    re-raises SchemaNotCurrent and the migration is NOT attempted."""
    conn = _FakeConn(projection_present=False, missing_items=["table:product_info"])
    db = _fake_db(monkeypatch, conn)

    with pytest.raises(schema_ready.SchemaNotCurrent):
        asyncio.run(db.create_tables())

    assert conn.verified
    assert _migration_calls(conn) == []


def test_happy_path_migration_check_unchanged(monkeypatch):
    """DDL allowed: migration applied when absent, skipped when present.
    Guards the happy path against accidental behaviour change."""
    absent = _FakeConn(projection_present=False, ddl_allowed=True)
    asyncio.run(_fake_db(monkeypatch, absent).create_tables())
    assert absent.verified is False  # happy path never calls the verifier
    assert _migration_calls(absent)

    present = _FakeConn(projection_present=True, ddl_allowed=True)
    asyncio.run(_fake_db(monkeypatch, present).create_tables())
    assert _migration_calls(present) == []
