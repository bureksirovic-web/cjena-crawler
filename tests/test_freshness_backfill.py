"""Offline tests for scripts/backfill_freshness.py (issue #129).

No live DB: the script's connection point (``asyncpg.connect``) is
monkeypatched with a fake, and the misconfiguration paths (missing DSN,
cjena_ro DSN with --apply, bad --date) exit before any connection.
"""

import asyncio
import importlib
import importlib.util
import sys
from contextlib import asynccontextmanager
from datetime import date
from pathlib import Path

import pytest

# The script must use the importer's label, not a copy: one source of truth
# for the token service/routers/v2.py matches on. ("import" is a keyword,
# so the module needs importlib — same pattern as the script itself.)
_importer = importlib.import_module("service.db.import")
FRESHNESS_GATE_LABEL = _importer.FRESHNESS_GATE_LABEL
UNGATED_TOKEN = _importer.UNGATED_TOKEN

_SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "backfill_freshness.py"
_spec = importlib.util.spec_from_file_location("backfill_freshness", _SCRIPT)
assert _spec is not None and _spec.loader is not None
bf = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(bf)


def test_script_shares_the_importer_gate_label():
    assert bf.FRESHNESS_GATE_LABEL is FRESHNESS_GATE_LABEL
    assert UNGATED_TOKEN in FRESHNESS_GATE_LABEL


def test_upsert_sql_keeps_the_gate_guard():
    sql = bf.UPSERT_SQL
    assert "ON CONFLICT (chain_id, price_date) DO UPDATE" in sql
    # Only rows the gate never validated may be replaced.
    assert "LIKE '%A1 NOT enforced%'" in sql
    # The backfill only ever writes 'folded', so the no-downgrade clause is
    # belt-and-braces; pin it anyway so the two SQLs cannot drift apart.
    assert "cjena.fold_runs.verdict <> 'folded'" in sql


@pytest.mark.parametrize(
    ("verdict", "gate_reason", "expected"),
    [
        ("folded", None, False),  # gated: stands
        ("folded", "advisory prose", False),  # gated: stands
        ("blocked", "error: import_row_count_mismatch", False),  # gate: stands
        ("aborted_close_ratio", "close ratio 0.91", False),  # gate: stands
        ("folded", FRESHNESS_GATE_LABEL, True),  # ungated: refreshable
        ("no_data", FRESHNESS_GATE_LABEL, True),  # ungated: upgradeable
    ],
)
def test_replaceable(verdict, gate_reason, expected):
    assert bf._replaceable(verdict, gate_reason) is expected


def test_dsn_username_extraction():
    assert (
        bf._dsn_username("postgresql://cjena_ro:pw@127.0.0.1:5432/cjena") == "cjena_ro"
    )
    assert bf._dsn_username("postgresql://cjena_rw:pw@host/db") == "cjena_rw"
    assert bf._dsn_username("garbage") == ""


class _FakeConn:
    """Stands in for the asyncpg connection inside run()."""

    def __init__(
        self,
        *,
        schema_ok=True,
        can_insert=True,
        can_update=True,
        dated_rows=(),
        count_rows=(),
        chains=None,
        existing_rows=(),
        clp_exists=False,
    ):
        self.schema_ok = schema_ok
        self.can_insert = can_insert
        self.can_update = can_update
        self.dated_rows = list(dated_rows)
        self.count_rows = list(count_rows)
        self.chains = list(chains or [])
        self.existing_rows = list(existing_rows)
        self.clp_exists = clp_exists
        self.executed = []
        self.summary_executed = []
        self.in_transaction = False

    async def fetchval(self, sql, *args):
        if "to_regnamespace" in sql:
            return self.schema_ok
        if "to_regclass" in sql:  # issue #168 summary-table probe
            return self.clp_exists
        raise AssertionError(f"unexpected fetchval: {sql}")

    async def fetchrow(self, sql, *args):
        assert "has_table_privilege" in sql
        return {"can_insert": self.can_insert, "can_update": self.can_update}

    async def fetch(self, sql, *args):
        if "SELECT chain_id, price_date, verdict, gate_reason" in sql:
            return self.existing_rows
        if "SELECT id, code FROM public.chains" in sql:
            return self.chains
        if "count(DISTINCT p.store_id)" in sql:  # step 2: counts
            return self.count_rows
        assert "public.prices" in sql  # step 1: dated / summary max
        return self.dated_rows

    @asynccontextmanager
    async def transaction(self):
        self.in_transaction = True
        try:
            yield
        finally:
            self.in_transaction = False

    async def execute(self, sql, *args):
        if "INSERT INTO cjena.fold_runs" in sql:
            self.executed.append(args)
        elif "INSERT INTO cjena.chain_latest_price" in sql:  # issue #168
            self.summary_executed.append(args)
        else:
            raise AssertionError(f"unexpected execute: {sql}")

    async def close(self):
        pass


def _patch_connect(monkeypatch, conn):
    async def fake_connect(dsn, *args, **kwargs):
        return conn

    monkeypatch.setattr(bf.asyncpg, "connect", fake_connect)


def test_missing_dsn_exits_1(monkeypatch):
    monkeypatch.delenv("CJENA_BACKFILL_DSN", raising=False)
    monkeypatch.setattr(sys, "argv", ["backfill_freshness.py"])
    assert bf.main() == 1


def test_ro_dsn_with_apply_exits_1_before_connecting(monkeypatch):
    monkeypatch.setenv(
        "CJENA_BACKFILL_DSN", "postgresql://cjena_ro:pw@127.0.0.1:5432/cjena"
    )
    monkeypatch.setattr(sys, "argv", ["backfill_freshness.py", "--apply"])
    # No fake connection installed: if the script connected anyway, this
    # would raise. Exit 1 proves the guard fires before any I/O.
    assert bf.main() == 1


def test_bad_date_exits_1(monkeypatch):
    monkeypatch.setenv("CJENA_BACKFILL_DSN", "postgresql://cjena_rw:pw@h/db")
    monkeypatch.setattr(sys, "argv", ["backfill_freshness.py", "--date", "yesterday"])
    assert bf.main() == 1


def test_missing_schema_exits_1(monkeypatch):
    conn = _FakeConn(schema_ok=False)
    _patch_connect(monkeypatch, conn)
    rc = asyncio.run(
        bf.run("postgresql://cjena_rw:pw@h/db", apply=False, target_date=None)
    )
    assert rc == 1
    assert conn.executed == []


def test_apply_without_write_privileges_exits_1(monkeypatch):
    conn = _FakeConn(can_insert=False)
    _patch_connect(monkeypatch, conn)
    rc = asyncio.run(
        bf.run("postgresql://cjena_rw:pw@h/db", apply=True, target_date=None)
    )
    assert rc == 1
    assert conn.executed == []


def test_dry_run_writes_nothing(monkeypatch, capsys):
    conn = _FakeConn(
        dated_rows=[{"chain_id": 1, "price_date": date(2026, 12, 6)}],
        count_rows=[
            {
                "chain_id": 1,
                "price_date": date(2026, 12, 6),
                "n_prices": 10,
                "n_stores": 2,
            }
        ],
        chains=[{"id": 1, "code": "bipa"}],
        existing_rows=[],
    )
    _patch_connect(monkeypatch, conn)
    rc = asyncio.run(
        bf.run("postgresql://cjena_ro:pw@h/db", apply=False, target_date=None)
    )
    assert rc == 0
    assert conn.executed == []
    out = capsys.readouterr().out
    assert "DRY RUN" in out
    assert "bipa" in out


def test_apply_writes_only_replaceable_rows_in_one_transaction(monkeypatch):
    d = date(2026, 12, 6)
    conn = _FakeConn(
        # Step 1: every chain's newest price date (bipa undated->INSERT,
        # boso gated->SKIP, lidl blocked->SKIP, spar ungated->REFRESH).
        dated_rows=[
            {"chain_id": 1, "price_date": d},
            {"chain_id": 2, "price_date": d},
            {"chain_id": 3, "price_date": d},
            {"chain_id": 4, "price_date": d},
        ],
        count_rows=[
            {"chain_id": 1, "price_date": d, "n_prices": 10, "n_stores": 2},
            {"chain_id": 2, "price_date": d, "n_prices": 5, "n_stores": 1},
            {"chain_id": 3, "price_date": d, "n_prices": 5, "n_stores": 1},
            {"chain_id": 4, "price_date": d, "n_prices": 7, "n_stores": 3},
        ],
        chains=[
            {"id": 1, "code": "bipa"},
            {"id": 2, "code": "boso"},
            {"id": 3, "code": "lidl"},
            {"id": 4, "code": "spar"},
        ],
        existing_rows=[
            {"chain_id": 2, "price_date": d, "verdict": "folded", "gate_reason": None},
            {
                "chain_id": 3,
                "price_date": d,
                "verdict": "blocked",
                "gate_reason": "error: import_row_count_mismatch",
            },
            {
                "chain_id": 4,
                "price_date": d,
                "verdict": "no_data",
                "gate_reason": FRESHNESS_GATE_LABEL,
            },
        ],
    )
    _patch_connect(monkeypatch, conn)
    rc = asyncio.run(
        bf.run("postgresql://cjena_rw:pw@h/db", apply=True, target_date=None)
    )
    assert rc == 0
    # Only the INSERT (bipa) and the REFRESH (spar) are written.
    assert len(conn.executed) == 2
    written_ids = {args[0] for args in conn.executed}
    assert written_ids == {1, 4}
    # Every written row carries the ungated label and real counts.
    for args in conn.executed:
        assert args[2] == FRESHNESS_GATE_LABEL
    assert (1, 10, 2) == (conn.executed[0][0], conn.executed[0][3], conn.executed[0][4])


def test_plan_skips_gate_verdict_rows(capsys):
    """build_plan classifies rows; the SKIP reason names the existing verdict."""
    conn = _FakeConn(
        dated_rows=[{"chain_id": 2, "price_date": date(2026, 12, 6)}],
        count_rows=[
            {
                "chain_id": 2,
                "price_date": date(2026, 12, 6),
                "n_prices": 5,
                "n_stores": 1,
            }
        ],
        chains=[{"id": 2, "code": "boso"}],
        existing_rows=[
            {
                "chain_id": 2,
                "price_date": date(2026, 12, 6),
                "verdict": "folded",
                "gate_reason": None,
            },
        ],
    )
    plan = asyncio.run(bf.build_plan(conn, None))
    assert plan[0]["action"].startswith("SKIP")
    assert "folded" in plan[0]["action"]


# ---------------------------------------------------------------------------
# Issue #168: the cjena.chain_latest_price summary seed.
# ---------------------------------------------------------------------------


def test_summary_upsert_sql_is_the_importer_monotone_greatest():
    # Single source of truth: the script reuses the importer's upsert, so the
    # two writers can never drift apart. Pin the GREATEST monotonicity.
    assert bf.SUMMARY_UPSERT_SQL is _importer.CHAIN_LATEST_PRICE_UPSERT_SQL
    assert "ON CONFLICT (chain_id) DO UPDATE" in bf.SUMMARY_UPSERT_SQL
    assert "GREATEST(cjena.chain_latest_price.latest_price" in bf.SUMMARY_UPSERT_SQL


def test_seed_skips_gracefully_when_summary_table_absent():
    conn = _FakeConn(clp_exists=False)
    rc = asyncio.run(bf.seed_chain_latest_price(conn, apply=True))
    assert rc == 0
    assert conn.summary_executed == []


def test_seed_dry_run_writes_nothing_but_announces(capsys):
    conn = _FakeConn(clp_exists=True)
    rc = asyncio.run(bf.seed_chain_latest_price(conn, apply=False))
    assert rc == 0
    assert conn.summary_executed == []
    out = capsys.readouterr().out
    assert "DRY RUN" in out
    assert "cjena.chain_latest_price" in out


def test_seed_apply_writes_one_row_per_chain_in_one_transaction():
    d = date(2026, 12, 6)
    conn = _FakeConn(
        clp_exists=True,
        dated_rows=[
            {"chain_id": 1, "price_date": d},
            {"chain_id": 2, "price_date": date(2026, 12, 5)},
        ],
    )
    rc = asyncio.run(bf.seed_chain_latest_price(conn, apply=True))
    assert rc == 0
    assert not conn.in_transaction  # transaction committed and closed
    assert len(conn.summary_executed) == 2
    assert {args[0] for args in conn.summary_executed} == {1, 2}


def test_run_apply_seeds_summary_even_when_all_fold_rows_skipped(monkeypatch):
    # Every chain already has a gated fold row -> no fold_runs writes, but
    # the summary still seeds (issue #168 is independent of the gate rows).
    d = date(2026, 12, 6)
    conn = _FakeConn(
        clp_exists=True,
        dated_rows=[{"chain_id": 2, "price_date": d}],
        count_rows=[
            {"chain_id": 2, "price_date": d, "n_prices": 5, "n_stores": 1},
        ],
        chains=[{"id": 2, "code": "boso"}],
        existing_rows=[
            {
                "chain_id": 2,
                "price_date": d,
                "verdict": "folded",
                "gate_reason": None,
            },
        ],
    )
    _patch_connect(monkeypatch, conn)
    rc = asyncio.run(
        bf.run("postgresql://cjena_rw:pw@h/db", apply=True, target_date=None)
    )
    assert rc == 0
    assert conn.executed == []  # fold row skipped (gated)
    assert len(conn.summary_executed) == 1  # but the summary still seeds
    assert conn.summary_executed[0][0] == 2
