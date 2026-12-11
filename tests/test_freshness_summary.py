"""RC5-T7 (issue #291): GET /v2/freshness/ has a BOUNDED, fallback-free
contract, pinned here.

The contract (Astra amendment, overrides the Fable spec wherever they
differ):

1. The summary read (cjena.chain_latest_price) runs under a
   transaction-local statement_timeout of ~1 s (the ro.py set_config
   override mechanism already used in this file's endpoint).
2. If that read is canceled/times out (QueryCanceledError) -> 503 with
   header ``Retry-After: 60``. NO legacy grouped-scan fallback.
3. If cjena.chain_latest_price is missing (UndefinedTableError /
   InsufficientPrivilegeError) OR present-but-empty -> 200 with the
   honest empty shape {"generated_at": <today iso>, "latest_price_date":
   null, "chains": []}. NOT 503, NOT a legacy fallback.
4. At app startup, an explicit hook in service/db/schema_ready.py logs
   ERROR when cjena.chain_latest_price is missing or empty.
5. The legacy grouped scan (_FRESHNESS_LEGACY_SQL, 10 s timeout) is dead
   code, while the #763 GREATEST(folded fold day, newest price day) and
   #61 gate_verified semantics are PRESERVED on the summary path.

Timeout tests force GENUINE cancellations (``pg_sleep(1)`` under a 50 ms
transaction-local statement_timeout — the tests/test_search_timeout_1210.py
mechanism), so the 503 path is proven against a real asyncpg
QueryCanceledError, not only a mocked one.

DB tests SKIP without local postgres unless CJENA_REQUIRE_DB=1 (visible
skip, R6); the no-DB tests (injected exceptions, dead-code pin) always run.

cjena.chain_latest_price here mirrors service/db/migrations/
2026-12-08_chain_latest_price.sql (chain_id PK -> public.chains(id),
latest_price date NOT NULL). Destructive steps run as the postgres
superuser via _su: the private role does not own the tables.
"""

import asyncio
import logging
from datetime import date
from decimal import Decimal
from pathlib import Path
from unittest import mock

import asyncpg
import pytest
from fastapi import HTTPException

from tests._db_provision import (
    deprovision,
    provision_scratch,
    require_local_postgres,
)
from tests.test_provenance_db import _su

import service.routers.v2 as v2
from service.db import psql
from service.db import schema_ready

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

# chain code -> (price dates, summary latest_price or None,
#                fold_runs rows as (verdict, gate_reason, date)).
# sum291a: the summary carries a date public.prices does NOT (2026-12-05 vs
#   2026-12-01) — the only way the endpoint can serve 2026-12-05 is by
#   reading the summary.
# sum291b: the summary is newer than both its historical price and gated fold.
# sum291c: fold-only chain, ungated fold day, no summary row.
# sum291d: no prices, no summary, no fold => null date.
_SEED = {
    "sum291a": ([date(2026, 12, 1), date(2026, 11, 30)], date(2026, 12, 5), []),
    "sum291b": (
        [date(2026, 11, 17)],
        date(2026, 11, 20),
        [("folded", "gate passed", date(2026, 11, 18))],
    ),
    "sum291c": (
        [],
        None,
        [("folded", "folded (A1 NOT enforced)", date(2026, 12, 2))],
    ),
    "sum291d": ([], None, []),
}


def _empty_shape() -> dict:
    """The honest empty shape the endpoint must serve (contract item 3).
    Built per call so a midnight boundary between import and assertion
    cannot flap."""
    return {
        "generated_at": date.today().isoformat(),
        "latest_price_date": None,
        "chains": [],
    }


@pytest.fixture
def scratch_db():
    """Per-run scratch DB with public schema + fold_runs + the summary
    table, seeded per _SEED."""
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


@pytest.fixture
def current_schema_db():
    """A scratch DB whose public schema is CURRENT per schema_ready's
    REQUIRED set (psql.sql + the #177 geo columns + the pinned
    immutable_unaccent search_path) but WITHOUT cjena.chain_latest_price.
    Used for the startup-wiring tests."""
    require_local_postgres()
    prov = provision_scratch(with_schema=True)
    try:
        _su(
            Path(
                Path(__file__).resolve().parents[1] / "service/db/geo_migration_177.sql"
            ).read_text(),
            prov.database,
        )
        _su(
            "ALTER FUNCTION public.immutable_unaccent(text) "
            "SET search_path = public, pg_catalog",
            prov.database,
        )
        # psql.sql's own CREATE INDEX for the trigram index fails on fresh
        # databases (the documented untyped-'unaccent' quirk, tolerated by
        # provision_scratch); with the search_path pinned above it creates
        # cleanly. Without it the fixture DB is one index short of
        # schema_ready's REQUIRED set and assert_schema_current would raise.
        _su(
            """
CREATE INDEX IF NOT EXISTS idx_chain_products_name_trgm
  ON chain_products USING gin (lower(immutable_unaccent(name || ' ' ||
    CASE WHEN lower(immutable_unaccent(COALESCE(brand, '')))
         IN ('no brand', 'nema brend') THEN ''
         ELSE COALESCE(brand, '') END)) gin_trgm_ops);
""",
            prov.database,
        )
        # Make sure the summary table is absent (it is: only psql.sql + the
        # geo migration ran), but assert it so a future provisioning change
        # that creates it fails loud here instead of silently changing what
        # the wiring test proves.
        present = _su(
            "SELECT count(*) FROM pg_class c JOIN pg_namespace n "
            "ON n.oid = c.relnamespace "
            "WHERE n.nspname = 'cjena' AND c.relname = 'chain_latest_price'",
            prov.database,
        ).strip()
        assert present == "0", "fixture DB unexpectedly has cjena.chain_latest_price"
        yield prov
    finally:
        deprovision(prov)


# ---------------------------------------------------------------------------
# Endpoint call helpers
# ---------------------------------------------------------------------------


class _RecordingDB:
    """Wraps a real asyncpg connection; records every fetch attempt so
    tests can prove WHICH path ran (a query that was attempted but raised
    lands in ``failed``, not ``succeeded``) and what statement_timeout
    override the endpoint asked for."""

    def __init__(self, conn: asyncpg.Connection):
        self._conn = conn
        self.succeeded: list[str] = []
        self.failed: list[str] = []
        self.timeout_overrides: list[tuple[str, str]] = []

    async def fetch(self, sql, *args, set_config=()):
        self.timeout_overrides.extend(set_config)
        try:
            for key, value in set_config:
                await self._conn.execute("SELECT set_config($1, $2, false)", key, value)
            rows = await self._conn.fetch(sql, *args)
        except Exception:
            self.failed.append(sql)
            raise
        self.succeeded.append(sql)
        return rows


class _TimeoutInjectingDB(_RecordingDB):
    """Forces a GENUINE QueryCanceledError on the summary read: the probe
    runs ``pg_sleep(1)`` under a 50 ms transaction-local
    statement_timeout, exactly the tests/test_search_timeout_1210.py
    mechanism. The endpoint's own query is never executed — the probe's
    cancellation IS the cancellation the endpoint must handle."""

    async def fetch(self, sql, *args, set_config=()):
        if "cjena.chain_latest_price" in sql:
            try:
                async with self._conn.transaction():
                    await self._conn.execute(
                        "SELECT set_config('statement_timeout', '50ms', true)"
                    )
                    await self._conn.fetch("SELECT pg_sleep(1)")
            except asyncpg.exceptions.QueryCanceledError:
                self.failed.append(sql)
                raise
        return await super().fetch(sql, *args, set_config=set_config)


def _call_endpoint(dsn: str, *, db_factory=None):
    """Call v2.freshness() against a real DB. Returns
    (outcome, db) where outcome is the response dict OR the raised
    HTTPException/other exception instance, and db is the recording wrapper
    (None when the raw factory was used)."""
    recorded: list[_RecordingDB] = []

    async def _go():
        conn = await asyncpg.connect(dsn)
        try:
            wrapper = (db_factory or _RecordingDB)(conn)
            recorded.append(wrapper)
            with mock.patch.object(v2, "_v2db", lambda: wrapper):
                try:
                    return await v2.freshness()
                except Exception as exc:  # HTTPException included
                    return exc
        finally:
            await conn.close()

    outcome = asyncio.run(_go())
    return outcome, (recorded[0] if recorded else None)


# ---------------------------------------------------------------------------
# 1. Timeout -> 503 + Retry-After: 60, no legacy scan (contract item 2)
# ---------------------------------------------------------------------------


def test_summary_read_timeout_is_503_with_retry_after_60(scratch_db):
    """A canceled summary read (GENUINE QueryCanceledError via pg_sleep
    under a 50 ms timeout) must surface as 503 with Retry-After: 60 — and
    NO second query may run: the legacy grouped scan is gone."""
    outcome, db = _call_endpoint(scratch_db.dsn, db_factory=_TimeoutInjectingDB)
    assert isinstance(outcome, HTTPException), (
        f"expected HTTPException(503), got {outcome!r}"
    )
    assert outcome.status_code == 503
    assert outcome.headers["Retry-After"] == "60"
    # Exactly ONE endpoint query was attempted: the summary read that was
    # canceled. No fallback query followed.
    assert len(db.succeeded) + len(db.failed) == 1
    assert "cjena.chain_latest_price" in db.failed[0]


def test_injected_cancellation_alone_drives_the_503():
    """No-DB proof of the same contract: a QueryCanceledError from the
    summary fetch yields 503 + Retry-After: 60 and exactly one fetch
    attempt (no legacy scan), under a ~1 s statement_timeout override."""

    class _CancelDB:
        def __init__(self):
            self.calls: list[tuple[str, tuple]] = []

        async def fetch(self, sql, *args, set_config=()):
            self.calls.append((sql, tuple(set_config)))
            raise asyncpg.exceptions.QueryCanceledError(
                "canceling statement due to statement timeout"
            )

    stub = _CancelDB()
    with mock.patch.object(v2, "_v2db", lambda: stub):
        with pytest.raises(HTTPException) as excinfo:
            asyncio.run(v2.freshness())
    assert excinfo.value.status_code == 503
    assert excinfo.value.headers == {"Retry-After": "60"}
    assert len(stub.calls) == 1, "a fallback query ran after the cancellation"
    sql, overrides = stub.calls[0]
    assert "cjena.chain_latest_price" in sql
    timeouts = [v for k, v in overrides if k == "statement_timeout"]
    assert timeouts, "the summary read carries no statement_timeout override"
    assert all(0 < int(t.rstrip("ms")) <= 1000 for t in timeouts), (
        f"the summary read is not bounded to ~1 s: {overrides}"
    )


def test_only_cancellation_maps_to_503_other_errors_stay_500():
    """Specificity guard: the 503 catch is narrow. A genuine error that is
    NOT a statement cancellation (PostgresError parent) must NOT be turned
    into 503 — it propagates and FastAPI renders it as 500."""

    class _BoomDB:
        async def fetch(self, sql, *args, set_config=()):
            raise asyncpg.PostgresError("connection was closed")

    with mock.patch.object(v2, "_v2db", lambda: _BoomDB()):
        with pytest.raises(asyncpg.PostgresError):
            asyncio.run(v2.freshness())


# ---------------------------------------------------------------------------
# 2/3. Missing or empty summary -> 200 honest empty shape (contract item 3)
# ---------------------------------------------------------------------------


def test_missing_summary_table_is_honest_empty_200_injected():
    """UndefinedTableError and InsufficientPrivilegeError from the summary
    read must both yield the honest empty shape (200), never a fallback."""
    for exc in (
        asyncpg.exceptions.UndefinedTableError(
            'relation "cjena.chain_latest_price" does not exist'
        ),
        asyncpg.exceptions.InsufficientPrivilegeError("permission denied"),
    ):

        class _MissingDB:
            def __init__(self):
                self.calls = 0

            async def fetch(self, sql, *args, set_config=()):
                self.calls += 1
                raise exc

        stub = _MissingDB()
        with mock.patch.object(v2, "_v2db", lambda: stub):
            result = asyncio.run(v2.freshness())
        assert result == _empty_shape()
        assert stub.calls == 1, "a fallback query ran after the missing table"


def test_empty_summary_table_is_honest_empty_200_injected():
    """Present-but-unseeded summary (every summary_price NULL): the
    endpoint must return the honest empty shape, NOT fall back."""
    rows = [
        {
            "code": code,
            "latest_date": None,
            "summary_price": None,
            "gate_verified": None,
        }
        for code in _SEED
    ]

    class _EmptyDB:
        def __init__(self):
            self.calls = 0

        async def fetch(self, sql, *args, set_config=()):
            self.calls += 1
            return rows

    stub = _EmptyDB()
    with mock.patch.object(v2, "_v2db", lambda: stub):
        result = asyncio.run(v2.freshness())
    assert result == _empty_shape()
    assert stub.calls == 1, "a fallback query ran for an empty summary table"


def test_missing_summary_table_on_real_db_is_honest_empty_200(scratch_db):
    """Pre-migration shape on a real DB: cjena.chain_latest_price does not
    exist. The endpoint must serve the honest empty shape (200), not a
    legacy fallback."""
    _su("DROP TABLE cjena.chain_latest_price", scratch_db.database)
    outcome, db = _call_endpoint(scratch_db.dsn)
    assert outcome == _empty_shape(), (
        f"expected the honest empty shape, got {outcome!r}"
    )
    # The summary query was attempted and FAILED (no table); nothing else
    # ran — there is no fallback to run.
    assert not db.succeeded
    assert any("cjena.chain_latest_price" in q for q in db.failed)


def test_empty_summary_table_on_real_db_is_honest_empty_200(scratch_db):
    """The summary table EXISTS but is empty on a real DB: the honest empty
    shape (200), no fallback."""
    _su("DELETE FROM cjena.chain_latest_price", scratch_db.database)
    outcome, db = _call_endpoint(scratch_db.dsn)
    assert outcome == _empty_shape(), (
        f"expected the honest empty shape, got {outcome!r}"
    )
    assert db.succeeded, "the summary query should have run (table exists)"
    assert not db.failed


# ---------------------------------------------------------------------------
# 4. Startup hook in schema_ready.py logs ERROR (contract item 4)
# ---------------------------------------------------------------------------


def _run_startup_hook(dsn: str, caplog):
    async def _go():
        conn = await asyncpg.connect(dsn)
        try:
            return await schema_ready.warn_chain_latest_price_startup(conn)
        finally:
            await conn.close()

    with caplog.at_level(logging.ERROR, logger="service.db.schema_ready"):
        status = asyncio.run(_go())
    errors = [
        r.getMessage()
        for r in caplog.records
        if r.levelno >= logging.ERROR and "chain_latest_price" in r.getMessage()
    ]
    return status, errors


def test_startup_hook_logs_error_when_summary_table_missing(current_schema_db, caplog):
    status, errors = _run_startup_hook(current_schema_db.dsn, caplog)
    assert status == "missing"
    assert errors, "the startup hook logged no ERROR for a missing summary table"


def test_startup_hook_logs_error_when_summary_table_empty(scratch_db, caplog):
    _su("DELETE FROM cjena.chain_latest_price", scratch_db.database)
    status, errors = _run_startup_hook(scratch_db.dsn, caplog)
    assert status == "empty"
    assert errors, "the startup hook logged no ERROR for an empty summary table"


def test_startup_hook_is_silent_when_summary_table_seeded(scratch_db, caplog):
    status, errors = _run_startup_hook(scratch_db.dsn, caplog)
    assert status == "ok"
    assert not errors, "the startup hook logged an ERROR for a seeded summary table"


def test_startup_hook_runs_from_assert_schema_current(current_schema_db, caplog):
    """Wiring proof: schema_ready's startup entry point
    (assert_schema_current — the function create_tables() invokes at app
    startup) runs the freshness hook: with the summary table missing, the
    ERROR is logged even though the rest of the schema is current."""

    async def _go():
        conn = await asyncpg.connect(current_schema_db.dsn)
        try:
            # The schema is current (fixture), so this must NOT raise;
            # the hook must still log the missing summary table.
            await schema_ready.assert_schema_current(conn)
        finally:
            await conn.close()

    with caplog.at_level(logging.ERROR, logger="service.db.schema_ready"):
        asyncio.run(_go())  # must not raise SchemaNotCurrent
    errors = [
        r.getMessage()
        for r in caplog.records
        if r.levelno >= logging.ERROR and "chain_latest_price" in r.getMessage()
    ]
    assert errors, "assert_schema_current did not run the freshness startup hook"


def test_startup_hook_fires_on_happy_path_when_summary_missing(
    current_schema_db, caplog
):
    """Luna FIX on PR #366 (full diff, head 82431cb): the freshness startup
    hook must ALSO fire on the COMMON startup path — a normal boot where the
    connecting role HOLDS DDL rights, so ``create_tables()`` succeeds and
    never reaches ``assert_schema_current()``. Before the fix,
    ``warn_chain_latest_price_startup`` ran only from
    ``assert_schema_current()``, so on a healthy boot a missing/empty
    ``cjena.chain_latest_price`` produced NO startup ERROR (contract item 4
    was only half-wired).

    Setup: ``current_schema_db``'s private role is a UNIQUE per-run role
    (#193), so ``ALTER ROLE ... SUPERUSER`` touches nothing shared and gives
    it exactly the DDL rights ``create_tables()`` needs (CREATE EXTENSION and
    the trigram indexes). The schema is current and the summary table is
    absent (fixture guarantee), so ``create_tables()`` completes on the happy
    path — the ``psql.sql`` re-run is a clean no-op now that
    ``immutable_unaccent`` carries its own pinned ``search_path`` (the RC5-T7
    psql.sql fix) — and the hook, wired into that path, must log the ERROR."""
    _su(f"ALTER ROLE {current_schema_db.role} SUPERUSER", current_schema_db.database)

    async def _go():
        db = psql.PostgresDatabase(dsn=current_schema_db.dsn, min_size=1, max_size=2)
        await db.connect()
        try:
            await db.create_tables()
        finally:
            await db.close()

    with caplog.at_level(logging.ERROR, logger="service.db.schema_ready"):
        asyncio.run(_go())  # must not raise: the happy path succeeded
    errors = [
        r.getMessage()
        for r in caplog.records
        if r.levelno >= logging.ERROR and "chain_latest_price" in r.getMessage()
    ]
    assert errors, (
        "happy-path startup (DDL-capable role, schema current, summary table "
        "missing) logged no freshness ERROR — the hook only ran on the "
        "privilege-refused path"
    )


# ---------------------------------------------------------------------------
# 5. Legacy scan is dead code; #763/#61 semantics preserved (contract item 5)
# ---------------------------------------------------------------------------


def test_legacy_grouped_scan_is_removed_dead_code():
    assert not hasattr(v2, "_FRESHNESS_LEGACY_SQL"), (
        "the legacy grouped scan is still present as a module constant"
    )
    assert not hasattr(v2, "_FRESHNESS_STATEMENT_TIMEOUT_MS"), (
        "the 10 s legacy statement_timeout constant is still present"
    )
    # The summary read is bounded to ~1 s.
    bound = getattr(v2, "_FRESHNESS_SUMMARY_TIMEOUT_MS", None)
    assert bound is not None, "no summary statement_timeout constant found"
    assert 0 < int(str(bound).rstrip("ms")) <= 1000


def test_seeded_summary_preserves_763_and_61_semantics(scratch_db):
    """The summary path keeps the #763 GREATEST(folded fold day, newest
    price day) and #61 gate_verified semantics — pinned with explicit
    expectations per chain."""
    outcome, db = _call_endpoint(scratch_db.dsn)
    assert isinstance(outcome, dict), f"endpoint did not serve: {outcome!r}"
    by_chain = {c["chain"]: c for c in outcome["chains"]}

    # sum291a: GREATEST(no fold, summary 2026-12-05) = 2026-12-05 — a date
    # public.prices does NOT carry, so only the summary can produce it.
    # No folded day => gate_verified false (#763 prices-only rule).
    assert by_chain["sum291a"]["latest_price_date"] == "2026-12-05"
    assert by_chain["sum291a"]["gate_verified"] is False
    # sum291b: GREATEST(summary 2026-11-20, folded 2026-11-18) =
    # 2026-11-20; the fold day is older than the price day => gate false.
    assert by_chain["sum291b"]["latest_price_date"] == "2026-11-20"
    assert by_chain["sum291b"]["gate_verified"] is False
    # sum291c: fold-only chain, ungated fold => date served, gate false (#61).
    assert by_chain["sum291c"]["latest_price_date"] == "2026-12-02"
    assert by_chain["sum291c"]["gate_verified"] is False
    # sum291d: no source at all => null date, null verdict.
    assert by_chain["sum291d"]["latest_price_date"] is None
    assert by_chain["sum291d"]["gate_verified"] is None
    # The summary query ran; no grouped scan of public.prices ran anywhere.
    assert db.succeeded
    assert not any("GROUP BY" in q and "public.prices" in q for q in db.succeeded)


def test_partial_seed_with_prices_but_no_summary_row_is_honest_empty(scratch_db):
    """Luna FIX verdict on PR #366 (head 6d742835): a PARTIALLY seeded
    summary — at least one row, but a PRICES-bearing chain missing its
    summary row — must NOT silently drop that chain's prices-only date.
    The global nonempty check passes on the other chains' rows, so the
    endpoint must detect the incomplete seed with a BOUNDED probe and
    serve the honest empty shape (contract item 3 extended to partial
    seeds). sum291a has prices (2026-12-01) but its summary row is removed;
    sum291b keeps its row, so the old `any(summary_price is not None)`
    check passes and the current code serves sum291a with a null date."""
    _su(
        "DELETE FROM cjena.chain_latest_price "
        "WHERE chain_id = (SELECT id FROM public.chains WHERE code = 'sum291a')",
        scratch_db.database,
    )
    outcome, db = _call_endpoint(scratch_db.dsn)
    assert outcome == _empty_shape(), (
        f"partially seeded summary (prices-bearing chain missing its row) "
        f"did not serve the honest empty shape: {outcome!r}"
    )
    # The probe ran (bounded) and found the incomplete state; no fallback.
    assert db.succeeded, "the summary query should have run (table exists)"
    assert not db.failed


def test_complete_summary_serves_without_emptying(scratch_db):
    """Guard against the fix over-reaching: a COMPLETE summary (every
    prices-bearing chain has its row) must still serve, not empty. sum291c
    has no prices and no summary row — legitimately absent, so the probe
    must not flag it."""
    outcome, db = _call_endpoint(scratch_db.dsn)
    assert isinstance(outcome, dict), f"endpoint did not serve: {outcome!r}"
    by_chain = {c["chain"]: c for c in outcome["chains"]}
    assert by_chain["sum291a"]["latest_price_date"] == "2026-12-05"
    assert by_chain["sum291b"]["latest_price_date"] == "2026-11-20"
    assert by_chain["sum291c"]["latest_price_date"] == "2026-12-02"
    assert outcome["chains"], "a complete summary served an empty shape"
    assert not db.failed


def test_injected_incomplete_summary_is_honest_empty():
    """No-DB proof of the partial-seed contract: when the summary rows show
    a chain whose summary_price is NULL but which carries prices (the
    endpoint's bounded completeness probe reports has_prices_without_summary
    true), the endpoint must serve the honest empty shape — never silently
    drop that chain's prices-only date."""
    rows = [
        {
            "chain_id": 1,
            "code": "inc-a",
            "latest_date": None,
            "summary_price": None,
            "gate_verified": None,
        },
        {
            "chain_id": 2,
            "code": "inc-b",
            "latest_date": date(2026, 12, 5),
            "summary_price": date(2026, 12, 5),
            "gate_verified": False,
        },
    ]

    class _IncompleteDB:
        def __init__(self):
            self.calls: list[str] = []

        async def fetch(self, sql, *args, set_config=()):
            self.calls.append(sql)
            if "chain_latest_price" in sql and "has_prices_without_summary" not in sql:
                return rows  # the summary read
            # The bounded completeness probe.
            return [{"has_prices_without_summary": True}]

    stub = _IncompleteDB()
    with mock.patch.object(v2, "_v2db", lambda: stub):
        result = asyncio.run(v2.freshness())
    assert result == _empty_shape(), (
        f"an incomplete summary (prices-bearing chain missing its row) did "
        f"not serve the honest empty shape: {result!r}"
    )
    # Exactly two bounded queries: the summary read + the completeness probe.
    assert len(stub.calls) == 2, (
        f"expected the summary read + one bounded probe, got {stub.calls}"
    )
    assert any("has_prices_without_summary" in c for c in stub.calls), (
        "no bounded completeness probe ran for the partial seed"
    )


def test_injected_complete_summary_serves_without_probe_emptying():
    """Guard against the probe over-reaching (no-DB): when the completeness
    probe reports NO prices-bearing chain missing its summary row, the
    endpoint serves the summary rows unchanged."""
    rows = [
        {
            "chain_id": 1,
            "code": "ok-a",
            "latest_date": date(2026, 12, 5),
            "summary_price": date(2026, 12, 5),
            "gate_verified": False,
        },
        {
            "chain_id": 2,
            "code": "ok-b",
            "latest_date": None,
            "summary_price": None,
            "gate_verified": None,
        },
    ]

    class _CompleteDB:
        def __init__(self):
            self.calls: list[str] = []

        async def fetch(self, sql, *args, set_config=()):
            self.calls.append(sql)
            if "chain_latest_price" in sql and "has_prices_without_summary" not in sql:
                return rows
            return [{"has_prices_without_summary": False}]

    stub = _CompleteDB()
    with mock.patch.object(v2, "_v2db", lambda: stub):
        result = asyncio.run(v2.freshness())
    assert isinstance(result, dict) and result.get("chains"), (
        f"a complete summary was emptied: {result!r}"
    )
    by_chain = {c["chain"]: c for c in result["chains"]}
    assert by_chain["ok-a"]["latest_price_date"] == "2026-12-05"
    assert by_chain["ok-b"]["latest_price_date"] is None
