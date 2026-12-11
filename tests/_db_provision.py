"""Concurrency-safe scratch-DB provisioning (issue #193 fix).

OLD pattern (the race this module replaces): a CLUSTER-GLOBAL role
(``cjena_rw`` / ``cjena_reg``) whose password is random PER PROCESS, with
every ``provision_scratch()`` call running ``ALTER ROLE <global> PASSWORD
<random>``. Two pytest processes running concurrently (the normal case for
parallel lanes) overwrite each other's password mid-run: connections
established before the other process's ALTER keep the old password, so
failures are unattributed and passes may be false. Measured: 10 of 20
concurrent process-runs failed under the old pattern
(evidence/test-db-provision-193/old_code_concurrent_summary.txt), and the
ALTER race is demonstrated deterministically by
evidence/test-db-provision-193/race_demo_shared_role.sh.

NEW pattern (this module): per-run role names. ``provision_scratch()``
CREATEs a role whose name is unique to this call — ``cjena_scratch_<pid>_
<random>`` — with its own random password, grants only on that role, and
handes back a DSN that only this process knows. No shared object is ever
ALTERed, so concurrent processes are immune by construction. Scratch
database names are unique per call for the same reason (the old fixed
``cjena_*_test`` names raced on createdb too —
evidence/test-db-provision-193/old_code_concurrent_failure_sample.txt).

Cleanup is best-effort: ``deprovision()`` drops the scratch database and
the role; because names are unique, a leftover (crashed process) is
harmless and can be reaped later with ``reap_stale_scratch_roles()``.

Passwords exist only in this process's memory and the returned DSN —
never written to a file, never quoted in an assertion message. The
password is validated to be lowercase hex before it is inlined into DDL,
so the f-string interpolation is safe by construction.

DB availability gate (same pattern as tests/conftest.py and
tests/test_codex_fixes.py): provisioning needs a local postgres reachable
via ``sudo -u postgres``. On CI runners without postgres the tests SKIP
with a visible count; set CJENA_REQUIRE_DB=1 on the rig to fail closed
instead of skipping (R6: skip counts must be visible, never silent).

CI mode (issue #41): when ``CJENA_CI_DSN`` is set, provisioning talks to
that server over TCP with ``psql`` (the GitHub Actions postgres service
container) instead of ``sudo -u postgres`` on a unix socket. The rig path
is unchanged when the variable is unset. With CI mode active, the
availability gate above is satisfied by the service container, so the
DB-backed provisioning tests RUN in CI instead of skipping; combined with
CJENA_REQUIRE_DB=1 / CJENA_CODEXFIX_REQUIRE_DB=1 a broken service turns
the session red instead of green-by-skip (fail-closed, R6).
"""

from __future__ import annotations

import os
import re
import secrets
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import pytest

# Cluster-global roles that must NEVER be altered by this module (#193):
# other lanes, scripts/backfill_freshness.py and the live deployment own
# them. Pinned by tests/test_db_provision_193.py.
FORBIDDEN_ALTER_TARGETS = ("cjena_rw", "cjena_ro", "cjena_reg")

_PASSWORD_RE = re.compile(r"^[0-9a-f]{32}$")
_ROLE_PREFIX = "cjena_scratch"


def ci_admin_dsn() -> str | None:
    """Superuser DSN for the CI postgres service container (issue #41).

    Set ``CJENA_CI_DSN`` (e.g. ``postgresql://postgres:postgres@localhost:
    5432/postgres``) and provisioning talks to that server over TCP with
    ``psql`` instead of ``sudo -u postgres``. Unset => rig behaviour,
    unchanged.
    """
    dsn = os.environ.get("CJENA_CI_DSN", "").strip()
    return dsn or None


def _dsn_for_db(dsn: str, database: str) -> str:
    """The same DSN with its database component replaced by ``database``."""
    parts = urlsplit(dsn)
    return urlunsplit(parts._replace(path=f"/{database}"))


@dataclass
class ScratchProvision:
    """A freshly provisioned scratch database + its private role.

    ``password`` and ``dsn`` carry the per-run secret; keep them out of
    logs and assertion messages (repr is redacted for that reason).
    """

    dsn: str
    role: str
    database: str
    password: str = field(repr=False)

    def __repr__(self) -> str:
        return (
            f"ScratchProvision(role={self.role!r}, "
            f"database={self.database!r}, dsn=<redacted-password>)"
        )


def local_postgres_available() -> bool:
    """True when a postgres is reachable: the CI service container
    (CJENA_CI_DSN, over TCP) or a local one via sudo -u postgres (rig)."""
    admin = ci_admin_dsn()
    if admin is not None:
        try:
            r = subprocess.run(
                ["psql", admin, "-tAc", "SELECT 1"],
                capture_output=True,
                text=True,
                timeout=15,
            )
        except (OSError, subprocess.TimeoutExpired):
            return False
        return r.returncode == 0 and r.stdout.strip() == "1"
    try:
        r = subprocess.run(
            ["sudo", "-n", "-u", "postgres", "psql", "-tAc", "SELECT 1"],
            capture_output=True,
            text=True,
            timeout=15,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return r.returncode == 0 and r.stdout.strip() == "1"


def require_local_postgres() -> None:
    """Skip (visible) when postgres is unreachable; fail closed when
    CJENA_REQUIRE_DB=1 (rig mode, R6 skip-visibility)."""
    if local_postgres_available():
        return
    if os.environ.get("CJENA_REQUIRE_DB") == "1":
        pytest.fail(
            "postgres is not reachable via sudo -u postgres — scratch "
            "provisioning needs a local postgres; refusing to pass by "
            "skipping (R6)"
        )
    pytest.skip(
        "no local postgres reachable via sudo (set CJENA_REQUIRE_DB=1 to fail closed)"
    )


def _pg(sql: str, *, database: str | None = None) -> str:
    """Run SQL as the provisioning superuser; return stdout.

    CI mode (CJENA_CI_DSN): psql over TCP. Rig mode: sudo -u postgres psql.
    """
    admin = ci_admin_dsn()
    if admin is not None:
        cmd = [
            "psql",
            _dsn_for_db(admin, database) if database else admin,
            "-v",
            "ON_ERROR_STOP=1",
            "-tAc",
            sql,
        ]
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
        if r.returncode != 0:
            pytest.fail(f"psql failed: {r.stderr.strip()}")
        return r.stdout
    cmd = [
        "sudo",
        "-n",
        "-u",
        "postgres",
        "psql",
        "-v",
        "ON_ERROR_STOP=1",
        "-tAc",
        sql,
    ]
    if database:
        cmd[7:7] = ["-d", database]
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
    if r.returncode != 0:
        pytest.fail(f"postgres psql failed: {r.stderr.strip()}")
    return r.stdout


def load_current_store_prices(database: str) -> None:
    migration = (
        Path(__file__).resolve().parents[1]
        / "service/db/migrations/2026-12-10_current_store_prices.sql"
    )
    _pg(migration.read_text(), database=database)


def reload_cjena_schema(provision: ScratchProvision) -> None:
    """Apply service/db/cjena_schema.sql, then restore the #180 projection.

    cjena_schema.sql starts with ``DROP SCHEMA IF EXISTS cjena CASCADE``,
    which wipes ``cjena.current_store_prices`` (and its maintenance
    triggers) that ``provision_scratch(with_schema=True)`` created, plus
    the schema/table ACLs the private role was granted. Re-apply the
    projection migration and re-grant the role so the fixture's later
    price inserts fire the triggers without permission errors.
    """
    schema = Path(__file__).resolve().parents[1] / "service/db/cjena_schema.sql"
    _pg(schema.read_text(), database=provision.database)
    load_current_store_prices(provision.database)
    _pg(
        f"GRANT USAGE ON SCHEMA cjena TO {provision.role};"
        f"GRANT SELECT, INSERT, UPDATE, DELETE "
        f"ON cjena.current_store_prices TO {provision.role}",
        database=provision.database,
    )


def _new_password() -> str:
    pw = secrets.token_hex(16)
    assert _PASSWORD_RE.match(pw), "password must be lowercase hex (DDL-safe)"
    return pw


def _new_name(prefix: str) -> str:
    # Unique per process AND per call: pid alone collides across threads
    # and reruns of the same pid; the random suffix makes every name
    # distinct, which is what makes the pattern race-free by construction.
    return f"{prefix}_{os.getpid()}_{secrets.token_hex(4)}"


def provision_scratch(
    *,
    database: str | None = None,
    with_schema: bool = False,
) -> ScratchProvision:
    """Create a private scratch database + a private LOGIN role for it.

    The role name is unique to this call (``cjena_scratch_<pid>_<random>``)
    and carries its own random password; NO cluster-global role is ever
    ALTERed, so concurrent provisioners cannot invalidate each other's DSNs
    (#193). ``database`` may name the scratch DB explicitly, but the caller
    owns uniqueness in that case; by default a per-call unique name is
    generated. ``with_schema=True`` applies service/db/psql.sql (upstream
    schema) to the scratch DB first.

    Returns a ScratchProvision whose dsn connects as the private role.
    Clean up with :func:`deprovision` (best-effort).
    """
    require_local_postgres()
    db = database if database is not None else _new_name("cjena_scratchdb")
    role = _new_name(_ROLE_PREFIX)
    pw = _new_password()

    _pg(f"DROP DATABASE IF EXISTS {db}")
    admin = ci_admin_dsn()
    if admin is not None:
        # CI mode: CREATE DATABASE over TCP against the service container's
        # maintenance database (always present, unlike a scratch DB name).
        _pg(f"CREATE DATABASE {db}", database="postgres")
    else:
        r = subprocess.run(
            ["sudo", "-n", "-u", "postgres", "createdb", db],
            capture_output=True,
            text=True,
            timeout=30,
        )
        if r.returncode != 0:
            pytest.fail(f"createdb {db} failed: {r.stderr.strip()}")

    if with_schema:
        schema_sql = Path(__file__).resolve().parents[1] / "service" / "db" / "psql.sql"
        cmd = (
            ["psql", _dsn_for_db(admin, db)]
            if admin is not None
            else ["sudo", "-n", "-u", "postgres", "psql", "-d", db]
        )
        s = subprocess.run(
            cmd,
            input=schema_sql.read_text(),
            capture_output=True,
            text=True,
            timeout=120,
        )
        errors = [ln for ln in s.stderr.splitlines() if ln.startswith("ERROR:")]
        # psql.sql has one documented quirk on FRESH databases (same
        # tolerance as tests/test_codex_fixes.py): the untyped 'unaccent'
        # literal cannot be resolved during IMMUTABLE inlining.
        tolerated = "function unaccent(unknown, text) does not exist"
        unexpected = [ln for ln in errors if tolerated not in ln]
        if unexpected:
            pytest.fail(f"psql.sql failed with unexpected errors: {unexpected}")
        load_current_store_prices(db)

    # CREATE the private role with its own password. Single statement, no
    # ALTER: nothing shared is touched (#193).
    _pg(
        f"CREATE ROLE {role} LOGIN PASSWORD '{pw}' NOSUPERUSER NOCREATEDB "
        f"NOCREATEROLE NOBYPASSRLS"
    )
    _pg(f"GRANT CONNECT ON DATABASE {db} TO {role}", database=db)
    # PG >= 15 no longer grants CREATE on schema public to PUBLIC; the
    # private role needs it to build its own tables in the scratch DB.
    _pg(f"GRANT CREATE ON SCHEMA public TO {role}", database=db)

    if with_schema:
        _pg(
            f"GRANT USAGE ON SCHEMA cjena TO {role};"
            f"GRANT SELECT, INSERT, UPDATE, DELETE ON cjena.current_store_prices TO {role}",
            database=db,
        )

    if admin is not None:
        # CI mode: the private role's DSN points at the service container's
        # host/port, not the rig's unix-socket-local 127.0.0.1 default.
        parts = urlsplit(admin)
        host = parts.hostname or "localhost"
        port = parts.port or 5432
        dsn = f"postgresql://{role}:{pw}@{host}:{port}/{db}"
    else:
        dsn = f"postgresql://{role}:{pw}@127.0.0.1:5432/{db}"

    return ScratchProvision(
        dsn=dsn,
        role=role,
        database=db,
        password=pw,
    )


def deprovision(provision: ScratchProvision) -> None:
    """Best-effort cleanup: drop the scratch database and the private role.

    Failures are swallowed on purpose — names are per-call unique, so a
    leftover costs nothing and ``reap_stale_scratch_roles()`` can clean it
    up later. Never fails a test that already passed (measured 2026-12-07:
    a 30 s dropdb TimeoutExpired under concurrent load made cleanup itself
    the failure; best-effort means best-effort, timeouts included).
    """
    admin = ci_admin_dsn()
    if admin is not None:
        cmds = [
            [
                "psql",
                admin,
                "-v",
                "ON_ERROR_STOP=1",
                "-tAc",
                f"DROP DATABASE IF EXISTS {provision.database}",
            ],
            [
                "psql",
                admin,
                "-v",
                "ON_ERROR_STOP=1",
                "-tAc",
                f"DROP ROLE IF EXISTS {provision.role}",
            ],
        ]
    else:
        cmds = [
            [
                "sudo",
                "-n",
                "-u",
                "postgres",
                "dropdb",
                "--if-exists",
                provision.database,
            ],
            [
                "sudo",
                "-n",
                "-u",
                "postgres",
                "psql",
                "-v",
                "ON_ERROR_STOP=1",
                "-tAc",
                f"DROP ROLE IF EXISTS {provision.role}",
            ],
        ]
    for cmd in cmds:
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


def reap_stale_scratch_roles() -> int:
    """Drop scratch roles whose scratch database is already gone.

    The per-call unique naming scheme makes crash leftovers harmless; this
    just reaps them (a role ``cjena_scratch_<pid>_<hex>`` is stale when
    ``cjena_scratchdb_<pid>_<hex>`` no longer exists). Returns the number
    of roles dropped. Best-effort, never raises.
    """
    try:
        roles = _pg(
            "SELECT rolname FROM pg_roles WHERE rolname LIKE 'cjena_scratch_%'"
        ).split()
        dbs = set(
            _pg(
                "SELECT datname FROM pg_database WHERE datname LIKE 'cjena_scratchdb_%'"
            ).split()
        )
    except Exception:  # best-effort reaper: never raise into a test
        return 0
    dropped = 0
    for role in roles:
        parts = role.split("_")
        if len(parts) != 4:
            continue
        db = "cjena_scratchdb_" + "_".join(parts[2:])
        if db in dbs:
            continue
        admin = ci_admin_dsn()
        drop_cmd = (
            [
                "psql",
                admin,
                "-v",
                "ON_ERROR_STOP=1",
                "-tAc",
                f"DROP ROLE IF EXISTS {role}",
            ]
            if admin is not None
            else [
                "sudo",
                "-n",
                "-u",
                "postgres",
                "psql",
                "-tAc",
                f"DROP ROLE IF EXISTS {role}",
            ]
        )
        try:
            r = subprocess.run(
                drop_cmd,
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            continue
        if r.returncode == 0:
            dropped += 1
    return dropped
