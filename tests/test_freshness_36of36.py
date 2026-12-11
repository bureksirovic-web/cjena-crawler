"""#763 regression: GET /v2/freshness/ must not report latest_price_date=null
for chains that have real prices in public.prices.

Root cause (confirmed by the diagnosis in cjena-hr#763): the endpoint derived
latest_price_date ONLY from ``cjena.fold_runs WHERE verdict='folded'``. Chains
whose folds landed verdict='blocked' (gate rule 7 — lidl, studenac, tommy)
have millions of rows in ``public.prices`` but no folded fold_runs row, so
they reported ``latest_price_date: null`` while /v2/search/ served their
prices fine.

The fix derives latest_price_date from the actual published price data
(``public.prices`` via ``chain_products`` — the same source /v2/search/ uses)
and keeps ``gate_verified`` from ``fold_runs`` (verification status of the
served date, unchanged semantics).

The mechanism tests use the project's per-run scratch-DB provisioner
(tests/_db_provision.py, issue #193 pattern): a unique database + private
role per run, never the live cjena DB. They SKIP without a local postgres
unless ``CJENA_REQUIRE_DB=1`` (fail-closed rig mode, R6). The acceptance
cross-check (every /v2/chains/ chain dated in /v2/freshness/) runs against
the shared seeded test DB via the session ``client`` fixture instead.

``cjena.fold_runs`` here is a minimal table mirroring service/db/cjena_schema.sql
(the columns the endpoint reads: chain_id, price_date, verdict, gate_reason —
PK and the verdict CHECK included). Loading the full cjena schema is heavier
than this regression needs; the endpoint touches only these columns.

RC5-T7 (issue #291): the endpoint reads cjena.chain_latest_price ONLY — the
legacy grouped-scan fallback is gone — so the scratch DB carries a minimal
mirror of that table too, seeded with each chain's newest price date (the
migration 2026-12-08_chain_latest_price.sql's own seed shape). The shared-DB
acceptance cross-check below seeds cjena.chain_latest_price in cjena_api_test
the same idempotent way (cjena_rw; cred decrypted at runtime, never written).
"""

import asyncio
import os
import subprocess
from datetime import date
from decimal import Decimal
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

# Minimal fold_runs mirror of service/db/cjena_schema.sql (endpoint-read
# columns only; see module docstring).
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

# Minimal cjena.chain_latest_price mirror of the migration
# service/db/migrations/2026-12-08_chain_latest_price.sql (same DDL). RC5-T7
# (#291): the endpoint reads this table ONLY — the legacy grouped scan of
# public.prices is gone — so a scratch DB without it would exercise the
# honest-empty-shape branch, not the #763 behavior under test.
_SUMMARY_DDL = """
CREATE TABLE IF NOT EXISTS cjena.chain_latest_price (
    chain_id integer PRIMARY KEY REFERENCES public.chains (id),
    latest_price date NOT NULL
);
"""

# The migration's own seed shape: each chain's newest price date.
_SUMMARY_SEED_SQL = """
INSERT INTO cjena.chain_latest_price (chain_id, latest_price)
SELECT cp.chain_id, MAX(p.price_date)
FROM public.prices p
JOIN public.chain_products cp ON cp.id = p.chain_product_id
GROUP BY cp.chain_id
"""

# chain code -> (price dates, fold_runs rows as (verdict, gate_reason)).
# 'fr36blocked' is the #763 case: real prices, fold verdict='blocked'.
_SEED = {
    "fr36blocked": (
        [date(2026, 11, 15), date(2026, 12, 1)],
        [("blocked", "gate rule 7: close ratio below threshold")],
    ),
    "fr36nofold": ([date(2026, 12, 5)], []),
    "fr36ungated": (
        [date(2026, 11, 1)],
        [("folded", "folded (A1 NOT enforced)")],
    ),
    "fr36gated": ([date(2026, 12, 7)], [("folded", "gate passed")]),
    "fr36empty": ([], []),
}


@pytest.fixture(scope="module")
def scratch_db():
    """Per-run scratch DB with the public schema + a minimal cjena.fold_runs.

    Seeded once for the whole module; the tests only read.
    """
    require_local_postgres()
    prov = provision_scratch(with_schema=True)
    try:
        # The private role needs DML on the superuser-created tables and
        # SELECT on the cjena schema (same grant pattern as
        # tests/test_backfill_provenance.py).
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
        _su(_SUMMARY_DDL, prov.database)
        _su(f"GRANT USAGE ON SCHEMA cjena TO {prov.role}", prov.database)
        _su(f"GRANT SELECT, INSERT ON cjena.fold_runs TO {prov.role}", prov.database)
        _su(
            f"GRANT SELECT ON cjena.chain_latest_price TO {prov.role}",
            prov.database,
        )

        async def _seed():
            conn = await asyncpg.connect(prov.dsn)
            try:
                for code, (dates, folds) in _SEED.items():
                    chain_id = await conn.fetchval(
                        "INSERT INTO chains (code) VALUES ($1) RETURNING id", code
                    )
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
                            "price_date, regular_price) VALUES ($1, $2, $3, $4)",
                            cp_id,
                            store_id,
                            d,
                            Decimal("9.99"),
                        )
                    for verdict, reason in folds:
                        await conn.execute(
                            "INSERT INTO cjena.fold_runs (chain_id, price_date, "
                            "verdict, gate_reason) VALUES ($1, $2, $3, $4)",
                            chain_id,
                            dates[0] if dates else date(2026, 1, 1),
                            verdict,
                            reason,
                        )
            finally:
                await conn.close()

        asyncio.run(_seed())
        # Seed the summary table AFTER the prices exist, as the migration
        # does. Runs as the superuser, so the private role needs SELECT only.
        _su(_SUMMARY_SEED_SQL, prov.database)
        yield prov
    finally:
        deprovision(prov)


def _resolve_rw_dsn() -> str | None:
    """cjena_rw DSN for the SHARED test DB; password decrypted at runtime,
    never written to a file (same cred pattern as conftest._resolve_ro_dsn
    and tests/test_fold_visibility.py). None when CJENA_V2_TEST_DSN points
    the reads at another DB — the write and read DBs must match."""
    if os.environ.get("CJENA_V2_TEST_DSN"):
        return None
    try:
        pw = subprocess.run(
            [
                "sudo",
                "-n",
                "systemd-creds",
                "decrypt",
                "/etc/cjena/importer-db-password.cred",
            ],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
    except (OSError, TimeoutError):
        return None
    if pw.returncode == 0 and pw.stdout.strip():
        db = os.environ.get("TEST_DB", "cjena_api_test")
        return f"postgresql://cjena_rw:{pw.stdout.strip()}@127.0.0.1:5432/{db}"
    return None


# Idempotent, monotone seed of cjena.chain_latest_price in the shared test
# DB — the migration 2026-12-08_chain_latest_price.sql's own upsert shape.
# RC5-T7 (#291): the endpoint reads that table ONLY; the shared cjena_api_test
# DB was migrated but never seeded, so without this the endpoint would answer
# the honest empty shape and the #763 acceptance cross-check would be vacuous.
_SHARED_SUMMARY_SEED_SQL = """
INSERT INTO cjena.chain_latest_price (chain_id, latest_price)
SELECT cp.chain_id, MAX(p.price_date)
FROM public.prices p
JOIN public.chain_products cp ON cp.id = p.chain_product_id
GROUP BY cp.chain_id
ON CONFLICT (chain_id) DO UPDATE
SET latest_price = GREATEST(
    cjena.chain_latest_price.latest_price, EXCLUDED.latest_price)
"""


@pytest.fixture
def shared_summary_seeded():
    """Ensure cjena_api_test's summary table is seeded before a test reads
    /v2/freshness/ through the shared client (RC5-T7, issue #291)."""
    dsn = _resolve_rw_dsn()
    if dsn is None:
        if os.environ.get("CJENA_REQUIRE_V2_DB") == "1":
            pytest.fail(
                "cjena_rw credential could not be decrypted (or "
                "CJENA_V2_TEST_DSN points at another DB) — refusing to pass "
                "by skipping"
            )
        pytest.skip("no cjena_rw DSN available for the shared-DB summary seed")

    async def _seed():
        conn = await asyncpg.connect(dsn)
        try:
            await conn.execute(_SHARED_SUMMARY_SEED_SQL)
        finally:
            await conn.close()

    asyncio.run(_seed())


def _freshness(dsn: str) -> dict:
    """Call the endpoint function against the scratch DB (no HTTP server)."""

    async def _go():
        conn = await asyncpg.connect(dsn)
        try:

            class _DB:
                async def fetch(self, sql, *args, set_config=()):
                    # Mirror ro.py's per-query GUC override (cjena-hr#860):
                    # apply each (key, value) on this dedicated connection so
                    # the raised statement_timeout behaves as in production.
                    for key, value in set_config:
                        await conn.execute(
                            "SELECT set_config($1, $2, false)", key, value
                        )
                    return await conn.fetch(sql, *args)

            with mock.patch.object(v2, "_v2db", lambda: _DB()):
                return await v2.freshness()
        finally:
            await conn.close()

    return asyncio.run(_go())


def test_chains_with_prices_never_report_null_date(scratch_db):
    """#763 core: every chain that has prices gets a non-null date.

    Before the fix, fr36blocked (verdict='blocked', gate rule 7) and
    fr36nofold reported latest_price_date=null despite real price rows.
    """
    result = _freshness(scratch_db.dsn)
    by_chain = {c["chain"]: c for c in result["chains"]}

    for code, (dates, _folds) in _SEED.items():
        entry = by_chain[code]
        if dates:
            assert entry["latest_price_date"] is not None, (
                f"{code} has {len(dates)} price rows but latest_price_date "
                "is null (#763 regression)"
            )
            assert entry["latest_price_date"] == max(dates).isoformat()
            assert entry["stale_days"] is not None
        else:
            assert entry["latest_price_date"] is None
            assert entry["stale_days"] is None


def test_blocked_fold_chain_reports_price_date(scratch_db):
    """The exact #763 shape: prices + verdict='blocked' fold => real date."""
    result = _freshness(scratch_db.dsn)
    entry = next(c for c in result["chains"] if c["chain"] == "fr36blocked")
    assert entry["latest_price_date"] == "2026-12-01"
    # #763 + #61 invariant: a served date always carries an explicit verdict.
    # This date comes from public.prices with no folded row behind it, so it
    # was never gate-verified => false (NOT null; null is reserved for a chain
    # with no date at all).
    assert entry["gate_verified"] is False


def test_gate_verified_semantics_unchanged(scratch_db):
    """gate_verified keeps its #61 meaning for folded days; #763 extends it so
    a served date is never un-marked: prices-only dates are false, null only
    when there is no date at all."""
    result = _freshness(scratch_db.dsn)
    by_chain = {c["chain"]: c for c in result["chains"]}
    # Ungated fold ("A1 NOT enforced" token) => false.
    assert by_chain["fr36ungated"]["gate_verified"] is False
    # Gated fold => true.
    assert by_chain["fr36gated"]["gate_verified"] is True
    # #763: prices exist but no folded row => date served, never gate-verified
    # => false (an explicit bool, per the #61 invariant that a served date
    # always carries a verdict).
    assert by_chain["fr36blocked"]["gate_verified"] is False
    assert by_chain["fr36nofold"]["gate_verified"] is False


def test_global_latest_is_max_over_price_dates(scratch_db):
    """The top-level latest_price_date is the newest price date overall."""
    result = _freshness(scratch_db.dsn)
    assert result["latest_price_date"] == "2026-12-07"  # fr36gated


def test_every_chain_in_chains_endpoint_has_a_date(client, shared_summary_seeded):
    """The #763 acceptance check against the REAL seeded test DB:

    every chain listed by GET /v2/chains/ must have a non-null
    latest_price_date in GET /v2/freshness/. Pre-fix, chains whose folds were
    verdict='blocked' reported null despite real prices; post-fix the date
    comes from GREATEST(newest folded day, newest price day), so any chain
    with at least one of the two sources is dated.
    """
    chain_codes = [c["code"] for c in client.get("/v2/chains/").json()["chains"]]
    assert chain_codes, "seeded test DB has no chains; cross-check would be vacuous"
    fresh = client.get("/v2/freshness/").json()
    by_chain = {c["chain"]: c for c in fresh["chains"]}
    undated = [
        code
        for code in chain_codes
        if by_chain.get(code, {}).get("latest_price_date") is None
    ]
    assert not undated, f"chains without latest_price_date (#763): {undated}"
    # The #61 invariant holds for every served date: a date is never paired
    # with a missing verdict.
    for entry in fresh["chains"]:
        if entry["latest_price_date"] is not None:
            assert entry["gate_verified"] is not None
