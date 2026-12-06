"""Shared fixtures for the Cjena.hr v2 public-API tests (fork addition).

These tests run against the SEEDED TEST DATABASE `cjena_api_test` — a scratch
database holding a real slice of the 2026-12-06 crawl (built by
api-v2/setup_test_db.sh + api-v2/import_test_data.sh + api-v2/fold_seed.py in
the job dir). The live `cjena` database is never touched by tests.

DSN resolution (in order):
1. ``CJENA_V2_TEST_DSN`` — a cjena_ro (SELECT-only) DSN for the test DB.
2. otherwise: decrypt /etc/cjena/ro-db-password.cred via sudo systemd-creds
   (rig convenience, same pattern as ops/run-import.sh) and build
   postgresql://cjena_ro:<pw>@127.0.0.1:5432/${TEST_DB:-cjena_api_test}.
3. otherwise: SKIP — unless CJENA_REQUIRE_V2_DB=1, in which case FAIL.
   (R6 lesson from BOARD.md: skip counts must be visible, never silent. The
   proving commands in api-v2-report.md always set CJENA_REQUIRE_V2_DB=1.)
"""

from __future__ import annotations

import asyncio
import os
import subprocess

import pytest


def _resolve_ro_dsn() -> str | None:
    dsn = os.environ.get("CJENA_V2_TEST_DSN")
    if dsn:
        return dsn
    try:
        pw = subprocess.run(
            [
                "sudo",
                "-n",
                "systemd-creds",
                "decrypt",
                "/etc/cjena/ro-db-password.cred",
            ],
            capture_output=True,
            text=True,
            timeout=15,
        )
        if pw.returncode == 0 and pw.stdout.strip():
            db = os.environ.get("TEST_DB", "cjena_api_test")
            return f"postgresql://cjena_ro:{pw.stdout.strip()}@127.0.0.1:5432/{db}"
    except Exception:
        pass
    return None


@pytest.fixture(scope="session")
def v2_dsn() -> str:
    dsn = _resolve_ro_dsn()
    if dsn is None:
        if os.environ.get("CJENA_REQUIRE_V2_DB") == "1":
            pytest.fail(
                "CJENA_V2_TEST_DSN not set and the ro credential could not be "
                "decrypted — refusing to pass by skipping"
            )
        pytest.skip("no cjena_api_test DSN available (set CJENA_V2_TEST_DSN)")
    return dsn


@pytest.fixture(scope="session")
def client(v2_dsn):
    """A TestClient whose v2 pool points at the seeded test DB as cjena_ro."""
    from service.config import settings

    # Patch settings BEFORE service.main (and thus service.routers.v2) is
    # imported: the v2 singleton pool and the rate limiter are built at import
    # time from these fields.
    settings.v2_db_dsn = v2_dsn
    settings.db_dsn = v2_dsn
    settings.skip_create_tables = True
    # Shape tests issue many requests; the threat tests build their own tiny
    # limiter when they need 429s.
    settings.v2_rate_limit_per_min = 100_000

    # Any module imported during collection (e.g. tests/service/db imports
    # service.db.import, whose module level calls settings.get_db()) may have
    # cached pools built from the DEFAULT DSN in the Settings singleton.
    # Reset the caches so get_db()/get_v2_db() rebuild from the patched
    # fields, then rebind the names service.main captured at its import.
    settings._db = None
    settings._v2_db = None

    from fastapi.testclient import TestClient

    import service.main as main

    main.db = settings.get_db()
    main.v2_db = settings.get_v2_db()

    with TestClient(main.app) as c:
        yield c


async def _fetch_rows(dsn: str, sql: str, *args):
    import asyncpg

    conn = await asyncpg.connect(dsn)
    try:
        return [dict(r) for r in await conn.fetch(sql, *args)]
    finally:
        await conn.close()


@pytest.fixture(scope="session")
def dbq(v2_dsn):
    """Run a read-only SQL probe against the test DB and return dict rows."""

    def _q(sql: str, *args):
        return asyncio.run(_fetch_rows(v2_dsn, sql, *args))

    return _q
