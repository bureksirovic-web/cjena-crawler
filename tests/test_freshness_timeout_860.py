"""Regression tests for cjena-hr#860 (S2, demo-critical):
GET /v2/freshness/ HTTP 500 from the 2 s statement_timeout.

Symptom
-------
``GET /v2/freshness/`` returned HTTP 500 (~2.0-2.2 s, consistent) on the
live deployment: the ``public.prices`` side of the freshness aggregate is a
full-table GROUP BY over ~45.7M rows (measured 2026-12-08: 45,677,879 rows)
that needs ~4.5 s (measured live: 4567.9 ms) and is therefore canceled by
the pool's 2 s ``statement_timeout`` (SQLSTATE 57014) before it completes.
This broke GOAL F10 "36 of 36" and the family-tester demo (reproduced 3/3).

Fix (this lane)
---------------
A PER-ENDPOINT statement-timeout override for /v2/freshness/ ONLY, using
the SAME mechanism the search endpoint uses for its #166/#619 threshold
override: ``ReadOnlyDatabase.fetch`` applies ``set_config(..., true)``
entries inside a transaction that is ALWAYS rolled back
(service/db/ro.py), so the raised budget can never leak to the next query
on the same pooled connection. The freshness router passes
``statement_timeout=15000`` (~3.3x the measured 4.5 s) for that one query;
the GLOBAL 2 s default (``V2_STATEMENT_TIMEOUT_MS``) is untouched for every
other endpoint. Mirroring the #822 search pattern, a still-cancelled
aggregate degrades to an empty envelope with an additive ``degraded`` flag
instead of a hard 500.

How these tests stay non-vacuous and non-flaky
----------------------------------------------
The override VALUE and its WIRING are pinned deterministically with fake
DBs (no timing, no data volume). The MECHANISM is proven against a real
scratch database with a forced cancellation (``pg_sleep`` under a tiny
pool budget), so the "raised timeout actually applies" claim is genuine.
The DB-backed tests SKIP without a local postgres unless
``CJENA_REQUIRE_DB=1`` (fail-closed rig mode, R6).

Falsification
-------------
Revert the ``set_config=_freshness_set_config()`` argument in
``service/routers/v2.py`` and ``test_freshness_endpoint_passes_the_override``
+ ``test_override_value_exceeds_the_global_default`` FAIL (the override is
absent). Remove the ``try/except QueryCanceledError`` and
``test_timeout_degrades_to_empty_envelope`` FAILS (the cancellation
propagates as a 500 instead of a degraded 200). Break the ro.py rollback and
``test_override_does_not_leak_to_next_query`` FAILS.
"""

from __future__ import annotations

import asyncio
import datetime as dt

import pytest
from asyncpg import PostgresError, QueryCanceledError

from tests._db_provision import (
    deprovision,
    provision_scratch,
    require_local_postgres,
)

# The raised budget the fix must apply, and the global default it must NOT
# change. Kept here as literals (not imported from the router) so the test
# fails if either value drifts.
_RAISED_MS = 15000
_GLOBAL_DEFAULT_MS = 2000


# --------------------------------------------------------------------------
# 1. The override value + wiring (no DB) — the core regression guards
# --------------------------------------------------------------------------


def test_override_value_exceeds_the_global_default():
    """Core guard: the freshness override is a statement_timeout entry set to
    the raised budget, and that budget EXCEEDS the global 2 s default (the
    bug is that 2 s is too small for this aggregate). If the override is
    removed or set back to <=2000, the aggregate times out again (#860)."""
    from service.config import settings
    from service.routers.v2 import _freshness_set_config

    entries = _freshness_set_config()
    assert entries == (("statement_timeout", str(_RAISED_MS)),), (
        f"freshness must override statement_timeout to {_RAISED_MS} ms, got {entries}"
    )
    # The raised budget must be strictly larger than the global default, and
    # the global default itself must still be the historic 2 s (the fix is
    # per-endpoint, NOT a global change).
    assert settings.v2_statement_timeout_ms == _GLOBAL_DEFAULT_MS
    assert _RAISED_MS > settings.v2_statement_timeout_ms


def test_override_never_lowers_the_global_default(monkeypatch):
    """``max`` semantics: if an operator RAISES the global default above the
    freshness budget, freshness runs at the larger value (the override never
    LOWERS a query below the pool default)."""
    from service.config import settings
    from service.routers.v2 import _freshness_set_config

    monkeypatch.setattr(settings, "v2_statement_timeout_ms", 30000)
    entries = _freshness_set_config()
    assert entries == (("statement_timeout", "30000"),), entries


def test_freshness_endpoint_passes_the_override(monkeypatch):
    """Wiring guard (no DB): GET /v2/freshness/ must hand the statement_timeout
    override to the DB for its aggregate query, and the SQL must be the
    freshness aggregate (not some other endpoint's query). Reverting the
    ``set_config=`` argument makes this FAIL (override absent)."""
    import service.routers.v2 as v2mod

    seen: list[dict] = []

    class RecordingDB:
        async def fetch(self, sql, *args, **kwargs):
            seen.append({"sql": sql, **kwargs})
            return []

    monkeypatch.setattr(v2mod, "_v2db", lambda: RecordingDB())

    async def run():
        return await v2mod.freshness()

    asyncio.run(run())
    assert len(seen) == 1, f"freshness must issue exactly one query, got {seen}"
    assert seen[0].get("set_config") == (("statement_timeout", str(_RAISED_MS)),), (
        f"freshness query must carry the raised statement_timeout, got {seen[0]}"
    )
    # The query is the freshness aggregate (it groups prices by chain).
    assert "public.prices" in seen[0]["sql"], seen[0]["sql"]
    assert "GROUP BY" in seen[0]["sql"], seen[0]["sql"]


def test_timeout_degrades_to_empty_envelope(monkeypatch):
    """#822 pattern: if the aggregate is STILL canceled even with the raised
    budget, the endpoint degrades to an empty envelope with ``degraded: true``
    instead of raising (which would surface as HTTP 500). Removing the
    ``try/except QueryCanceledError`` makes this FAIL (cancellation propagates).
    """
    import service.routers.v2 as v2mod

    class CancellingDB:
        async def fetch(self, sql, *args, **kwargs):
            raise QueryCanceledError("canceling statement due to statement timeout")

    monkeypatch.setattr(v2mod, "_v2db", lambda: CancellingDB())

    async def run():
        return await v2mod.freshness()

    body = asyncio.run(run())
    assert body.get("degraded") is True, body
    assert body["chains"] == [], body
    assert body["latest_price_date"] is None, body


def test_genuine_db_error_still_raises(monkeypatch):
    """Specificity guard (mirrors #822): only ``QueryCanceledError``
    (statement_timeout) degrades. A genuine DB error must still propagate
    (-> HTTP 500), not be swallowed into a degraded 200."""
    import service.routers.v2 as v2mod

    class ErrorDB:
        async def fetch(self, sql, *args, **kwargs):
            raise PostgresError("simulated backend failure")

    monkeypatch.setattr(v2mod, "_v2db", lambda: ErrorDB())

    async def run():
        return await v2mod.freshness()

    with pytest.raises(PostgresError):
        asyncio.run(run())


def test_legacy_fake_db_without_set_config_still_works(monkeypatch):
    """Back-compat guard: duck-typed test doubles written against the
    pre-#166 ``ReadOnlyDatabase.fetch`` signature (no ``set_config``
    parameter — e.g. tests/test_freshness_36of36.py::_DB) must keep working.
    The router's TypeError fallback retries without the override, so the
    endpoint answers from real rows instead of crashing on the kwarg."""
    import service.routers.v2 as v2mod

    class LegacyDB:
        """fetch() has NO set_config parameter (old signature)."""

        async def fetch(self, sql, *args):
            # One chain with a price date, so the response is non-empty.
            return [
                {
                    "code": "konzum",
                    "latest_date": dt.date(2026, 12, 7),
                    "gate_verified": True,
                }
            ]

    monkeypatch.setattr(v2mod, "_v2db", lambda: LegacyDB())

    async def run():
        return await v2mod.freshness()

    body = asyncio.run(run())
    # A normal (non-degraded) response carries no "degraded" key at all.
    assert "degraded" not in body, body
    assert len(body["chains"]) == 1, body
    assert body["chains"][0]["chain"] == "konzum", body


# --------------------------------------------------------------------------
# 2. Mechanism proof against a real database (skipped without postgres)
# --------------------------------------------------------------------------


@pytest.fixture(scope="module")
def scratch_db():
    """A fresh scratch DB (no schema needed — only pg_sleep is run)."""
    require_local_postgres()
    prov = provision_scratch(with_schema=False)
    try:
        yield prov
    finally:
        deprovision(prov)


def test_override_actually_raises_the_timeout_on_real_db(scratch_db):
    """MECHANISM proof (real DB, deterministic): under a tiny pool
    ``statement_timeout`` (100 ms), a 1 s statement is CANCELED by default —
    but when the SAME pool runs it with the freshness override
    (``statement_timeout=15000``) applied via ``set_config``, it COMPLETES.
    This is exactly the path /v2/freshness/ now takes: the 4.5 s aggregate
    was canceled at the 2 s pool default and must run under the raised
    per-endpoint budget."""
    from service.db.ro import ReadOnlyDatabase
    from service.routers.v2 import _freshness_set_config

    async def run():
        # Pool budget of 100 ms: every statement is canceled unless raised.
        db = ReadOnlyDatabase(scratch_db.dsn, statement_timeout_ms=100)
        await db.connect()
        try:
            # Control: WITHOUT the override, a 1 s statement is canceled.
            with pytest.raises(QueryCanceledError):
                await db.fetch("SELECT pg_sleep(1)")
            # Fix: WITH the freshness override, the same 1 s statement runs.
            rows = await db.fetch(
                "SELECT pg_sleep(1)", set_config=_freshness_set_config()
            )
            assert len(rows) == 1, rows
        finally:
            await db.close()

    asyncio.run(run())


def test_override_does_not_leak_to_next_query(scratch_db):
    """The ro.py contract: ``set_config(..., true)`` entries live inside a
    transaction that is ALWAYS rolled back, so the raised timeout must NOT
    persist on the pooled connection. After a raised query, the NEXT plain
    query must still be canceled by the tiny pool budget — proving the
    override is transaction-local, exactly like the #166/#619 threshold
    override."""
    from service.db.ro import ReadOnlyDatabase
    from service.routers.v2 import _freshness_set_config

    async def run():
        db = ReadOnlyDatabase(scratch_db.dsn, statement_timeout_ms=100, min_size=1)
        await db.connect()
        try:
            # Run a query WITH the override (would complete under 15 s).
            await db.fetch("SELECT pg_sleep(0.05)", set_config=_freshness_set_config())
            # The override must not leak: a 1 s statement AFTER the raised
            # query is canceled again by the 100 ms pool default.
            with pytest.raises(QueryCanceledError):
                await db.fetch("SELECT pg_sleep(1)")
        finally:
            await db.close()

    asyncio.run(run())


# --------------------------------------------------------------------------
# 3. End-to-end against the seeded test DB (skipped without a DSN)
# --------------------------------------------------------------------------


def test_freshness_answers_200_without_degraded(client):
    """End-to-end smoke: GET /v2/freshness/ answers 200 through the real HTTP
    endpoint on the seeded test DB, and a normal (non-timed-out) response
    carries NO ``degraded`` key — the additive key stays absent so the
    response shape is byte-identical to the pre-#860 shape (#822 contract).
    The test DB is smaller than live, so this is a wiring smoke test, not the
    timing proof (section 2 is that)."""
    r = client.get("/v2/freshness/")
    assert r.status_code == 200, (r.status_code, r.text)
    body = r.json()
    assert "degraded" not in body, body
    assert "chains" in body, body
