"""Registration CONSENT tests (issue #634, cjena-hr#608 consent half).

#608's consent half was unfixed: the registration consent checkbox sent by
web/app/registracija/submit-registration.ts was dropped server-side —
service/routers/users.py had no consent/consent_at field. GDPR Art. 7
requires PROVABLE consent, so the data-honesty rule here is: record what
was given, record absence honestly.

Covers, per the lane brief:
(a) consent=true persists WITH a server-side consent_at timestamp;
(b) consent=false AND consent absent both persist as ABSENT/NULL — never
    fabricated as true (and never as a stored false either: the column is
    NULL = "not recorded");
(c) existing rows are unaffected — the migration adds nullable columns with
    NO default, so pre-existing rows stay NULL (no backfill, no fabricated
    values);
plus the pre-migration degradation path (consent columns missing → row
still created, consent dropped with ONE warning naming the migration —
never a 500, never a half-store) and PII discipline (consent appears in
logs as a boolean flag only).

Runs against the SAME register-path scratch DB as test_register_contacts.py
(cjena_register_test, cjena_reg role). DSN resolution and fail-closed rules
are identical: CJENA_REG_TEST_DSN, else the systemd-creds pattern, else
skip — unless CJENA_REQUIRE_REG_DB=1, then hard failure (R6: no silent
skips).

NOTE: service.routers.users / service.main are imported INSIDE fixtures,
never at module level (see test_register_contacts.py's header note).
"""

from __future__ import annotations

import asyncio
import logging
import os
import subprocess
from datetime import datetime, timezone
from typing import cast

import asyncpg
import pytest

from service.config import settings
from service.db.reg import RegisterDatabase

# --------------------------------------------------------------------------
# Fixtures — identical resolution/fail-closed rules as test_register_contacts.py.
# --------------------------------------------------------------------------


def _resolve_reg_dsn() -> str | None:
    dsn = os.environ.get("CJENA_REG_TEST_DSN")
    if dsn:
        return dsn
    try:
        pw = subprocess.run(
            [
                "sudo",
                "-n",
                "systemd-creds",
                "decrypt",
                "/etc/cjena/reg-db-password.cred",
            ],
            capture_output=True,
            text=True,
            timeout=15,
        )
        if pw.returncode == 0 and pw.stdout.strip():
            db = os.environ.get("REG_TEST_DB", "cjena_register_test")
            role = os.environ.get("REG_TEST_ROLE", "cjena_reg")
            return f"postgresql://{role}:{pw.stdout.strip()}@127.0.0.1:5432/{db}"
    except Exception:
        pass
    return None


@pytest.fixture(autouse=True)
def _reset_registration_limiter():
    """Isolate the registration budget per test.

    service.routers.users carries a module-global 5-per-hour per-IP
    registration limiter (J2 hardening). This module issues six registration
    POSTs and earlier lanes may already have spent the shared "testclient"
    budget in the same pytest session, so without a reset the sixth POST
    429s. Reset before AND after each test — the same isolation
    test_register_contacts.py / test_users_register.py apply — leaving the
    production budget untouched.
    """
    from service.routers import users

    users._registration_limiter.reset()
    yield
    users._registration_limiter.reset()


@pytest.fixture(scope="module")
def reg_dsn() -> str:
    dsn = _resolve_reg_dsn()
    if dsn is None:
        if os.environ.get("CJENA_REQUIRE_REG_DB") == "1":
            pytest.fail(
                "CJENA_REG_TEST_DSN not set and no reg credential could be "
                "resolved — refusing to pass by skipping (R6)"
            )
        pytest.skip("no registration test DB available (set CJENA_REG_TEST_DSN)")
    return dsn


@pytest.fixture(scope="module")
def reg_client(reg_dsn, v2_dsn):
    """A TestClient whose registration pool points at the scratch DB.

    Mirrors test_register_contacts.py's reg_client: patches the ro DSNs too
    (the app lifespan connects them unconditionally), raises the rate limit,
    resets cached pools, and saves/restores every field it touches so other
    lanes' files in the same session are unaffected.
    """
    import service.main as main

    saved = (
        settings.db_dsn,
        settings.v2_db_dsn,
        settings.skip_create_tables,
        settings.reg_db_dsn,
        settings.reg_db_role,
        settings.v2_rate_limit_per_min,
        settings._db,
        settings._v2_db,
        settings._reg_db,
        main.db,
        main.v2_db,
    )
    settings.db_dsn = v2_dsn
    settings.v2_db_dsn = v2_dsn
    settings.skip_create_tables = True
    settings.reg_db_dsn = reg_dsn
    settings.reg_db_role = os.environ.get("REG_TEST_ROLE", "cjena_reg")
    settings.v2_rate_limit_per_min = 100_000
    settings._db = None
    settings._v2_db = None
    settings._reg_db = None
    main.db = settings.get_db()
    main.v2_db = settings.get_v2_db()

    from fastapi.testclient import TestClient

    with TestClient(main.app) as c:
        yield c

    (
        settings.db_dsn,
        settings.v2_db_dsn,
        settings.skip_create_tables,
        settings.reg_db_dsn,
        settings.reg_db_role,
        settings.v2_rate_limit_per_min,
        settings._db,
        settings._v2_db,
        settings._reg_db,
        main.db,
        main.v2_db,
    ) = saved


def _fetch_consent(dsn: str, user_id: int):
    async def _go():
        conn = await asyncpg.connect(dsn)
        try:
            return await conn.fetchrow(
                "SELECT consent, consent_at FROM users WHERE id = $1", user_id
            )
        finally:
            await conn.close()

    return asyncio.run(_go())


# --------------------------------------------------------------------------
# (a) consent=true persists WITH consent_at.
# --------------------------------------------------------------------------


def test_consent_true_persists_with_timestamp(reg_client, reg_dsn):
    """consent=true → 201; the stored row carries consent=true AND a
    non-NULL consent_at (GDPR Art. 7: the consent must be provable —
    a bare boolean without a time proves nothing about WHEN)."""
    before = datetime.now(timezone.utc)
    r = reg_client.post(
        "/v2/users/", json={"name": "Pristan Korisnik", "consent": True}
    )
    assert r.status_code == 201, r.text
    body = r.json()
    # Honest echo: the consent AS STORED.
    assert body["consent"] is True
    assert body["consent_stored"] is True
    row = _fetch_consent(reg_dsn, body["id"])
    assert row["consent"] is True, "consent=true not persisted"
    assert row["consent_at"] is not None, "consent_at not set — consent unprovable"
    # Server-side timestamp: within a sane window around "now" (not a
    # client-supplied value, not NULL, not in the far past/future).
    after = datetime.now(timezone.utc)
    assert before <= row["consent_at"] <= after


def test_consent_true_alongside_contacts(reg_client, reg_dsn):
    """Consent and contact details are orthogonal: both persist together."""
    r = reg_client.post(
        "/v2/users/",
        json={"name": "Kombinacija", "email": "a@b.hr", "consent": True},
    )
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["consent"] is True and body["contacts_stored"] is True

    async def _go():
        conn = await asyncpg.connect(reg_dsn)
        try:
            return await conn.fetchrow(
                "SELECT email, consent, consent_at FROM users WHERE id = $1",
                body["id"],
            )
        finally:
            await conn.close()

    row = asyncio.run(_go())
    assert row["email"] == "a@b.hr"
    assert row["consent"] is True
    assert row["consent_at"] is not None


# --------------------------------------------------------------------------
# (b) consent=false / absent persist as ABSENT/NULL — never fabricated.
# --------------------------------------------------------------------------


def test_consent_false_persists_as_null(reg_client, reg_dsn):
    """consent=false → the row stores NULL/NULL ("not recorded"), NOT
    fabricated true. The response echoes None (as stored), not False."""
    r = reg_client.post(
        "/v2/users/", json={"name": "Odbijen Pristan", "consent": False}
    )
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["consent"] is None, "response must echo the stored state (NULL)"
    row = _fetch_consent(reg_dsn, body["id"])
    assert row["consent"] is None, "consent=false fabricated into a stored value"
    assert row["consent_at"] is None


def test_consent_absent_persists_as_null(reg_client, reg_dsn):
    """Old clients that post only name (no consent key) → NULL/NULL."""
    r = reg_client.post("/v2/users/", json={"name": "Stari Klijent Bez Pristanka"})
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["consent"] is None
    assert body["consent_stored"] is True  # nothing to store → vacuously honest
    row = _fetch_consent(reg_dsn, body["id"])
    assert row["consent"] is None
    assert row["consent_at"] is None


def test_consent_null_explicit_persists_as_null(reg_client, reg_dsn):
    """An explicit consent=null means the same as absent: NULL/NULL."""
    r = reg_client.post(
        "/v2/users/", json={"name": "Eksplicitno Null", "consent": None}
    )
    assert r.status_code == 201, r.text
    row = _fetch_consent(reg_dsn, r.json()["id"])
    assert row["consent"] is None and row["consent_at"] is None


# --------------------------------------------------------------------------
# (c) existing rows unaffected — no backfill, no default fabrication.
# --------------------------------------------------------------------------


def test_migration_columns_have_no_default(reg_dsn):
    """The #634 migration adds consent/consent_at as NULLABLE columns with
    NO default: existing rows (and any INSERT that omits them) stay NULL.
    A DEFAULT false/true would fabricate a consent that was never given."""

    async def _go():
        conn = await asyncpg.connect(reg_dsn)
        try:
            return await conn.fetch(
                "SELECT column_name, is_nullable, column_default "
                "FROM information_schema.columns "
                "WHERE table_schema = 'public' AND table_name = 'users' "
                "AND column_name IN ('consent', 'consent_at')"
            )
        finally:
            await conn.close()

    rows = asyncio.run(_go())
    assert len(rows) == 2, "consent/consent_at columns missing — migration not applied"
    for row in rows:
        assert row["is_nullable"] == "YES", row["column_name"]
        assert row["column_default"] is None, (
            f"{row['column_name']} has a default — existing rows would be "
            "fabricated instead of staying NULL"
        )


def test_existing_rows_keep_null_consent(reg_client, reg_dsn):
    """Rows registered without consent (the pre-#634 shape) keep NULL:
    the migration does not touch existing rows. Sanity invariant over the
    whole table: every row that HAS consent must have it paired with a
    timestamp (no consent without provable time)."""

    async def _go2():
        conn = await asyncpg.connect(reg_dsn)
        try:
            return await conn.fetchval(
                "SELECT count(*) FROM users "
                "WHERE consent IS TRUE AND consent_at IS NULL"
            )
        finally:
            await conn.close()

    assert asyncio.run(_go2()) == 0, "a stored consent lacks its timestamp"


# --------------------------------------------------------------------------
# Pre-migration degradation (columns missing): drop, warn, never error.
# --------------------------------------------------------------------------


def test_missing_consent_columns_degrades_not_errors(monkeypatch, caplog):
    """Pre-#634 schema: row still created, consent dropped + ONE warning.

    Falsification: if insert_user raised or errored on missing consent
    columns, registration would 500 on a pre-migration deployment.
    """
    # "pw" is the repo's allowlisted DSN placeholder (.gitleaks.toml); this
    # DSN is never connected to — the fake pool below stands in for it.
    db = RegisterDatabase("postgresql://unused:pw@127.0.0.1:1/unused")
    db._consent_columns = False  # pretend the probe found no columns
    calls = {"n": 0}

    class _FakeConn:
        async def fetchrow(self, sql, *args):
            calls["n"] += 1
            assert "consent" not in sql, "consent columns referenced despite absence"
            import datetime as _dt

            return {
                "id": 634634,
                "created_at": _dt.datetime(2026, 12, 8, 3, 0, tzinfo=_dt.timezone.utc),
            }

    class _FakePool:
        def acquire(self):
            conn = _FakeConn()

            class _Ctx:
                async def __aenter__(self):
                    return conn

                async def __aexit__(self, *a):
                    return False

            return _Ctx()

    db._pool = cast(asyncpg.Pool, _FakePool())
    with caplog.at_level(logging.WARNING, logger="service.regdb"):
        result = asyncio.run(db.insert_user("Netko", "key" * 11, consent=True))
    assert result["id"] == 634634
    assert result["consent_stored"] is False
    assert result["contacts_stored"] is True  # vacuous: no contacts sent
    assert calls["n"] == 1
    assert "consent-634-report.md" in caplog.text  # warning names the migration doc
    # And a dropped consent must NOT come back as a fabricated value:
    assert result["consent_stored"] is False


def test_consent_not_logged_pii_discipline(reg_client, caplog):
    """#66/#67 discipline: logs carry the consent boolean flag, never the
    name or the api_key."""
    name = "Tihi Pristanak"
    with caplog.at_level(logging.INFO, logger="service.register"):
        r = reg_client.post("/v2/users/", json={"name": name, "consent": True})
    assert r.status_code == 201, r.text
    logged = caplog.text
    assert name not in logged, "name leaked into logs"
    assert r.json()["api_key"] not in logged, "api_key leaked into logs"
    assert "consent=True" in logged


def test_insert_only_surface_unchanged():
    """#66 blast radius: the public write surface is still exactly
    {connect, close, insert_user} after the #634 extension."""
    public = {
        name
        for name in dir(RegisterDatabase)
        if not name.startswith("_") and callable(getattr(RegisterDatabase, name))
    }
    assert public == {"connect", "close", "insert_user"}, public
