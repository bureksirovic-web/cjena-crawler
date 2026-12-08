"""Registration CONTACT-DETAILS tests (issue #68, owner decision
2026-12-07 comment 7471803187: "registration collects CONTACT DETAILS, not
just name+town" — the approved minimal set is optional email + optional
phone; name stays required).

Covers, per the lane brief:
- valid inputs (email and/or phone stored verbatim, echoed in the response);
- invalid inputs (malformed email/phone → 422 with a rule-naming detail that
  never quotes the submitted value);
- oversized inputs (> MAX_EMAIL_LEN / > MAX_PHONE_LEN → 422);
- BACKWARDS COMPAT: name-only registrations (old clients) still succeed and
  store NULL contacts; empty/whitespace-only contact fields mean "absent";
- the pre-migration degradation path (columns missing → row still created,
  contacts dropped with ONE warning naming the migration — never a 500);
- PII-NOT-LOGGED: the log line carries lengths/presence flags only — never
  name, email, phone, or the api_key (#66/#67 allowances).

Runs against the SAME register-path scratch DB as test_users_register.py
(cjena_register_test, cjena_reg role). DSN resolution and fail-closed rules
are identical: CJENA_REG_TEST_DSN, else the systemd-creds pattern, else
skip — unless CJENA_REQUIRE_REG_DB=1, then hard failure (R6: no silent
skips). The DB password exists only in this process's environment.

NOTE: service.routers.users / service.main are imported INSIDE fixtures,
never at module level: importing them builds the v2 rate limiter from
settings AT IMPORT TIME (see test_users_register.py's header note).
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import subprocess
from typing import cast

import asyncpg
import pytest

from service.config import settings
from service.db.reg import RegisterDatabase

# --------------------------------------------------------------------------
# Fixtures — identical resolution/fail-closed rules as test_users_register.py.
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
def reg_client_pool(reg_dsn, v2_dsn):
    """A TestClient whose registration pool points at the scratch DB.

    Mirrors test_users_register.py's reg_client: patches the ro DSNs too
    (the app lifespan connects them unconditionally), raises the rate limit
    so this file's many shape-probe requests don't 429, resets cached pools,
    and saves/restores every field it touches so other lanes' files in the
    same session are unaffected.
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


@pytest.fixture
def reg_client(reg_client_pool):
    from service.routers import users

    users._registration_limiter.reset()
    yield reg_client_pool
    users._registration_limiter.reset()


def _fetch_row(dsn: str, user_id: int):
    async def _go():
        conn = await asyncpg.connect(dsn)
        try:
            return await conn.fetchrow(
                "SELECT name, email, phone FROM users WHERE id = $1", user_id
            )
        finally:
            await conn.close()

    return asyncio.run(_go())


# --------------------------------------------------------------------------
# Pure validation helpers — no DB needed.
# --------------------------------------------------------------------------


def test_normalize_optional_treats_blank_as_absent():
    from service.routers.users import _normalize_optional

    assert _normalize_optional(None) is None
    assert _normalize_optional("") is None
    assert _normalize_optional("   \t\n") is None
    assert _normalize_optional("  a@b.hr  ") == "a@b.hr"


def test_validate_email_accepts_shapes_and_rejects_garbage():
    from service.routers.users import _validate_email

    for ok in (
        "ana@example.hr",
        "ana.banic+prices@example.co.uk",
        "a!#$%&'*+/=?^_`{|}~.-x@example.hr",
        "x@y.z",
    ):
        assert _validate_email(ok) == ok, ok
    for bad in (
        "not-an-email",
        "@example.hr",
        "ana@",
        "ana@.hr",
        "ana@@example.hr",
        "a b@example.hr",
        "ana@example..hr",
    ):
        with pytest.raises(Exception) as excinfo:
            _validate_email(bad)
        assert "email is not a valid address" in str(excinfo.value), bad


def test_validate_email_error_never_quotes_the_input():
    from fastapi import HTTPException

    from service.routers.users import _validate_email

    probe_email = "leak-me@example.hr"
    with pytest.raises(HTTPException) as excinfo:
        # force the format branch with a malformed value
        _validate_email(probe_email.replace("example", "exam#ple"))
    detail = excinfo.value.detail
    assert probe_email not in detail
    assert "email" in detail


def test_validate_phone_counts_digits_not_separators():
    from service.routers.users import _validate_phone

    for ok in ("+385 91 234 5678", "091-234-5678", "(01) 234 5678", "0123456"):
        assert _validate_phone(ok) == ok, ok
    for bad in ("phone: five five five", "123", "1234567890123456", "12345abc"):
        with pytest.raises(Exception) as excinfo:
            _validate_phone(bad)
        assert "phone" in str(excinfo.value), bad


def test_validate_phone_error_never_quotes_the_input():
    from fastapi import HTTPException

    from service.routers.users import _validate_phone

    with pytest.raises(HTTPException) as excinfo:
        _validate_phone("call-me-maybe")
    assert "call-me-maybe" not in excinfo.value.detail


# --------------------------------------------------------------------------
# HTTP-level behaviour against the scratch DB.
# --------------------------------------------------------------------------


def test_name_only_registration_backwards_compatible(reg_client, reg_dsn):
    """Old clients posting ONLY name still work (#68 backwards compat).

    The 201 response carries email/phone as None and the stored row has
    NULL contacts — a pre-#68 client sees no behavioural change.
    """
    r = reg_client.post("/v2/users/", json={"name": "Stari Klijent"})
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["name"] == "Stari Klijent"
    assert body["email"] is None
    assert body["phone"] is None
    row = _fetch_row(reg_dsn, body["id"])
    assert row["email"] is None and row["phone"] is None


def test_empty_and_whitespace_contacts_mean_absent(reg_client, reg_dsn):
    """email/phone = "" or whitespace → treated as not provided, not blank."""
    r = reg_client.post(
        "/v2/users/", json={"name": "Prazna Polja", "email": "  ", "phone": ""}
    )
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["email"] is None and body["phone"] is None
    row = _fetch_row(reg_dsn, body["id"])
    assert row["email"] is None and row["phone"] is None


def test_valid_contacts_stored_verbatim_and_echoed(reg_client, reg_dsn):
    """email + phone → 201, stored verbatim (stripped), echoed in response."""
    r = reg_client.post(
        "/v2/users/",
        json={
            "name": "  Ana Banić  ",
            "email": "  ana.banic@example.hr  ",
            "phone": " +385 91 234 5678 ",
        },
    )
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["name"] == "Ana Banić"
    assert body["email"] == "ana.banic@example.hr"
    assert body["phone"] == "+385 91 234 5678"
    row = _fetch_row(reg_dsn, body["id"])
    assert row["email"] == "ana.banic@example.hr"
    assert row["phone"] == "+385 91 234 5678"


def test_email_only_and_phone_only_each_work(reg_client):
    r1 = reg_client.post("/v2/users/", json={"name": "Samo Email", "email": "s@e.hr"})
    assert r1.status_code == 201, r1.text
    assert r1.json()["phone"] is None
    r2 = reg_client.post(
        "/v2/users/", json={"name": "Samo Telefon", "phone": "0912345678"}
    )
    assert r2.status_code == 201, r2.text
    assert r2.json()["email"] is None


INVALID_EMAILS = [
    "not-an-email",
    "@example.hr",
    "ana@",
    "ana@example",  # no dot in domain
    "ana..b@example.hr",
    "a b@example.hr",
    "ana@exam ple.hr",
    "ana@example..hr",
    "<script>@example.hr",  # angle brackets are not local-part chars
]


@pytest.mark.parametrize("bad", INVALID_EMAILS)
def test_invalid_email_rejected_422(reg_client, bad):
    r = reg_client.post("/v2/users/", json={"name": "Netko", "email": bad})
    assert r.status_code == 422, f"{bad!r} accepted"
    # The detail names the rule and never quotes the submitted value.
    assert bad not in r.text, f"422 body echoes the input for {bad!r}"


def test_oversized_email_rejected_422(reg_client):
    r = reg_client.post("/v2/users/", json={"name": "Netko", "email": "a" * 321})
    assert r.status_code == 422
    r = reg_client.post(
        "/v2/users/", json={"name": "Netko", "email": "x" * 65 + "@" + "y" * 254}
    )
    assert r.status_code == 422, "local part > 64 accepted"


def test_email_at_320_chars_accepted(reg_client):
    """Boundary: exactly MAX_EMAIL_LEN (320) valid chars → 201.

    64-char local part + "@" + four 63-char domain labels + dots = 320.
    """
    email = "a" * 64 + "@" + ".".join("b" * 63 for _ in range(4))
    assert len(email) == 320
    r = reg_client.post("/v2/users/", json={"name": "Rubni Slučaj", "email": email})
    assert r.status_code == 201, r.text


def test_invalid_phone_rejected_422(reg_client):
    for bad in ("abc", "123", "1234567890123456", "tel:abc", "0--1"):
        # "0--1" has 1 digit → too few; letters → non-digit
        r = reg_client.post("/v2/users/", json={"name": "Netko", "phone": bad})
        assert r.status_code == 422, f"{bad!r} accepted"
        assert bad not in r.text


def test_oversized_phone_rejected_422(reg_client):
    r = reg_client.post("/v2/users/", json={"name": "Netko", "phone": "1" * 33})
    assert r.status_code == 422


def test_phone_at_32_chars_accepted(reg_client):
    phone = "1" * 14 + " " * 17 + "1"  # 15 digits + spaces = exactly 32 chars
    assert len(phone) == 32
    r = reg_client.post("/v2/users/", json={"name": "Rubni Telefon", "phone": phone})
    assert r.status_code == 201, r.text


def test_contacts_sqli_probe_is_parameterised(reg_client, reg_dsn):
    """SQLi-shaped email that passes format rules: one row, stored verbatim.

    The payload uses only characters the validator allows (quote, dash,
    equals, digits) so it exercises STORAGE parameterisation, not the
    format gate — the raw-string probe below covers the unvalidated path.
    """
    payload = "o'connor'or'1=1'--@example.hr"
    r = reg_client.post(
        "/v2/users/", json={"name": "Sqli Probe", "email": payload, "phone": "0123456"}
    )
    assert r.status_code == 201
    body = r.json()
    assert body["email"] == payload
    row = _fetch_row(reg_dsn, body["id"])
    assert row["email"] == payload


def test_insert_user_parameterises_raw_contact_strings(reg_dsn):
    """Direct DB-layer probe: contact strings that bypass HTTP validation
    (a raw SQLi string, a 320-char value) still go through $3/$4 only —
    one row created, users table intact."""
    from service.routers.users import MAX_EMAIL_LEN

    async def _go():
        db = RegisterDatabase(reg_dsn)
        await db.connect()
        try:
            raw = "'); DROP TABLE users; --"
            row = await db.insert_user(
                "Raw Probe", "raw-key-" + os.urandom(8).hex(), email=raw, phone=raw
            )
            return row
        finally:
            await db.close()

    row = asyncio.run(_go())
    assert row["id"] > 0
    assert row["contacts_stored"] is True
    # The table survived and the values are stored verbatim.
    fetched = _fetch_row(reg_dsn, row["id"])
    assert fetched["email"] == "'); DROP TABLE users; --"
    assert fetched["phone"] == "'); DROP TABLE users; --"
    assert MAX_EMAIL_LEN == 320  # the bound the migration's column enforces


def test_contacts_not_logged_pii_discipline(reg_client, caplog):
    """#66/#67 allowance: log lines carry lengths/flags, NEVER contact values.

    Falsification: logging the email/phone/name (or the key) anywhere in the
    registration path makes an assertion below fail.
    """
    name = "Tihi Podatci"
    email = "tihi.podatci@example.hr"
    phone = "+385911112222"
    with caplog.at_level(logging.INFO, logger="service.register"):
        r = reg_client.post(
            "/v2/users/", json={"name": name, "email": email, "phone": phone}
        )
    assert r.status_code == 201, r.text
    logged = caplog.text
    assert name not in logged, "name leaked into logs"
    assert email not in logged, "email leaked into logs"
    assert phone not in logged, "phone leaked into logs"
    assert r.json()["api_key"] not in logged, "api_key leaked into logs"
    # The allowed shape: id, lengths, key hash prefix.
    assert "key_sha256_8=" in logged
    assert f"name_len={len(name)}" in logged
    assert f"email_len={len(email)}" in logged
    assert f"phone_len={len(phone)}" in logged


def test_name_only_log_has_no_contact_lengths(reg_client, caplog):
    """Backwards-compat log shape: email_len=None phone_len=None."""
    with caplog.at_level(logging.INFO, logger="service.register"):
        r = reg_client.post("/v2/users/", json={"name": "Bez kontakata"})
    assert r.status_code == 201
    assert "email_len=None" in caplog.text
    assert "phone_len=None" in caplog.text


def test_missing_columns_degrades_not_errors(monkeypatch, caplog):
    """Pre-migration schema: row still created, contacts dropped + ONE warning.

    Simulates the columns being absent (the migration not yet applied) by
    forcing the cached probe answer to False. Falsification: if insert_user
    raised or errored on missing columns, registration would 500 on a
    pre-migration deployment — backwards compatibility broken.
    """
    # "pw" is the repo's allowlisted DSN placeholder (.gitleaks.toml); this
    # DSN is never connected to — the fake pool below stands in for it.
    db = RegisterDatabase("postgresql://unused:pw@127.0.0.1:1/unused")
    db._contact_columns = False  # pretend the probe found no columns
    calls = {"n": 0}

    class _FakeConn:
        async def fetchrow(self, sql, *args):
            calls["n"] += 1
            assert "email" not in sql, "contact columns referenced despite absence"
            import datetime

            return {
                "id": 424242,
                "created_at": datetime.datetime(
                    2026, 12, 7, 5, 0, tzinfo=datetime.timezone.utc
                ),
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
        result = asyncio.run(
            db.insert_user("Netko", "key" * 11, email="n@example.hr", phone="0123456")
        )
    assert result["id"] == 424242
    assert result["contacts_stored"] is False
    assert calls["n"] == 1
    assert "reg-contacts-report.md" in caplog.text  # warning names the migration doc
    assert "n@example.hr" not in caplog.text  # and never the values


def test_insert_only_surface_unchanged():
    """#66 blast radius: the public write surface is still exactly
    {connect, close, insert_user} after the #68 extension."""
    public = {
        name
        for name in dir(RegisterDatabase)
        if not name.startswith("_") and callable(getattr(RegisterDatabase, name))
    }
    assert public == {"connect", "close", "insert_user"}, public


def test_response_contract_keys(reg_client):
    """The 201 body keeps the pre-#68 keys and adds the optional ones.

    ``contacts_stored`` was added by the PR #150 review (S2 #4) so the client
    can tell the user when contacts were dropped by a pre-migration schema.
    """
    r = reg_client.post("/v2/users/", json={"name": "Ugovor Provjera"})
    assert r.status_code == 201
    body = r.json()
    assert set(body) == {
        "id",
        "name",
        "email",
        "phone",
        "contacts_stored",
        # Issue #634: consent state + honest persistence flag (additive).
        "consent",
        "consent_stored",
        "api_key",
        "created_at",
    }
    assert body["contacts_stored"] is True
    assert re.match(r"^[A-Za-z0-9_-]{43}$", body["api_key"])
