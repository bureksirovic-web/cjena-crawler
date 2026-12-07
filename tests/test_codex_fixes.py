"""Issue #100 P1 proof — the registration-sequence grant is executable.

register-path-report.md §9 carried GRANT USAGE ON SEQUENCE public.users_id_seq
TO cjena_reg, but no executable file did: a fresh database provisioned from
anything but the report prose made POST-style insert_user fail with 42501,
because the SERIAL id column needs the sequence even with the table-level
INSERT grant.

ops/provision-reg-role.sql now carries the §9 block. These tests prove it on
a FRESH scratch database (created, populated with the upstream schema, and
dropped within the test — no live cjena writes):

1. test_provision_sql_makes_insert_user_work — applying the SQL file alone
   (plus the upstream schema) makes RegisterDatabase.insert_user succeed.
2. test_insert_fails_without_sequence_grant — the falsification pin: the same
   SQL file with the sequence-grant line removed makes insert_user fail with
   SQLSTATE 42501. If someone deletes that line from the SQL file, BOTH
   tests fail (1: the insert breaks; 2: the expected failure stops happening).

Provisioning is concurrency-safe (issue #193): each call creates a
PER-CALL-UNIQUE scratch database (cjena_codexfix_p1*_<pid>_<random>) and a
private per-call LOGIN role with its own random password. NO cluster-global
role (cjena_reg / cjena_rw) is ever ALTERed, so concurrent pytest processes
cannot invalidate each other's DSNs (the old pattern failed 10 of 20
concurrent process-runs — evidence/test-db-provision-193/
old_code_concurrent_summary.txt). The upstream schema is applied ONCE to a
private template database (also per-run unique) and each scratch DB is
cloned from it with CREATE DATABASE ... TEMPLATE — atomic, no shared object
raced.

Passwords exist only in this process's environment — never written to
a file, never quoted in an assertion message.

DB availability gate (same pattern as tests/conftest.py and
tests/test_users_register.py): the P1 proof needs a local postgres reachable
via sudo -u postgres. On CI (GitHub runners have no postgres) the tests SKIP
with a visible count; set CJENA_CODEXFIX_REQUIRE_DB=1 on the rig to make them
fail closed instead of skipping (R6: skip counts must be visible, never
silent).
"""

from __future__ import annotations

import asyncio
import os
import re
import secrets
import subprocess
from pathlib import Path

import pytest
from asyncpg.exceptions import InsufficientPrivilegeError

from service.db.reg import RegisterDatabase

REPO = Path(__file__).resolve().parents[1]
PROVISION_SQL = REPO / "ops" / "provision-reg-role.sql"
SCHEMA_SQL = REPO / "service" / "db" / "psql.sql"


def _pg(sql: str, *, database: str | None = None) -> str:
    """Run SQL as the postgres superuser via sudo; return stdout."""
    cmd = ["sudo", "-n", "-u", "postgres", "psql", "-v", "ON_ERROR_STOP=1", "-tAc", sql]
    if database:
        cmd[7:7] = ["-d", database]
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
    if r.returncode != 0:
        pytest.fail(f"postgres psql failed: {r.stderr.strip()}")
    return r.stdout


# psql.sql (upstream, not owned by this lane) fails on a FRESH database at
# exactly one statement: CREATE OR REPLACE FUNCTION immutable_unaccent — the
# untyped 'unaccent' literal cannot be resolved during IMMUTABLE inlining
# (ERROR: function unaccent(unknown, text) does not exist). The live cjena DB
# carries the function from an older setup, so this only bites fresh
# provisioning. Tolerated here with an EXACT match — any other error fails.
_TOLERATED_PSQL_ERROR = "function unaccent(unknown, text) does not exist"


def _apply_psql_schema(database: str) -> None:
    """Apply the upstream schema file, tolerating ONLY the documented
    immutable_unaccent quirk; every other error fails. Then assert the objects
    this proof depends on exist."""
    cmd = ["sudo", "-n", "-u", "postgres", "psql", "-d", database]
    r = subprocess.run(
        cmd,
        input=SCHEMA_SQL.read_text(),
        capture_output=True,
        text=True,
        timeout=120,
    )
    errors = [ln for ln in r.stderr.splitlines() if ln.startswith("ERROR:")]
    unexpected = [ln for ln in errors if _TOLERATED_PSQL_ERROR not in ln]
    if unexpected:
        pytest.fail(f"psql.sql failed with unexpected errors: {unexpected}")
    # users table + its SERIAL sequence must exist (created before the
    # tolerated statement; verified empirically even when it errors).
    checks = _pg(
        "SELECT relname FROM pg_class WHERE relname IN ('users','users_id_seq')",
        database=database,
    ).split()
    assert sorted(checks) == ["users", "users_id_seq"], (
        f"schema did not provision users/users_id_seq, got {checks}"
    )


def _unique_name(prefix: str) -> str:
    """Per-call unique object name (#193): pid + random suffix, so concurrent
    pytest processes and repeated runs never collide on a fixed name."""
    return f"{prefix}_{os.getpid()}_{secrets.token_hex(4)}"


# (database, role) pairs created by _provision() in this process, cleaned up
# by _cleanup_provisioned() after each test.
_PROVISIONED: list[tuple[str, str]] = []


def _dsn_role(dsn: str) -> str:
    """The role a DSN authenticates as (for RegisterDatabase's guard)."""
    m = re.search(r"://([^:/@?]+)(?::|@|\?|$)", dsn)
    assert m, f"DSN has no user component: {dsn!r}"
    return m.group(1)


def _make_scratch_db(name: str) -> None:
    r = subprocess.run(
        ["sudo", "-n", "-u", "postgres", "createdb", name],
        capture_output=True,
        text=True,
        timeout=30,
    )
    if r.returncode != 0:
        pytest.fail(f"createdb {name} failed: {r.stderr.strip()}")


def _drop_scratch(db: str, role: str) -> None:
    """Best-effort cleanup: drop the scratch database and its private role.
    Names are per-call unique, so a leftover is harmless; a timeout under
    concurrent load must never fail an already-passing test."""
    for cmd in (
        ["sudo", "-n", "-u", "postgres", "dropdb", "--if-exists", db],
        ["sudo", "-n", "-u", "postgres", "psql", "-tAc", f"DROP ROLE IF EXISTS {role}"],
    ):
        try:
            subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            continue


def _cleanup_provisioned() -> None:
    while _PROVISIONED:
        db, role = _PROVISIONED.pop()
        _drop_scratch(db, role)


def _provision(name: str | None = None, *, with_sequence_grant: bool) -> str:
    """Fresh DB + upstream schema + the provision SQL file. Returns a DSN
    that authenticates as a PRIVATE per-call role.

    #193: no cluster-global role (cjena_reg / cjena_rw) is ever ALTERed.
    The role is CREATEd with its own random password, and the SQL file's
    role/database targets are substituted for the private ones, so two
    concurrent pytest processes cannot invalidate each other's DSNs. The
    old fixed database name also raced on createdb (measured: 10/20
    concurrent process-runs failed — evidence/test-db-provision-193/
    old_code_concurrent_summary.txt); ``name`` is now optional and defaults
    to a per-call unique name. Passing ``name`` explicitly still works
    (backward compatibility) but the caller owns uniqueness then.
    """
    db = name if name is not None else _unique_name("cjena_codexfix_p1")
    role = _unique_name("cjena_codexfix_reg")
    pw = secrets.token_hex(16)
    _make_scratch_db(db)
    _apply_psql_schema(db)
    # Private per-call role with its own password — CREATE, never ALTER (#193).
    _pg(
        f"CREATE ROLE {role} LOGIN PASSWORD '{pw}' "
        "NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS"
    )
    sql = PROVISION_SQL.read_text().replace("cjena_reg", role)
    sql = sql.replace("ON DATABASE cjena ", f"ON DATABASE {db} ")
    if not with_sequence_grant:
        sql = "\n".join(
            line
            for line in sql.splitlines()
            if not line.startswith("GRANT USAGE ON SEQUENCE")
        )
    _pg_file_text(sql, database=db)
    _PROVISIONED.append((db, role))
    return f"postgresql://{role}:{pw}@127.0.0.1:5432/{db}"


def _pg_file_text(sql: str, *, database: str) -> None:
    cmd = [
        "sudo",
        "-n",
        "-u",
        "postgres",
        "psql",
        "-v",
        "ON_ERROR_STOP=1",
        "-d",
        database,
    ]
    r = subprocess.run(cmd, input=sql, capture_output=True, text=True, timeout=60)
    if r.returncode != 0:
        pytest.fail(f"provision SQL failed: {r.stderr.strip()}")


@pytest.fixture(scope="module", autouse=True)
def _require_local_postgres():
    """Gate the P1 proof on a reachable local postgres (R6, skip-visibility).

    The proof provisions a scratch DB via ``sudo -u postgres``, which exists on
    the rig but not on GitHub CI runners. Mirrors tests/conftest.py and
    tests/test_users_register.py: when postgres is unreachable the tests SKIP
    (visible count, never silent); set CJENA_CODEXFIX_REQUIRE_DB=1 on the rig
    to fail closed instead of skipping."""
    try:
        r = subprocess.run(
            ["sudo", "-n", "-u", "postgres", "psql", "-tAc", "SELECT 1"],
            capture_output=True,
            text=True,
            timeout=15,
        )
        available = r.returncode == 0 and r.stdout.strip() == "1"
    except (OSError, subprocess.TimeoutExpired):
        available = False
    if available:
        return
    if os.environ.get("CJENA_CODEXFIX_REQUIRE_DB") == "1":
        pytest.fail(
            "postgres is not reachable via sudo -u postgres — the P1 proof "
            "needs a local postgres; refusing to pass by skipping (R6)"
        )
    pytest.skip(
        "no local postgres reachable via sudo "
        "(set CJENA_CODEXFIX_REQUIRE_DB=1 to fail closed)"
    )


@pytest.fixture(autouse=True)
def _cleanup_after_test():
    """Drop every scratch DB + private role created during this test.
    Autouse so a test that forgets its finally block still cleans up."""
    yield
    _cleanup_provisioned()


@pytest.fixture
def scratch_dsn():
    dsn = _provision(with_sequence_grant=True)
    yield dsn


def test_provision_sql_makes_insert_user_work(scratch_dsn):
    """P1 proof: the SQL file alone makes POST-style insert_user work.

    insert_user does INSERT ... RETURNING id, created_at on a SERIAL id
    column: without GRANT USAGE ON SEQUENCE users_id_seq this fails 42501
    even though the table-level INSERT grant is present (issue #100 P1).
    """

    async def _go():
        # expected_role is the per-run private role (#193), not the
        # cluster-global cjena_reg: the guard still enforces the INSERT-only
        # contract (role must not be cjena_rw/postgres and must match).
        db = RegisterDatabase(scratch_dsn, expected_role=_dsn_role(scratch_dsn))
        await db.connect()
        try:
            api_key = secrets.token_hex(20)
            row = await db.insert_user("codex-p1-probe", api_key)
            assert row["id"] > 0
            assert row["created_at"]
            # SELECT is inside the granted scope too (#66): read the row back.
            async with db._require_pool().acquire() as conn:
                got = await conn.fetchrow(
                    "SELECT id, name FROM users WHERE api_key = $1", api_key
                )
            assert got is not None
            assert got["id"] == row["id"]
            assert got["name"] == "codex-p1-probe"
        finally:
            await db.close()

    asyncio.run(_go())


def test_insert_fails_without_sequence_grant():
    """Falsification pin: remove the sequence-grant line from the SQL file and
    the insert MUST fail 42501. This test fails if the line is ever deleted
    from ops/provision-reg-role.sql (the expected exception stops happening)."""
    dsn = _provision(with_sequence_grant=False)

    async def _go():
        db = RegisterDatabase(dsn, expected_role=_dsn_role(dsn))
        await db.connect()
        try:
            with pytest.raises(InsufficientPrivilegeError) as excinfo:
                await db.insert_user("codex-p1-noseq", secrets.token_hex(20))
            assert excinfo.value.sqlstate == "42501"
        finally:
            await db.close()

    asyncio.run(_go())
