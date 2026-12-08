"""Drift guard for ops/repair_boso_mojibake.py (cjena-hr#875).

The one-time stored-row repair script must never carry a second copy of the
cp1252-misread mapping: its SQL ``translate()`` pairs and its WHERE character
class are derived from ``crawler.store.boso.CP1252_MISREAD`` (the single
source of truth merged in crawler PR #157). These tests pin that derivation
so a future edit to the map — or to the script — that drifts apart fails
offline, before a live window.

They also pin the ``apply()`` guard behaviour from the PR #163 review (S2/S3):
the backup table must exist, be readable (SELECT granted), and hold at least
as many rows as will be affected — an empty backup table must not pass
``--apply`` — and ``--chain`` is restricted to ``boso``. The guard is tested
against a fake asyncpg connection, so still no database, no network.
"""

import asyncio
import importlib.util
import os
import sys

import asyncpg
import pytest

from crawler.store.boso import CP1252_MISREAD, repair_cp1252_misread

SCRIPT = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "ops",
    "repair_boso_mojibake.py",
)


@pytest.fixture(scope="module")
def ops_script():
    spec = importlib.util.spec_from_file_location("repair_boso_mojibake", SCRIPT)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_sql_translate_pairs_match_the_function_map(ops_script):
    assert ops_script.SQL_FROM == "".join(CP1252_MISREAD.keys())
    assert ops_script.SQL_TO == "".join(CP1252_MISREAD.values())
    assert len(ops_script.SQL_FROM) == len(CP1252_MISREAD)
    assert len(ops_script.SQL_TO) == len(CP1252_MISREAD)


def test_where_class_matches_the_function_map(ops_script):
    # The predicate that scopes the UPDATE must select exactly the characters
    # the mapping rewrites — no more (foreign è would be caught needlessly)
    # and no fewer (a misread character would survive the repair).
    assert ops_script.MOJIBAKE_CLASS == "[" + "".join(CP1252_MISREAD.keys()) + "]"


def test_backup_table_is_the_runbook_table(ops_script):
    assert ops_script.BACKUP_TABLE == "cjena.chain_products_name_pre875"


def test_script_repair_sample_matches_the_function(ops_script):
    # The dry-run's in-memory repair is the function itself; the issue's
    # verbatim example must round-trip through the script's own code path.
    assert repair_cp1252_misread("ŠEÆER KRIST 1 kg VIRO") == "ŠEĆER KRIST 1 kg VIRO"
    assert ops_script.repair_cp1252_misread is repair_cp1252_misread


# --- apply() guard behaviour (PR #163 review, S2/S3) -----------------------
# Fake asyncpg connection: canned replies, records every query issued.


class _FakeTransaction:
    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False


class _FakeConn:
    def __init__(
        self,
        script,
        *,
        backup_rows,
        affected_rows,
        updated_rows=0,
        boso_total=12695,
        remaining=(),
        backup_error=None,
    ):
        self._script = script
        self.backup_rows = backup_rows
        self.affected_rows = affected_rows
        self.updated_rows = updated_rows
        self.boso_total = boso_total
        self.remaining = list(remaining)
        self.backup_error = backup_error
        self.queries: list[str] = []
        self.closed = False

    async def fetchval(self, query, *args):
        self.queries.append(query)
        if query == self._script.COUNT_AFFECTED:
            return self.affected_rows
        if query == self._script.BACKUP_EXISTS:
            if self.backup_error is not None:
                raise self.backup_error
            return self.backup_rows
        if query == self._script.COUNT_ALL_BOSO:
            return self.boso_total
        raise AssertionError(f"unexpected fetchval query: {query!r}")

    async def fetch(self, query, *args):
        self.queries.append(query)
        if query == self._script.SELECT_AFFECTED:
            return self.remaining
        raise AssertionError(f"unexpected fetch query: {query!r}")

    async def execute(self, query, *args):
        self.queries.append(query)
        return f"UPDATE {self.updated_rows}"

    def transaction(self):
        return _FakeTransaction()

    async def close(self):
        self.closed = True


class _FakeAsyncpg:
    """Stand-in for the asyncpg module: connect() + the two error classes."""

    def __init__(self, conn):
        self._conn = conn
        self.UndefinedTableError = asyncpg.UndefinedTableError
        self.InsufficientPrivilegeError = asyncpg.InsufficientPrivilegeError

    async def connect(self, dsn):
        return self._conn


def _run_apply(ops_script, monkeypatch, conn, *, allow_existing_backup):
    monkeypatch.setattr(ops_script, "asyncpg", _FakeAsyncpg(conn))
    return asyncio.run(
        ops_script.apply("postgres://fake", "boso", allow_existing_backup)
    )


def _issued_update(conn):
    return any("UPDATE" in query for query in conn.queries)


def test_apply_refuses_empty_backup_table_with_affected_rows(ops_script, monkeypatch):
    # S2: the backup table exists but holds 0 rows while 145 rows would be
    # affected — an empty rollback table must not pass the --apply guard.
    conn = _FakeConn(ops_script, backup_rows=0, affected_rows=145)
    with pytest.raises(SystemExit) as excinfo:
        _run_apply(ops_script, monkeypatch, conn, allow_existing_backup=False)
    message = str(excinfo.value.code)
    assert "0 rows" in message
    assert "145" in message
    assert "--allow-existing-backup" in message
    assert not _issued_update(conn)
    assert conn.closed


def test_apply_allows_empty_backup_table_with_override(ops_script, monkeypatch):
    # The override flag is the only way through an empty backup table.
    conn = _FakeConn(ops_script, backup_rows=0, affected_rows=145, updated_rows=145)
    assert _run_apply(ops_script, monkeypatch, conn, allow_existing_backup=True) == 0
    assert _issued_update(conn)
    assert conn.closed


def test_apply_refuses_backup_with_fewer_rows_than_affected(ops_script, monkeypatch):
    # The stronger check: a partial (50-row) backup cannot roll back 145.
    conn = _FakeConn(ops_script, backup_rows=50, affected_rows=145)
    with pytest.raises(SystemExit):
        _run_apply(ops_script, monkeypatch, conn, allow_existing_backup=False)
    assert not _issued_update(conn)


def test_apply_proceeds_when_backup_covers_all_affected_rows(ops_script, monkeypatch):
    conn = _FakeConn(ops_script, backup_rows=145, affected_rows=145, updated_rows=145)
    assert _run_apply(ops_script, monkeypatch, conn, allow_existing_backup=False) == 0
    assert _issued_update(conn)


def test_apply_reports_missing_select_grant(ops_script, monkeypatch):
    # S3: a missing GRANT SELECT raises InsufficientPrivilegeError, which
    # apply() must catch and turn into an actionable message.
    conn = _FakeConn(
        ops_script,
        backup_rows=145,
        affected_rows=145,
        backup_error=asyncpg.InsufficientPrivilegeError("permission denied"),
    )
    with pytest.raises(SystemExit) as excinfo:
        _run_apply(ops_script, monkeypatch, conn, allow_existing_backup=False)
    message = str(excinfo.value.code)
    assert "GRANT SELECT" in message
    assert "cjena_rw" in message
    assert not _issued_update(conn)


def test_apply_reports_missing_backup_table(ops_script, monkeypatch):
    conn = _FakeConn(
        ops_script,
        backup_rows=0,
        affected_rows=145,
        backup_error=asyncpg.UndefinedTableError("relation does not exist"),
    )
    with pytest.raises(SystemExit) as excinfo:
        _run_apply(ops_script, monkeypatch, conn, allow_existing_backup=False)
    assert "does not exist" in str(excinfo.value.code)


def test_chain_flag_is_restricted_to_boso(ops_script, monkeypatch):
    # S3: --chain mueller must be impossible — other chains carry
    # legitimate è (CAFFÈ, Crème) that the mapping would corrupt.
    monkeypatch.setattr(
        sys, "argv", ["repair_boso_mojibake.py", "--dsn", "x", "--chain", "mueller"]
    )
    with pytest.raises(SystemExit) as excinfo:
        ops_script.main()
    assert excinfo.value.code == 2


def test_overwrite_backup_flag_is_renamed(ops_script, monkeypatch):
    # The old flag name must no longer parse (it never overwrote anything).
    monkeypatch.setattr(
        sys,
        "argv",
        ["repair_boso_mojibake.py", "--dsn", "x", "--apply", "--overwrite-backup"],
    )
    with pytest.raises(SystemExit) as excinfo:
        ops_script.main()
    assert excinfo.value.code == 2


def test_renamed_flag_and_boso_chain_parse(ops_script, monkeypatch):
    # --allow-existing-backup and --chain boso parse; the dry-run then runs
    # fully offline against the fake connection (nothing affected → no-op).
    conn = _FakeConn(ops_script, backup_rows=0, affected_rows=0)
    monkeypatch.setattr(ops_script, "asyncpg", _FakeAsyncpg(conn))
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "repair_boso_mojibake.py",
            "--dsn",
            "x",
            "--chain",
            "boso",
            "--allow-existing-backup",
        ],
    )
    assert ops_script.main() == 0
