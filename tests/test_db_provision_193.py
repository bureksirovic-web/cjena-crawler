"""Issue #193 proof — concurrent pytest runs must not race on scratch roles.

The old pattern (cluster-global role, per-process random password, every
provision running ALTER ROLE <global> PASSWORD) breaks the OTHER process's
DSN mid-run: measured 10 of 20 concurrent process-runs failed
(evidence/test-db-provision-193/old_code_concurrent_summary.txt).

tests/_db_provision.py now CREATEs a per-call unique role
(cjena_scratch_<pid>_<random>) with its own password and never ALTERs any
shared object. These tests pin that contract:

1. test_provision_scratch_connects_and_writes — the private DSN works:
   connect, create a table, insert, read back.
2. test_second_provision_does_not_break_the_first — the #193 regression
   pin: provisioning B after A must leave A's DSN usable (under the old
   ALTER pattern, B's ALTER ROLE invalidated A's password).
3. test_role_names_are_unique_per_call — names are pid+random unique and
   match the documented cjena_scratch_<pid>_<hex> shape.
4. test_module_never_alters_shared_roles — source pin: _db_provision.py
   never executes an ALTER ROLE, so a cluster-global role (cjena_rw /
   cjena_ro / cjena_reg) can never be re-passworded from a test.
5. test_deprovision_removes_role_and_database — best-effort cleanup really
   removes both objects.
"""

from __future__ import annotations

import asyncio
import re
import subprocess
from pathlib import Path

import asyncpg
import pytest

from tests._db_provision import (
    FORBIDDEN_ALTER_TARGETS,
    ScratchProvision,
    deprovision,
    provision_scratch,
    require_local_postgres,
)

MODULE_SOURCE = Path(__file__).resolve().parent / "_db_provision.py"


def module_docstring(src: str) -> str:
    """The module-level docstring of ``src`` (prose, not executed SQL)."""
    import ast

    tree = ast.parse(src)
    first = tree.body[0]
    if (
        isinstance(first, ast.Expr)
        and isinstance(first.value, ast.Constant)
        and isinstance(first.value.value, str)
    ):
        return first.value.value
    return ""


@pytest.fixture(scope="module", autouse=True)
def _require_local_postgres():
    require_local_postgres()


def _connect(dsn: str):
    return asyncio.run(_connect_and_probe(dsn))


async def _connect_and_probe(dsn: str) -> bool:
    conn = await asyncpg.connect(dsn)
    try:
        await conn.execute("SELECT 1")
        return True
    finally:
        await conn.close()


def test_provision_scratch_connects_and_writes():
    prov = provision_scratch()
    try:
        assert prov.database.startswith("cjena_scratchdb_")
        assert prov.role.startswith("cjena_scratch_")

        async def _go():
            conn = await asyncpg.connect(prov.dsn)
            try:
                await conn.execute("CREATE TABLE t193 (id int, note text)")
                await conn.execute("INSERT INTO t193 VALUES (1, 'x')")
                row = await conn.fetchrow("SELECT note FROM t193 WHERE id = 1")
                assert row["note"] == "x"
            finally:
                await conn.close()

        asyncio.run(_go())
    finally:
        deprovision(prov)


def test_second_provision_does_not_break_the_first():
    """The #193 regression pin, in-process: provisioning a second scratch
    must not invalidate the first provision's DSN. Under the old pattern
    (ALTER ROLE <shared> PASSWORD <random-per-process>) the second ALTER
    overwrote the first process's password and its DSN died mid-run."""
    a = provision_scratch()
    b = provision_scratch()
    try:
        assert a.role != b.role
        assert a.database != b.database
        # Both DSNs must still authenticate — neither ALTERed anything.
        assert _connect(a.dsn) is True
        assert _connect(b.dsn) is True
    finally:
        deprovision(a)
        deprovision(b)


def test_role_names_are_unique_per_call():
    names = set()
    provs = [provision_scratch() for _ in range(3)]
    try:
        for p in provs:
            assert re.fullmatch(r"cjena_scratch_\d+_[0-9a-f]{8}", p.role), (
                f"unexpected role name shape: {p.role}"
            )
            names.add(p.role)
        assert len(names) == 3
    finally:
        for p in provs:
            deprovision(p)


def test_module_never_alters_shared_roles():
    """Source pin: _db_provision.py must never EXECUTE an ALTER ROLE
    statement, so a cluster-global role (cjena_rw / cjena_ro / cjena_reg)
    can never be re-passworded from a test. Docstrings that describe the
    old pattern are prose, not executed SQL, and are excluded. This is what
    makes concurrent processes immune by construction (#193)."""
    import ast

    tree = ast.parse(MODULE_SOURCE.read_text())
    docstring_nodes = set()
    for node in ast.walk(tree):
        if isinstance(
            node, ast.Module | ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef
        ):
            if (
                node.body
                and isinstance(node.body[0], ast.Expr)
                and isinstance(node.body[0].value, ast.Constant)
                and isinstance(node.body[0].value.value, str)
            ):
                docstring_nodes.add(id(node.body[0].value))
    offenders = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            if id(node) not in docstring_nodes and "ALTER ROLE" in node.value:
                offenders.append(node.value)
    assert not offenders, f"_db_provision.py executes ALTER ROLE: {offenders}"
    src = MODULE_SOURCE.read_text()
    for target in FORBIDDEN_ALTER_TARGETS:
        assert f"ALTER ROLE {target}" not in src.replace(module_docstring(src), ""), (
            f"module docstring-free source still targets {target}"
        )


def test_deprovision_removes_role_and_database():
    prov = provision_scratch()
    deprovision(prov)
    assert _exists(prov.role, prov.database) == (False, False)


def _exists(role: str, database: str) -> tuple[bool, bool]:
    """Check role/db existence as the postgres superuser via sudo psql
    (TCP peer auth is not available for postgres on this rig)."""
    out = subprocess.run(
        [
            "sudo",
            "-n",
            "-u",
            "postgres",
            "psql",
            "-tAc",
            f"SELECT (SELECT 1 FROM pg_roles WHERE rolname = '{role}'), "
            f"(SELECT 1 FROM pg_database WHERE datname = '{database}')",
        ],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert out.returncode == 0, out.stderr
    role_ok, db_ok = out.stdout.strip().split("|")
    return (role_ok == "1", db_ok == "1")


def test_backward_compatible_signature():
    """provision_scratch keeps a keyword-only, callable-without-arguments
    signature and returns a ScratchProvision with dsn/role/database — the
    shape existing callers import (issue #193 backward-compat requirement).
    """
    prov = provision_scratch()
    try:
        assert isinstance(prov, ScratchProvision)
        assert prov.dsn.startswith("postgresql://")
        assert prov.role.startswith("cjena_scratch_")
    finally:
        deprovision(prov)
