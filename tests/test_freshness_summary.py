"""#168 (S2 Speed) regression: GET /v2/freshness/ must serve from the
O(1) cjena.chain_latest_price summary instead of scanning public.prices,
and must fall back to the legacy grouped scan whenever the summary is
missing, unseeded, or unreadable — with IDENTICAL output on both paths.

Four things are proven here, each against a per-run scratch DB
(tests/_db_provision.py, issue #193 pattern; SKIPs without local postgres
unless CJENA_REQUIRE_DB=1):

1. The summary path is really read. The summary is seeded with a date that
   public.prices does NOT carry, so a result matching the summary (and not
   the prices max) can only come from the summary query. The recorded SQL
   additionally proves the legacy grouped scan did not run.
2. An EMPTY summary table falls back to the legacy query. The summary
   query is FROM public.chains LEFT JOIN ..., so it returns one row per
   chain even when the table has no rows; the endpoint must detect that
   (no row carries a summary_price) and fall back — the served dates then
   come from public.prices exactly as before the migration.
3. A MISSING summary table falls back too (UndefinedTableError /
   InsufficientPrivilegeError are caught, not 500).
4. The migration seeds historical prices. After migration, the endpoint
   matches the legacy query's output without running its grouped scan.
5. Reapplying the migration repairs a partial summary and preserves
   a newer date already written by the importer.

cjena.chain_latest_price here mirrors service/db/migrations/
2026-12-08_chain_latest_price.sql (chain_id PK -> public.chains(id),
latest_price date NOT NULL). Destructive steps run as the postgres
superuser via _su: the private role does not own the tables.
"""

import asyncio
from datetime import date
from decimal import Decimal
from pathlib import Path
from unittest import mock

import asyncpg
import pytest

from tests._db_provision import (
    deprovision,
    provision_scratch,
    require_local_postgres,
)
from tests.test_provenance_db import _su

import service.routers.v2 as v2

# Minimal fold_runs mirror (endpoint-read columns only), same as
# tests/test_freshness_36of36.py.
_FOLD_RUNS_DDL = """
CREATE SCHEMA IF NOT EXISTS cjena;
CREATE TABLE IF NOT EXISTS cjena.fold_runs (
    chain_id integer NOT NULL REFERENCES public.chains(id),
    price_date date NOT NULL,
    verdict text NOT NULL
        CHECK (verdict IN ('folded', 'blocked', 'no_data', 'aborted_close_ratio')),
    gate_reason text,
    PRIMARY KEY (chain_id, price_date)
);
"""

# Mirror of the #168 migration (service/db/migrations/
# 2026-12-08_chain_latest_price.sql).
_SUMMARY_TABLE_DDL = """
CREATE TABLE IF NOT EXISTS cjena.chain_latest_price (
    chain_id integer PRIMARY KEY REFERENCES public.chains (id),
    latest_price date NOT NULL
);
"""
_MIGRATION = (
    Path(__file__).resolve().parents[1]
    / "service/db/migrations/2026-12-08_chain_latest_price.sql"
)

# chain code -> (price dates, summary latest_price or None,
#                fold_runs rows as (verdict, gate_reason, date)).
# sum168a: the summary carries a date public.prices does NOT (2026-12-05 vs
#   2026-12-01) — the only way the endpoint can serve 2026-12-05 is by
#   reading the summary.
# sum168b: the summary is newer than both its historical price and gated fold.
# sum168c: fold-only chain, ungated fold day, no summary row.
# sum168d: no prices, no summary, no fold => null date on both paths.
_SEED = {
    "sum168a": ([date(2026, 12, 1), date(2026, 11, 30)], date(2026, 12, 5), []),
    "sum168b": (
        [date(2026, 11, 17)],
        date(2026, 11, 20),
        [("folded", "gate passed", date(2026, 11, 18))],
    ),
    "sum168c": (
        [],
        None,
        [("folded", "folded (A1 NOT enforced)", date(2026, 12, 2))],
    ),
    "sum168d": ([], None, []),
}


@pytest.fixture
def scratch_db():
    """Per-run scratch DB with public schema + fold_runs + the #168 summary
    table."""
    require_local_postgres()
    prov = provision_scratch(with_schema=True)
    try:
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
        _su(_FOLD_RUNS_DDL, prov.database)
        _su(_SUMMARY_TABLE_DDL, prov.database)
        _su(f"GRANT USAGE ON SCHEMA cjena TO {prov.role}", prov.database)
        _su(f"GRANT SELECT, INSERT ON cjena.fold_runs TO {prov.role}", prov.database)
        _su(
            f"GRANT SELECT, INSERT, UPDATE ON cjena.chain_latest_price TO {prov.role}",
            prov.database,
        )

        async def _seed():
            conn = await asyncpg.connect(prov.dsn)
            try:
                for code, (dates, summary_date, folds) in _SEED.items():
                    chain_id = await conn.fetchval(
                        "INSERT INTO chains (code) VALUES ($1) RETURNING id", code
                    )
                    if dates:
                        store_id = await conn.fetchval(
                            "INSERT INTO stores (chain_id, code) VALUES ($1, $2) "
                            "RETURNING id",
                            chain_id,
                            f"S-{code}",
                        )
                        cp_id = await conn.fetchval(
                            "INSERT INTO chain_products (chain_id, code, name) "
                            "VALUES ($1, $2, $3) RETURNING id",
                            chain_id,
                            f"P-{code}",
                            f"Product {code}",
                        )
                        for d in dates:
                            await conn.execute(
                                "INSERT INTO prices (chain_product_id, store_id, "
                                "price_date, regular_price) "
                                "VALUES ($1, $2, $3, $4)",
                                cp_id,
                                store_id,
                                d,
                                Decimal("9.99"),
                            )
                    for verdict, reason, fdate in folds:
                        await conn.execute(
                            "INSERT INTO cjena.fold_runs (chain_id, price_date, "
                            "verdict, gate_reason) VALUES ($1, $2, $3, $4)",
                            chain_id,
                            fdate,
                            verdict,
                            reason,
                        )
                    if summary_date is not None:
                        await conn.execute(
                            "INSERT INTO cjena.chain_latest_price (chain_id, "
                            "latest_price) VALUES ($1, $2)",
                            chain_id,
                            summary_date,
                        )
            finally:
                await conn.close()

        asyncio.run(_seed())
        yield prov
    finally:
        deprovision(prov)


def _freshness_logged(dsn: str):
    """Call the endpoint function against the scratch DB. Returns
    (result, succeeded_sql, failed_sql) so tests can prove WHICH path ran:
    a query that was attempted but raised (e.g. the summary query on a DB
    without the table) lands in failed_sql, not succeeded_sql."""
    succeeded: list[str] = []
    failed: list[str] = []

    async def _go():
        conn = await asyncpg.connect(dsn)
        try:

            class _DB:
                async def fetch(self, sql, *args, set_config=()):
                    try:
                        for key, value in set_config:
                            await conn.execute(
                                "SELECT set_config($1, $2, false)", key, value
                            )
                        rows = await conn.fetch(sql, *args)
                    except Exception:
                        failed.append(sql)
                        raise
                    succeeded.append(sql)
                    return rows

            with mock.patch.object(v2, "_v2db", lambda: _DB()):
                return await v2.freshness()
        finally:
            await conn.close()

    result = asyncio.run(_go())
    return result, succeeded, failed


def _ran_legacy(succeeded: list[str]) -> bool:
    return any("GROUP BY" in q and "public.prices" in q for q in succeeded)


def _ran_summary(succeeded: list[str]) -> bool:
    return any("cjena.chain_latest_price" in q for q in succeeded)


def test_summary_path_is_read_not_the_prices_scan(scratch_db):
    """#168 core: the served date for sum168a is the SUMMARY's date
    (2026-12-05), not the prices max (2026-12-01). Only the summary query
    can produce 2026-12-05, and the legacy grouped scan must not run."""
    result, succeeded, _failed = _freshness_logged(scratch_db.dsn)
    by_chain = {c["chain"]: c for c in result["chains"]}

    assert by_chain["sum168a"]["latest_price_date"] == "2026-12-05"
    assert _ran_summary(succeeded)
    assert not _ran_legacy(succeeded), "legacy prices scan ran despite a seeded summary"

    # sum168b: GREATEST(summary 2026-11-20, folded 2026-11-18) = 2026-11-20;
    # the fold day is older than the price day => gate_verified false (#763).
    assert by_chain["sum168b"]["latest_price_date"] == "2026-11-20"
    assert by_chain["sum168b"]["gate_verified"] is False
    # sum168c: fold-only chain, ungated fold => date served, gate false (#61).
    assert by_chain["sum168c"]["latest_price_date"] == "2026-12-02"
    assert by_chain["sum168c"]["gate_verified"] is False
    # sum168d: no source at all => null date, null verdict.
    assert by_chain["sum168d"]["latest_price_date"] is None
    assert by_chain["sum168d"]["gate_verified"] is None


def test_empty_summary_table_falls_back_to_legacy(scratch_db):
    """The summary table EXISTS but is empty: the LEFT JOIN still yields one
    row per chain with summary_price NULL everywhere, so the endpoint must
    detect that and fall back — the served dates then come from
    public.prices exactly as before the migration (#763 preserved)."""
    _su("DELETE FROM cjena.chain_latest_price", scratch_db.database)

    result, succeeded, _failed = _freshness_logged(scratch_db.dsn)
    by_chain = {c["chain"]: c for c in result["chains"]}
    # The summary query ran (table exists) but returned no summary dates,
    # so the legacy grouped scan must have run as well.
    assert _ran_summary(succeeded)
    assert _ran_legacy(succeeded)
    # The dates are the prices maxima / fold days, not the (emptied)
    # summary's: sum168a falls back to its prices max, sum168b to its
    # folded fold day (gate_verified true — the fold passed the gate).
    assert by_chain["sum168a"]["latest_price_date"] == "2026-12-01"
    assert by_chain["sum168a"]["gate_verified"] is False
    assert by_chain["sum168b"]["latest_price_date"] == "2026-11-18"
    assert by_chain["sum168b"]["gate_verified"] is True
    assert by_chain["sum168c"]["latest_price_date"] == "2026-12-02"


def test_missing_summary_table_falls_back(scratch_db):
    """Pre-migration shape: cjena.chain_latest_price does not exist at all.
    The endpoint must degrade to the legacy query, not 500."""
    _su("DROP TABLE cjena.chain_latest_price", scratch_db.database)

    result, succeeded, failed = _freshness_logged(scratch_db.dsn)
    by_chain = {c["chain"]: c for c in result["chains"]}
    # The summary query was attempted and FAILED (no table); the legacy
    # query then ran and succeeded.
    assert not _ran_summary(succeeded)
    assert any("cjena.chain_latest_price" in q for q in failed)
    assert _ran_legacy(succeeded)
    # Identical to the pre-migration output: prices maxima and fold days.
    assert by_chain["sum168a"]["latest_price_date"] == "2026-12-01"
    assert by_chain["sum168b"]["latest_price_date"] == "2026-11-18"
    assert by_chain["sum168b"]["gate_verified"] is True


def test_migration_seeds_historical_prices_and_serves_them_without_a_scan(scratch_db):
    _su("DROP TABLE IF EXISTS cjena.chain_latest_price", scratch_db.database)
    _su(_MIGRATION.read_text(), scratch_db.database)
    _su(
        f"GRANT SELECT ON cjena.chain_latest_price TO {scratch_db.role}",
        scratch_db.database,
    )
    seeded = _su(
        "SELECT c.code, clp.latest_price FROM cjena.chain_latest_price clp "
        "JOIN public.chains c ON c.id = clp.chain_id ORDER BY c.code",
        scratch_db.database,
    )

    async def _legacy_triples():
        conn = await asyncpg.connect(scratch_db.dsn)
        try:
            legacy = await conn.fetch(v2._FRESHNESS_LEGACY_SQL)
            return {r["code"]: (r["latest_date"], r["gate_verified"]) for r in legacy}
        finally:
            await conn.close()

    legacy_triples = asyncio.run(_legacy_triples())

    result, succeeded, failed = _freshness_logged(scratch_db.dsn)
    assert not failed
    assert _ran_summary(succeeded)
    assert not _ran_legacy(succeeded), (
        "migration left freshness on the legacy prices scan"
    )
    assert seeded.splitlines() == ["sum168a|2026-12-01", "sum168b|2026-11-17"]
    assert result["chains"], "endpoint returned no chains"
    for entry in result["chains"]:
        code = entry["chain"]
        expected_date, expected_gate = legacy_triples[code]
        served_date = entry["latest_price_date"]
        served_gate = entry["gate_verified"]
        assert served_date == (expected_date.isoformat() if expected_date else None), (
            f"{code}: summary path date {served_date} != legacy {expected_date}"
        )
        assert served_gate is expected_gate, (
            f"{code}: summary path gate {served_gate} != legacy {expected_gate}"
        )


def test_migration_repairs_partial_summary_without_lowering_newer_date(scratch_db):
    _su(
        "DELETE FROM cjena.chain_latest_price "
        "WHERE chain_id = (SELECT id FROM public.chains WHERE code = 'sum168a')",
        scratch_db.database,
    )
    _su(_MIGRATION.read_text(), scratch_db.database)
    _su(_MIGRATION.read_text(), scratch_db.database)

    result, succeeded, failed = _freshness_logged(scratch_db.dsn)
    assert not failed
    assert _ran_summary(succeeded)
    assert not _ran_legacy(succeeded)
    by_chain = {entry["chain"]: entry for entry in result["chains"]}
    assert by_chain["sum168a"]["latest_price_date"] == "2026-12-01"
    assert by_chain["sum168b"]["latest_price_date"] == "2026-11-20"
