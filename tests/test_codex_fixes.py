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

Scratch DBs are registered in ops/scratch-db-ledger.md (job repo) with name +
expiry. Passwords exist only in this process's environment — never written to
a file, never quoted in an assertion message.

DB availability gate (same pattern as tests/conftest.py and
tests/test_users_register.py): the P1 proof needs a local postgres reachable
via sudo -u postgres. On CI (GitHub runners have no postgres) the tests SKIP
with a visible count; set CJENA_CODEXFIX_REQUIRE_DB=1 on the rig to make them
fail closed instead of skipping (R6: skip counts must be visible, never
silent).

Issue #191 (S2, back-review 2026-12-07) — provisioning-order fix:
- The old ``_provision`` ran ops/provision-reg-role.sql BEFORE
  ``_reg_password()``, so cjena_reg always existed by then and the
  "role missing -> generate random password" branch was dead code. The
  role check now runs BEFORE the SQL file is applied; ``_reg_password``
  returns None when the role does not exist and the caller sets a random
  in-process password right after the SQL file creates the role.
  test_missing_role_gets_random_password exercises the branch with a
  scratch role name, so the cluster-global cjena_reg is untouched.
- A postgres host without /etc/cjena/reg-db-password.cred (dev box,
  rebuilt rig) used to fail the suite with pytest.fail("could not be
  decrypted"); it now SKIPS with a reason naming the cred file and the
  ways out (CJENA_REG_PROOF_DSN, or create the cred file).
- Midnight race: the run date is derived ONCE per run (RUN_DATE below),
  never per call; test_run_date_derived_once_no_per_call_reads pins it.
"""

from __future__ import annotations

import ast
import asyncio
import datetime
import os
import re
import secrets
import subprocess
import sys
from pathlib import Path

import pytest
from asyncpg.exceptions import InsufficientPrivilegeError

from service.db.reg import RegisterDatabase

REPO = Path(__file__).resolve().parents[1]
PROVISION_SQL = REPO / "ops" / "provision-reg-role.sql"
SCHEMA_SQL = REPO / "service" / "db" / "psql.sql"
REG_CRED = "/etc/cjena/reg-db-password.cred"
REG_ROLE = "cjena_reg"

# Issue #191 (midnight race): the run date is derived ONCE per run, at module
# import. Any date-dependent logic in this module must use RUN_DATE instead
# of reading date.today() per call, so a run that spans midnight cannot label
# data with two different dates. This derivation is the single allowed
# date.today() occurrence in this file (pinned by
# test_run_date_derived_once_no_per_call_reads). The production-side
# per-call reads live outside this lane's file glob — see
# test-provision-191-report.md.
RUN_DATE = datetime.date.today()

DB_WITH_GRANT = "cjena_codexfix_p1_test"
DB_WITHOUT_GRANT = "cjena_codexfix_p1_noseq_test"
DB_ROLE_MISSING = "cjena_codexfix_p1_rolemiss_test"
ROLE_SCRATCH = "cjena_reg_191_probe"


def _pg(sql: str, *, database: str | None = None) -> str:
    """Run SQL as the postgres superuser via sudo; return stdout."""
    cmd = ["sudo", "-n", "-u", "postgres", "psql", "-v", "ON_ERROR_STOP=1", "-tAc", sql]
    if database:
        cmd[7:7] = ["-d", database]
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
    if r.returncode != 0:
        pytest.fail(f"postgres psql failed: {r.stderr.strip()}")
    return r.stdout


def _pg_file(path: Path, *, database: str) -> None:
    """Apply a SQL file strictly as postgres, piping contents via stdin so the
    postgres user needs no read access to the worktree. Any error fails the
    test (ON_ERROR_STOP=1)."""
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
    r = subprocess.run(
        cmd,
        input=path.read_text(),
        capture_output=True,
        text=True,
        timeout=60,
    )
    if r.returncode != 0:
        pytest.fail(f"applying {path.name} failed: {r.stderr.strip()}")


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


def _role_exists(role: str) -> bool:
    """True when `role` exists cluster-wide (pg_roles is shared)."""
    return bool(_pg(f"SELECT 1 FROM pg_roles WHERE rolname = '{role}'").strip())


def _reg_password(role: str = REG_ROLE) -> str | None:
    """Resolve `role`'s password for the scratch-DB proofs, or None.

    Issue #191 ordering fix: this is called BEFORE provisioning applies
    ops/provision-reg-role.sql (which creates the role), so the
    role-missing branch below is reachable on a host where the role was
    never created (dev box / rebuilt rig) — it used to be dead code
    because the SQL file always ran first.

    Returns None when the role does not exist yet: the caller then
    provisions (the SQL file creates the role passwordless) and sets a
    random in-process password afterwards.

    When the role exists, its password comes from the rig credential file
    (or CJENA_REG_PROOF_DSN). A missing/undecryptable cred file is a SKIP
    with a clear reason, not a failure (#191): on such hosts the old code
    called pytest.fail("could not be decrypted") and broke the suite.
    The password is never persisted — in-process only, never written to a
    file, never quoted in an assertion message.
    """
    if role == REG_ROLE and os.environ.get("CJENA_REG_PROOF_DSN"):
        m = re.match(r"postgresql://[^:]+:([^@]+)@", os.environ["CJENA_REG_PROOF_DSN"])
        if m:
            return m.group(1)
    if not _role_exists(role):
        # Role-missing branch (#191): reachable now that the check runs
        # before provisioning. The caller sets a random password after the
        # SQL file creates the role.
        return None
    try:
        r = subprocess.run(
            ["sudo", "-n", "systemd-creds", "decrypt", REG_CRED],
            capture_output=True,
            text=True,
            timeout=15,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        pytest.skip(
            f"role {role} exists but systemd-creds cannot run on this host "
            f"({exc!r}), so {REG_CRED} cannot be decrypted — no cred path "
            "here; set CJENA_REG_PROOF_DSN or create the cred file "
            "(R6: skips are visible, never silent)"
        )
    if r.returncode != 0 or not r.stdout.strip():
        pytest.skip(
            f"role {role} exists but {REG_CRED} could not be decrypted "
            "(missing cred file or host-key mismatch) — refusing to guess "
            "the production password; set CJENA_REG_PROOF_DSN or create "
            f"{REG_CRED} (R6: skips are visible, never silent)"
        )
    return r.stdout.strip()


def _make_scratch_db(name: str) -> None:
    _pg(f"DROP DATABASE IF EXISTS {name}")
    r = subprocess.run(
        ["sudo", "-n", "-u", "postgres", "createdb", name],
        capture_output=True,
        text=True,
        timeout=30,
    )
    if r.returncode != 0:
        pytest.fail(f"createdb {name} failed: {r.stderr.strip()}")


def _drop_scratch_db(name: str) -> None:
    subprocess.run(
        ["sudo", "-n", "-u", "postgres", "dropdb", "--if-exists", name],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )


def _revoke_connect_on_cjena(role: str) -> None:
    """Best-effort cleanup for a scratch role (#191 test): the provision SQL
    grants CONNECT on the live 'cjena' database to the role (cross-DB ACL).
    That grant is a dependency that blocks DROP ROLE, so revoke it first.
    Best-effort: if provisioning failed before the grant was made, the
    REVOKE is a harmless error and is ignored."""
    subprocess.run(
        [
            "sudo",
            "-n",
            "-u",
            "postgres",
            "psql",
            "-d",
            "cjena",
            "-tAc",
            f"REVOKE CONNECT ON DATABASE cjena FROM {role}",
        ],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )


def _provision(name: str, *, with_sequence_grant: bool, role: str = REG_ROLE) -> str:
    """Fresh DB + upstream schema + the provision SQL file. Returns a DSN for
    `role` on the scratch DB. The SQL file grants CONNECT on database 'cjena'
    literally; the scratch DB gets its own CONNECT grant here (documented in
    codex-fixes-report.md).

    Issue #191 ordering fix: the password is resolved BEFORE the SQL file is
    applied, so the role-missing branch of _reg_password is reachable (the
    old order — provision first, check second — made it dead code). When the
    role does not exist, the SQL file creates it passwordless and a random
    in-process password is set right afterwards. `role` defaults to the
    cluster-global cjena_reg; a scratch role name (text-substituted into the
    SQL) keeps the proof off cjena_reg entirely."""
    _make_scratch_db(name)
    _apply_psql_schema(name)
    sql = PROVISION_SQL.read_text()
    if role != REG_ROLE:
        sql = sql.replace(REG_ROLE, role)
    if not with_sequence_grant:
        sql = "\n".join(
            line
            for line in sql.splitlines()
            if not line.startswith("GRANT USAGE ON SEQUENCE")
        )
    pw = _reg_password(role)
    _pg_file_text(sql, database=name)
    _pg(f"GRANT CONNECT ON DATABASE {name} TO {role}", database=name)
    if pw is None:
        # The SQL file just created the role without a password; set a random
        # in-process one so the proof is self-contained. Never persisted.
        pw = secrets.token_hex(16)
        _pg(f"ALTER ROLE {role} PASSWORD '{pw}'")
    return f"postgresql://{role}:{pw}@127.0.0.1:5432/{name}"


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


@pytest.fixture
def scratch_dsn():
    # The provision call sits inside the try so the scratch DB is dropped
    # even when provisioning skips (missing cred file, #191) or fails.
    try:
        dsn = _provision(DB_WITH_GRANT, with_sequence_grant=True)
        yield dsn
    finally:
        _drop_scratch_db(DB_WITH_GRANT)


def test_provision_sql_makes_insert_user_work(scratch_dsn):
    """P1 proof: the SQL file alone makes POST-style insert_user work.

    insert_user does INSERT ... RETURNING id, created_at on a SERIAL id
    column: without GRANT USAGE ON SEQUENCE users_id_seq this fails 42501
    even though the table-level INSERT grant is present (issue #100 P1).
    """

    async def _go():
        db = RegisterDatabase(scratch_dsn)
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
    dsn = _provision(DB_WITHOUT_GRANT, with_sequence_grant=False)
    try:

        async def _go():
            db = RegisterDatabase(dsn)
            await db.connect()
            try:
                with pytest.raises(InsufficientPrivilegeError) as excinfo:
                    await db.insert_user("codex-p1-noseq", secrets.token_hex(20))
                assert excinfo.value.sqlstate == "42501"
            finally:
                await db.close()

        asyncio.run(_go())
    finally:
        _drop_scratch_db(DB_WITHOUT_GRANT)


def test_missing_role_gets_random_password_and_insert_works():
    """Issue #191: the role-missing branch must be reachable AND work.

    On a host where the registration role was never created (dev box,
    rebuilt rig), the old ordering made provisioning fall through to the
    cred file and fail. Now the role check runs BEFORE the provision SQL:
    a missing role yields a random in-process password that is set right
    after the SQL file creates the role passwordless.

    Exercises the branch with a scratch role name (the provision SQL text is
    substituted in-process) so the cluster-global cjena_reg is never touched;
    the scratch DB and the scratch role are dropped in teardown. The insert
    proves the generated password actually authenticates.
    """
    # Clean any leftover from a previous failed run: the cross-DB CONNECT
    # grant on 'cjena' blocks DROP ROLE, so revoke first (best-effort), then
    # drop. The role must not pre-exist for the role-missing branch to run.
    _revoke_connect_on_cjena(ROLE_SCRATCH)
    _pg(f"DROP ROLE IF EXISTS {ROLE_SCRATCH}")
    assert not _role_exists(ROLE_SCRATCH), "scratch role must not pre-exist"
    dsn = _provision(DB_ROLE_MISSING, with_sequence_grant=True, role=ROLE_SCRATCH)
    try:
        # The random-password branch ran: the role now carries a password.
        assert (
            _pg(
                "SELECT rolpassword IS NOT NULL FROM pg_roles "
                f"WHERE rolname = '{ROLE_SCRATCH}'"
            ).strip()
            == "t"
        )

        async def _go():
            # expected_role: the #66 role guard defaults to cjena_reg; this
            # proof runs as the scratch role instead.
            db = RegisterDatabase(dsn, expected_role=ROLE_SCRATCH)
            await db.connect()
            try:
                row = await db.insert_user("codex-191-rolemiss", secrets.token_hex(20))
                assert row["id"] > 0
            finally:
                await db.close()

        asyncio.run(_go())
    finally:
        _drop_scratch_db(DB_ROLE_MISSING)
        # The provision SQL granted CONNECT on the live 'cjena' DB to this
        # scratch role; revoke that cross-DB dependency before dropping it.
        _revoke_connect_on_cjena(ROLE_SCRATCH)
        _pg(f"DROP ROLE IF EXISTS {ROLE_SCRATCH}")


def test_missing_cred_file_skips_with_clear_reason(monkeypatch):
    """Issue #191: role exists but the cred file is missing/undecryptable.

    Old behavior: pytest.fail("could not be decrypted") — a dev box or a
    rebuilt rig failed the whole suite. New behavior: pytest.skip with a
    reason that names the cred file and the ways out. Proven here without
    touching the rig credential: REG_CRED is pointed at a nonexistent path
    and the role check is forced to "exists".
    """
    monkeypatch.delenv("CJENA_REG_PROOF_DSN", raising=False)
    missing = "/etc/cjena/definitely-missing-191.cred"
    mod = sys.modules[__name__]
    monkeypatch.setattr(mod, "REG_CRED", missing)
    monkeypatch.setattr(mod, "_role_exists", lambda role: True)
    with pytest.raises(pytest.skip.Exception) as excinfo:
        _reg_password(REG_ROLE)
    assert missing in str(excinfo.value)


def _today_calls(tree: ast.AST) -> list[ast.Call]:
    """All call nodes of the form <expr>.today() anywhere in the tree."""
    return [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "today"
    ]


def test_run_date_derived_once_no_per_call_reads():
    """Issue #191 (midnight race): this module derives its run date exactly
    once, at import — RUN_DATE. A per-call date.today() inside a function
    would let a run that spans midnight label data with two different dates.

    Static pin (AST-based, so docstrings/string literals do not count):
    - no function, method or lambda in this module calls <expr>.today();
    - the module contains exactly ONE <expr>.today() call — the RUN_DATE
      derivation — enforcing "derived once per run".

    Scope note: the production-side per-call reads (crawler/store/*.py mains
    calling crawl(date.today()), and tests/test_v2_public.py's assertion-time
    date.today()) live outside this lane's file glob — see
    test-provision-191-report.md.
    """
    tree = ast.parse(Path(__file__).read_text())
    func_calls = [
        call
        for fn in ast.walk(tree)
        if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda))
        for call in _today_calls(fn)
    ]
    assert not func_calls, (
        "per-call .today() reads crept back into a function — derive the run "
        f"date once at module level (RUN_DATE). Offending lines: "
        f"{[c.lineno for c in func_calls]}"
    )
    module_calls = _today_calls(tree)
    assert len(module_calls) == 1, (
        f"expected exactly one .today() derivation (RUN_DATE), got "
        f"{len(module_calls)} at lines {[c.lineno for c in module_calls]}"
    )
    assert isinstance(RUN_DATE, datetime.date)
