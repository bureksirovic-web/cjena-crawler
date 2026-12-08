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

CI (issue #41): .github/workflows/ci.yml provisions a postgres service
container, loads service/db/psql.sql, creates the cjena_ro/cjena_rw/
cjena_reg roles and the /etc/cjena/*.cred files, and sets the
CJENA_REQUIRE_*_DB=1 flags — so the DB-backed tests RUN in CI. The
fail-closed guard at the bottom of this file is the backstop: if any
DB-availability skip still happens while a require flag is set, the whole
session FAILS (non-zero exit, banner listing the skipped nodeids). Green
in CI therefore means the database-backed group actually ran, never that
it silently skipped.
"""

from __future__ import annotations

import asyncio
import os
import shutil
import subprocess
import tempfile

import pytest
from _pytest.reports import TestReport

# ---------------------------------------------------------------------------
# Issue #105 guard: PRIVATE per-run temp dir (mirror of cjena-hr#87 / PR #616,
# which fixed the identical exposure there).
#
# Concurrent pytest runs (two lanes, or CI + local) share one TMPDIR and
# clobber each other's tmp_path: false failures AND false greens from another
# run's leftover state. This hook gives every run a uniquely-named private
# basetemp. Idempotent: it sets basetemp only when nothing else already did,
# so an explicit --basetemp — or a future repo-root conftest.py guard — is
# always respected (whichever setter runs first wins, the other is a no-op).
# The dir THIS file created is removed at session end (pytest_sessionfinish
# cleanup below); a SIGKILLed run leaves its uniquely-named residue behind,
# which cannot be another run's state.
# ---------------------------------------------------------------------------

_PRIVATE_BASETEMP_ATTR = "_cjena_crawler_conftest_private_basetemp"


def pytest_configure(config):
    """Give this pytest run a private temp dir unless one was already set."""
    if config.option.basetemp is None:
        config.option.basetemp = tempfile.mkdtemp(prefix="cjena-crawler-pytest-")
        setattr(config, _PRIVATE_BASETEMP_ATTR, config.option.basetemp)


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


# --- Fail-closed skip guard (issue #41) -------------------------------------
#
# The per-fixture guards above already turn "DB expected but missing" into
# a pytest.fail when the matching CJENA_REQUIRE_*_DB=1 flag is set. This
# session-level guard is the backstop for DB-availability skips raised
# ANYWHERE else in the suite (e.g. tests/test_codex_fixes.py,
# tests/test_add_ean_112.py, tests/test_fold_visibility.py,
# tests/test_search_*.py probe their own DSNs): if a require flag is set
# and such a skip still happened, the session exits NON-ZERO with a banner
# listing every skipped nodeid. CI cannot go green by silently skipping
# (R6). Data-dependent skips ("slug not in the test DB", "no products in
# seed DB", ...) are NOT availability skips and stay tolerated — they are
# the tests' designed behaviour when the DB exists but is sparser than the
# assertion needs.
_DB_AVAILABILITY_SKIP_MARKERS = (
    "no cjena_api_test DSN available",
    "no registration test DB available",
    "no cjena_rw DSN available",
    "no local postgres reachable via sudo",
    "live cjena DB unreachable",
    "cannot derive a live-DB DSN",
)
_REQUIRE_DB_FLAGS = (
    "CJENA_REQUIRE_V2_DB",
    "CJENA_REQUIRE_REG_DB",
    "CJENA_REQUIRE_DB",
    "CJENA_CODEXFIX_REQUIRE_DB",
)
_db_availability_skips: list[str] = []


def pytest_runtest_logreport(report: TestReport) -> None:
    if not report.skipped:
        return
    reason = getattr(report.longrepr, "reason", None) or str(report.longrepr)
    if any(marker in reason for marker in _DB_AVAILABILITY_SKIP_MARKERS):
        _db_availability_skips.append(f"{report.nodeid} :: {reason}")


def pytest_sessionfinish(
    session: pytest.Session, exitstatus: int | pytest.ExitCode
) -> None:
    # Issue #105 guard cleanup: remove the private basetemp THIS file created.
    # An explicit --basetemp, or one set by a repo-root conftest.py, belongs
    # to its setter and is left alone (that setter removes its own). Placed
    # before the early returns below so cleanup runs even on failed runs.
    private = getattr(session.config, _PRIVATE_BASETEMP_ATTR, None)
    if private:
        shutil.rmtree(private, ignore_errors=True)
    if exitstatus != pytest.ExitCode.OK:
        return
    if not any(os.environ.get(flag) == "1" for flag in _REQUIRE_DB_FLAGS):
        return
    if not _db_availability_skips:
        return
    banner = "\n".join(_db_availability_skips)
    print(
        "\n"
        "=" * 72 + "\nDB EXPECTED BUT MISSING — failing the session instead of "
        "passing by skip (R6 / issue #41).\nA CJENA_REQUIRE_*_DB flag is "
        "set, yet these DB-availability skips happened:\n"
        + banner
        + "\nFix the provisioning (CI service container, DSN env, cred "
        "file) or unset the require flag deliberately.\n" + "=" * 72,
        flush=True,
    )
    session.exitstatus = pytest.ExitCode.TESTS_FAILED
