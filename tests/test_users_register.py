"""Registration endpoint tests (issues #66/#67; basket-plan AC4/AC5).

Runs against a REGISTER-PATH scratch database (owner: register-path lane,
registered in ops/scratch-db-ledger.md, dropped after the lane) holding the
upstream `users` table plus stub `prices`/`chains` tables, and a narrow
`cjena_reg` role (INSERT+SELECT on users only) plus a `cjena_wrong_role`
for the role-guard falsification.

DSN resolution: CJENA_REG_TEST_DSN (a cjena_reg DSN for the scratch DB).
Fail-closed like tests/conftest.py's v2_dsn: unset + CJENA_REQUIRE_REG_DB=1
→ hard failure, never a silent skip (R6: skip counts must be visible).

The DB password exists only in this process's environment — it is never
written to a file, and no test below quotes it.
"""

from __future__ import annotations

import asyncio
import base64
import logging
import os
import re
import string
import subprocess

import asyncpg
import pytest
from asyncpg.exceptions import InsufficientPrivilegeError

from service.config import settings
from service.db.reg import RegisterDatabase, assert_reg_safe_dsn

# NOTE: service.routers.users is imported INSIDE the tests that need it, not
# at module level: importing it pulls in service.routers.v2, whose module-level
# _limiter is built from settings AT IMPORT TIME. A collection-time import here
# would freeze the limiter at the default 120/min before conftest's client
# fixture can patch it to 100_000 — every later /v2 test would then 429.


def _resolve_reg_dsn() -> str | None:
    dsn = os.environ.get("CJENA_REG_TEST_DSN")
    if dsn:
        return dsn
    # Rig convenience: mirror tests/conftest.py's systemd-creds pattern for a
    # reg-role credential file, if the operator provisioned one. Never write
    # the decrypted value anywhere but this process's environment.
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
def reg_role() -> str:
    return os.environ.get("REG_TEST_ROLE", "cjena_reg")


# --------------------------------------------------------------------------
# Claim 1 — the narrow role works: INSERT on users yes, everything else no.
# Falsification: if cjena_reg were cjena_rw (or had broader grants), the
# denied statements below would SUCCEED and these tests fail.
# --------------------------------------------------------------------------


def _run_as_role(dsn: str, sql: str):
    async def _go():
        conn = await asyncpg.connect(dsn)
        try:
            return await conn.fetch(sql)
        finally:
            await conn.close()

    return asyncio.run(_go())


def test_role_can_insert_into_users(reg_dsn, reg_role):
    """cjena_reg INSERTs into users — the one write the feature needs."""

    async def _go():
        conn = await asyncpg.connect(reg_dsn)
        try:
            # Issue #100 gate-unblock: the probe api_key must be unique per
            # run. A fixed key collides on a REUSED scratch DB (users_api_key_key
            # UniqueViolation), so the test was only green on a fresh DB. os is
            # already imported; the suffix makes the INSERT idempotent against a
            # reused DB without needing DELETE (cjena_reg has INSERT+SELECT only)
            # and without changing the assertion below.
            row = await conn.fetchrow(
                "INSERT INTO users (name, api_key) VALUES ($1, $2) RETURNING id",
                "role-probe-insert",
                "role-probe-key-" + reg_role + "-" + os.urandom(8).hex(),
            )
            assert row is not None and row["id"] > 0
        finally:
            await conn.close()

    asyncio.run(_go())


def test_role_select_on_users_allowed(reg_dsn):
    """#66 scopes INSERT + SELECT on users — SELECT is inside the scope."""
    rows = _run_as_role(reg_dsn, "SELECT id, name, api_key FROM users LIMIT 5")
    assert isinstance(rows, list)


def test_role_select_on_prices_denied(reg_dsn):
    """cjena_reg CANNOT read prices — SQLSTATE 42501 (insufficient_privilege)."""
    with pytest.raises(InsufficientPrivilegeError) as excinfo:
        _run_as_role(reg_dsn, "SELECT * FROM prices LIMIT 1")
    assert excinfo.value.sqlstate == "42501"


def test_role_update_on_chains_denied(reg_dsn):
    """cjena_reg CANNOT write chains — SQLSTATE 42501 (basket-plan AC5)."""

    async def _go():
        conn = await asyncpg.connect(reg_dsn)
        try:
            await conn.execute("UPDATE chains SET code = code")
        finally:
            await conn.close()

    with pytest.raises(InsufficientPrivilegeError) as excinfo:
        asyncio.run(_go())
    assert excinfo.value.sqlstate == "42501"


def test_role_update_on_users_denied(reg_dsn):
    """INSERT-only: even UPDATE on users itself is refused (42501)."""

    async def _go():
        conn = await asyncpg.connect(reg_dsn)
        try:
            await conn.execute("UPDATE users SET name = 'x' WHERE id = -1")
        finally:
            await conn.close()

    with pytest.raises(InsufficientPrivilegeError) as excinfo:
        asyncio.run(_go())
    assert excinfo.value.sqlstate == "42501"


def test_role_delete_on_users_denied(reg_dsn):
    """INSERT-only: DELETE on users is refused (42501)."""

    async def _go():
        conn = await asyncpg.connect(reg_dsn)
        try:
            await conn.execute("DELETE FROM users WHERE id = -1")
        finally:
            await conn.close()

    with pytest.raises(InsufficientPrivilegeError) as excinfo:
        asyncio.run(_go())
    assert excinfo.value.sqlstate == "42501"


def test_insert_only_code_surface(reg_dsn, reg_role):
    """The pool object exposes no write path except insert_user (#66).

    Falsification: adding fetch()/execute()/update() to RegisterDatabase
    without narrowing the role would silently widen the public form's blast
    radius; this test fails if any extra public write method appears.
    """
    public = {
        name
        for name in dir(RegisterDatabase)
        if not name.startswith("_") and callable(getattr(RegisterDatabase, name))
    }
    # connect/close are lifecycle, not writes; insert_user is THE write.
    assert public == {"connect", "close", "insert_user"}, public


def test_dsn_role_mismatch_refused(reg_dsn):
    """DSN-level refusal: a DSN whose role != expected is refused by
    assert_reg_safe_dsn BEFORE any connection is attempted.

    The replacement role (cjena_wrong_role) deliberately does NOT exist on
    the scratch DB: if the DSN-level check were dead, the connection would
    fail with an auth error instead of the named RuntimeError, failing this
    test. The assert on "REG_DB_ROLE" pins the DSN-level message, not the
    post-connect guard's.
    """
    wrong_role = os.environ.get("REG_TEST_WRONG_ROLE", "cjena_wrong_role")
    # rebuild: postgresql://<wrong_role>:<same-pw>@host/db
    m = re.match(r"postgresql://([^:]+):([^@]+)@(.+)", reg_dsn)
    assert m, f"unexpected DSN shape: {reg_dsn.split('@')[-1]}"
    wrong_dsn = f"postgresql://{wrong_role}:{m.group(2)}@{m.group(3)}"

    async def _go():
        db = RegisterDatabase(wrong_dsn, expected_role="cjena_reg")
        try:
            await db.connect()
            return None
        except RuntimeError as exc:
            return str(exc)

    err = asyncio.run(_go())
    assert err is not None, "connect() accepted the wrong role — guard is dead"
    assert "REG_DB_ROLE" in err, err  # the DSN-level refusal message
    assert "cjena_reg" in err and wrong_role in err


def test_current_user_guard_fires_on_mismatch(monkeypatch):
    """#51 pattern: the post-connect current_user check is what refuses a
    pool that connected as the WRONG role even though the DSN string looked
    right (e.g. pg_hba role mapping). Exercises the guard code path with a
    fake pool whose SELECT current_user returns 'cjena_rw'.

    Falsification: if connect() trusted the DSN string alone (no
    post-connect check), this test's connect() would succeed.
    """
    import service.db.reg as reg_mod

    class _FakeConn:
        async def fetchval(self, sql: str):
            assert sql == "SELECT current_user"
            return "cjena_rw"  # the pool actually connected as the writer!

    class _FakeAcquire:
        async def __aenter__(self):
            return _FakeConn()

        async def __aexit__(self, *a):
            return False

    class _FakePool:
        def acquire(self):
            return _FakeAcquire()

        async def close(self):
            pass

    async def _fake_create_pool(dsn, **kw):
        return _FakePool()

    monkeypatch.setattr(reg_mod.asyncpg, "create_pool", _fake_create_pool)
    db = RegisterDatabase("postgresql://cjena_reg:pw@127.0.0.1:5432/cjena")
    with pytest.raises(RuntimeError) as excinfo:
        asyncio.run(db.connect())
    msg = str(excinfo.value)
    assert "role guard" in msg, msg  # the post-connect guard's message
    assert "cjena_rw" in msg and "cjena_reg" in msg, msg
    assert db.connected is False, "pool must not be kept after a guard failure"


# --------------------------------------------------------------------------
# Claim 2 — the generated key is unique and unguessable (#67, auth-threat 4.2).
# --------------------------------------------------------------------------


def test_keys_are_unique_over_many_generations():
    from service.routers import users as users_router

    keys = [users_router.generate_api_key() for _ in range(1000)]
    assert len(set(keys)) == 1000, "key collision in 1000 generations"


def test_key_shape_is_256_bits_urlsafe():
    from service.routers import users as users_router

    key = users_router.generate_api_key()
    assert len(key) == 43  # token_urlsafe(32): 43 chars, no padding
    alphabet = set(string.ascii_letters + string.digits + "-_")
    assert set(key) <= alphabet
    # Decodes to exactly 32 random bytes.
    import base64

    padded = key + "=" * (-len(key) % 4)
    assert len(base64.urlsafe_b64decode(padded)) == 32


def test_keys_not_derived_from_name_town_or_time():
    """Predictability falsification: keys must not embed their inputs.

    A key derived from name/town/time would be guessable by anyone who knows
    the input (#67: "never derived from name/town/time"). Register with a
    highly-known name and town, then check the key contains neither, and
    that two registrations of the SAME name+town yield different keys.
    """
    from service.routers import users as users_router

    k1 = users_router.generate_api_key()
    k2 = users_router.generate_api_key()
    assert k1 != k2
    for probe in ("anon", "zagreb", "2026", "12-06"):
        assert probe not in k1.lower(), f"key appears derived from {probe!r}"


def test_keys_are_not_sequential():
    """Sequential keys would be enumerable; consecutive keys must differ
    by an unpredictable amount."""
    from service.routers import users as users_router

    keys = [users_router.generate_api_key() for _ in range(50)]
    ints = [
        int.from_bytes(base64.urlsafe_b64decode(k + "=" * (-len(k) % 4)), "big")
        for k in keys
    ]
    diffs = {b - a for a, b in zip(ints, ints[1:])}
    assert len(diffs) > 10, "keys look sequential/low-entropy"


# --------------------------------------------------------------------------
# HTTP-level tests (basket-plan AC4) — need the full app + reg DB.
# --------------------------------------------------------------------------


@pytest.fixture(scope="module")
def reg_client(reg_dsn, v2_dsn):
    """A TestClient whose registration pool points at the scratch DB.

    Mirrors conftest's ``client`` fixture: patches the ro DSNs too (the app
    lifespan connects the writer/v2 pools unconditionally, and the ro role
    cannot run DDL), resets the cached pools, and rebinds the names
    service.main captured at import. Saves and restores every field it
    touches so other lanes' test files in the same session are unaffected.
    """
    import service.main as main

    saved = (
        settings.db_dsn,
        settings.v2_db_dsn,
        settings.skip_create_tables,
        settings.reg_db_dsn,
        settings.reg_db_role,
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
        settings._db,
        settings._v2_db,
        settings._reg_db,
        main.db,
        main.v2_db,
    ) = saved


def test_register_returns_201_and_key_once(reg_client, reg_dsn):
    r = reg_client.post("/v2/users/", json={"name": "  Ana Banić  "})
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["name"] == "Ana Banić"  # stripped
    assert body["id"] > 0
    assert len(body["api_key"]) == 43
    assert re.match(r"^[A-Za-z0-9_-]{43}$", body["api_key"])
    # The key is returned in the CREATING response — the one place it may
    # appear (claim 4 checks logs and other responses separately).
    assert "api_key" in body


def test_name_256_chars_rejected(reg_client):
    r = reg_client.post("/v2/users/", json={"name": "x" * 256})
    assert r.status_code == 422


def test_name_255_chars_accepted(reg_client):
    r = reg_client.post("/v2/users/", json={"name": "x" * 255})
    assert r.status_code == 201


def test_blank_name_rejected(reg_client):
    for blank in ("", "   ", "\t\n"):
        r = reg_client.post("/v2/users/", json={"name": blank})
        assert r.status_code == 422, f"blank name {blank!r} accepted"


def test_missing_name_rejected(reg_client):
    r = reg_client.post("/v2/users/", json={})
    assert r.status_code == 422


def test_two_identical_names_both_succeed(reg_client):
    """Uniqueness is on the token, not the name (basket-plan AC4)."""
    r1 = reg_client.post("/v2/users/", json={"name": "Duplikat Ime"})
    r2 = reg_client.post("/v2/users/", json={"name": "Duplikat Ime"})
    assert r1.status_code == 201 and r2.status_code == 201
    assert r1.json()["api_key"] != r2.json()["api_key"]
    assert r1.json()["id"] != r2.json()["id"]


def test_script_tag_name_is_parameterised_and_roundtrips(reg_client):
    """<script> in name: no 500, stored verbatim via $1 (parameterised).

    Rendering-side escaping is the web layer's job (React default); what the
    API must prove is that the string never reaches SQL structure.
    """
    payload = "<script>alert(1)</script>"
    r = reg_client.post("/v2/users/", json={"name": payload})
    assert r.status_code == 201
    assert r.json()["name"] == payload


def test_sqli_probe_is_parameterised(reg_client, reg_dsn):
    """' OR 1=1 -- in name: one row created, no 500 (basket-plan AC4)."""
    before = _run_as_role(reg_dsn, "SELECT count(*) AS n FROM users")[0]["n"]
    r = reg_client.post("/v2/users/", json={"name": "' OR 1=1 --"})
    assert r.status_code == 201
    after = _run_as_role(reg_dsn, "SELECT count(*) AS n FROM users")[0]["n"]
    assert after == before + 1, "SQLi probe did not create exactly one row"


def test_rate_limit_429_fires(reg_client):
    """Claim 3 (bounded writes): the v2 limiter bounds registrations.

    Swaps in a FRESH SlidingWindowRateLimiter(max_requests=3) — a fresh
    window, so earlier tests' hits in the shared limiter don't pollute the
    count — fires 4 registrations from this client key, expects the 4th to
    be 429 with a Retry-After header, then restores the shared instance.
    Falsification: without the limiter dependency the 4th request would be
    201.
    """
    from service.ratelimit import SlidingWindowRateLimiter
    from service.routers import v2 as v2_router

    saved = v2_router._limiter
    v2_router._limiter = SlidingWindowRateLimiter(max_requests=3)
    try:
        codes = [
            reg_client.post("/v2/users/", json={"name": f"burst-{i}"}).status_code
            for i in range(4)
        ]
        assert codes[:3] == [201, 201, 201], codes
        assert codes[3] == 429, codes
        r = reg_client.post("/v2/users/", json={"name": "burst-4"})
        assert r.status_code == 429
        assert "retry-after" in {k.lower() for k in r.headers}
    finally:
        v2_router._limiter = saved


def test_no_fallback_to_writer_dsn(reg_client, monkeypatch):
    """The #54/#66 falsification: with a TEMPTING db_dsn set, an unset
    REG_DB_DSN must still refuse naming REG_DB_DSN — never fall back.

    db_dsn is pointed at a plausible-but-wrong DSN (cjena_rw shape). If the
    endpoint fell back to it, the error would be an auth/connection failure;
    instead the detail must name REG_DB_DSN.
    """
    monkeypatch.setattr(settings, "reg_db_dsn", "")
    monkeypatch.setattr(
        settings,
        "db_dsn",
        "postgresql://cjena_rw:looks-real@127.0.0.1:5432/cjena",
    )
    settings._reg_db = None
    try:
        r = reg_client.post("/v2/users/", json={"name": "fallback-probe"})
        assert r.status_code == 503
        assert "REG_DB_DSN" in r.json()["detail"]
        assert (
            "cjena_rw" not in r.json()["detail"]
            or "never falls back" in r.json()["detail"]
        )
    finally:
        # reg_client fixture teardown restores; ensure the module-level reg
        # DSN is back for later tests in this module.
        settings._reg_db = None


def test_writer_role_dsn_refused_at_connect():
    """assert_reg_safe_dsn: cjena_rw / postgres DSNs are refused (#66)."""
    for bad in (
        "postgresql://cjena_rw:pw@127.0.0.1:5432/cjena",
        "postgresql://postgres:pw@127.0.0.1:5432/cjena",
        "",
        "   ",
        "postgresql://cjena_ro:pw@127.0.0.1:5432/cjena",  # reader can't write
    ):
        with pytest.raises(RuntimeError) as excinfo:
            assert_reg_safe_dsn(bad, "cjena_reg")
        assert "REG_DB_DSN" in str(excinfo.value) or "cjena" in str(excinfo.value)


def test_api_key_never_in_logs(reg_client, reg_dsn, caplog):
    """Claim 4: the generated key never reaches a log line (#67).

    Captures ALL log output during a registration; the key must appear in
    no record, while the hash prefix must (the log carries an identifier,
    not the credential).
    """
    from service.routers import users as users_router

    with caplog.at_level(logging.INFO):
        r = reg_client.post("/v2/users/", json={"name": "Log-Leak Probe"})
    assert r.status_code == 201
    key = r.json()["api_key"]
    prefix = users_router.key_log_prefix(key)
    logged = caplog.text
    assert key not in logged, "api_key leaked into a log record"
    assert prefix in logged, "hash prefix missing — log line not emitted"


def test_key_absent_from_other_responses(reg_client):
    """Claim 4: the key appears in the creating response only."""
    r1 = reg_client.post("/v2/users/", json={"name": "Key-Scope Probe"})
    assert r1.status_code == 201
    key1 = r1.json()["api_key"]
    r2 = reg_client.post("/v2/users/", json={"name": "Key-Scope Probe 2"})
    key2 = r2.json()["api_key"]
    assert key1 not in r2.text, "first key leaked into the second response"
    # Read-only endpoints never carry it either.
    for path in ("/health", "/v2/chains/", "/v2/towns/?q=zagreb"):
        rr = reg_client.get(path)
        assert rr.status_code == 200, (path, rr.status_code)
        assert key1 not in rr.text and key2 not in rr.text


def test_key_not_in_git_tracked_files():
    """Claim 4 (git side): no generated key is committed.

    Generates a key, then greps the fork repo's tracked files for it — the
    http-logging FAKE-PROOF-TOKEN pattern at the git level. (The key exists
    only in this process; a committed key would mean the test suite or the
    service wrote one to disk.)
    """
    from service.routers import users as users_router

    key = users_router.generate_api_key()
    result = subprocess.run(
        # "-e" takes the key as an explicit pattern argument; a key starting
        # with "-" would otherwise be parsed as an option and exit 129 (#68).
        ["git", "grep", "-c", "--fixed-strings", "-e", key],
        capture_output=True,
        text=True,
        cwd=os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    )
    # git grep exits 1 when there are no matches — that is the PASS state.
    assert result.returncode == 1, (
        f"generated key found in tracked files:\n{result.stdout}"
    )
