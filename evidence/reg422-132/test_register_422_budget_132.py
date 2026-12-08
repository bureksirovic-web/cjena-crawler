"""Regression test for cjena-crawler issue #132.

Bug: the registration rate limiter was a ROUTE DEPENDENCY evaluated BEFORE
body validation (service/routers/users.py), so malformed registration POSTs
(HTTP 422) consumed the per-IP registration budget. Probe at issue time:
5x ``{"name": ""}`` -> ``[422, 422, 422, 422, 422]`` then 429 on the 6th —
five typo'd submissions (or a cheap attacker probe) could lock a shared
CGNAT/office IP out of registration for up to an hour.

Fix (service/routers/users.py): the limiter accounting moved INSIDE the
handler, after every 422-raising validation check and before the DB path.
A request that fails body validation (422) does NOT increment the per-IP
counter; a request that passes validation and reaches the DB does.

This file lives under evidence/reg422-132/ because this lane's owned globs
do not include tests/ (the pre-commit hook enforces ownership). Run with:

    cd <repo-root> && CJENA_REQUIRE_DB=1 uv run --frozen pytest \\
        evidence/reg422-132/test_register_422_budget_132.py -q

Per-run scratch DB + private role via tests/_db_provision.py (issue #193
pattern: unique role/database names, nothing cluster-global is ALTERed).
Rig: local PG 18.6 at /run/postgresql:5432 via sudo -u postgres. CI:
CJENA_CI_DSN. The live cjena DB is never touched.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
for _p in (str(REPO_ROOT), str(REPO_ROOT / "tests")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from tests._db_provision import _pg, deprovision, provision_scratch  # noqa: E402

# Malformed registration bodies, each of which must answer 422 WITHOUT
# consuming the per-IP budget (#132). The first entry is the issue's own
# probe payload; the rest cover every 422-raising validation path in
# service/routers/users.py (pydantic bounds, blank-after-strip name, and
# the email/phone validators).
MALFORMED_BODIES = [
    {"name": ""},  # pydantic min_length=1 -> 422 (the issue's probe)
    {"name": "   "},  # whitespace-only -> handler 422 "name must not be blank"
    {"nope": "x"},  # missing required field -> 422
    {"name": "x" * 256},  # over MAX_NAME_LEN -> 422
    {"name": "Ana", "email": "not-an-email"},  # bad email -> 422
    {"name": "Ana", "phone": "12"},  # too few phone digits -> 422
]


@pytest.fixture(scope="module")
def app_client():
    """TestClient wired to a per-run scratch DB (mirrors the reg_client
    fixture in tests/test_users_register.py, but self-contained: this file
    lives outside tests/ so tests/conftest.py fixtures are not collected)."""
    from service.config import settings

    prov = provision_scratch(with_schema=True)
    # psql.sql ran as the admin superuser, so its tables/sequences are
    # admin-owned; the private role needs USAGE + table/sequence grants to
    # exercise the registration INSERT path.
    _pg(
        f"GRANT USAGE ON SCHEMA public TO {prov.role}; "
        f"GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES "
        f"IN SCHEMA public TO {prov.role}; "
        f"GRANT USAGE ON ALL SEQUENCES IN SCHEMA public TO {prov.role};",
        database=prov.database,
    )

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
    # One scratch DB + private role serves all three pools: the app
    # lifespan connects the writer/v2/registration pools unconditionally.
    settings.db_dsn = prov.dsn
    settings.v2_db_dsn = prov.dsn
    settings.skip_create_tables = True
    settings.reg_db_dsn = prov.dsn
    settings.reg_db_role = prov.role
    settings._db = None
    settings._v2_db = None
    settings._reg_db = None
    main.db = settings.get_db()
    main.v2_db = settings.get_v2_db()

    from fastapi.testclient import TestClient

    with TestClient(main.app) as c:
        yield c, prov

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
    deprovision(prov)


def _fresh_limiter(max_requests: int = 5):
    """Swap in a fresh SlidingWindowRateLimiter (new window, small budget)
    and return (limiter, restore_callable) — same pattern as
    tests/test_users_register.py::test_rate_limit_429_fires."""
    from service.ratelimit import SlidingWindowRateLimiter
    from service.routers import v2 as v2_router

    saved = v2_router._limiter
    limiter = SlidingWindowRateLimiter(max_requests=max_requests)
    v2_router._limiter = limiter

    def restore() -> None:
        v2_router._limiter = saved

    return restore


def test_malformed_422s_do_not_consume_budget(app_client):
    """Issue #132 acceptance: N malformed (422) registration POSTs do NOT
    consume the budget; a valid registration afterwards still succeeds."""
    c, prov = app_client
    restore = _fresh_limiter(max_requests=5)
    try:
        # 6 malformed bodies against a budget of 5: under the bug even the
        # 6th malformed POST would 429; with the fix all answer 422 and the
        # budget is untouched.
        codes = [
            c.post("/v2/users/", json=body).status_code
            for body in MALFORMED_BODIES
        ]
        assert codes == [422] * len(MALFORMED_BODIES), codes

        # The budget is intact: a valid registration still succeeds ...
        before = _pg("SELECT count(*) FROM users", database=prov.database).strip()
        r = c.post("/v2/users/", json={"name": "Ana Bagic"})
        assert r.status_code == 201, r.text
        # ... and actually reached the DB (a meaningful DB attempt).
        after = _pg("SELECT count(*) FROM users", database=prov.database).strip()
        assert int(after) == int(before) + 1, (before, after)
    finally:
        restore()


def test_valid_registrations_consume_budget(app_client):
    """Issue #132 acceptance (counterpart): a valid registration DOES
    consume the budget — 5 valid POSTs exhaust a 5-budget, the 6th is 429
    with a Retry-After header."""
    c, _prov = app_client
    restore = _fresh_limiter(max_requests=5)
    try:
        codes = [
            c.post("/v2/users/", json={"name": f"Valid User {i}"}).status_code
            for i in range(5)
        ]
        assert codes == [201] * 5, codes
        r6 = c.post("/v2/users/", json={"name": "Valid User 6"})
        assert r6.status_code == 429, r6.text
        assert "retry-after" in {k.lower() for k in r6.headers}
    finally:
        restore()


def test_malformed_then_valid_then_exhaust(app_client):
    """The issue's exact probe, end to end: 5x {"name": ""} -> [422]*5,
    then a valid registration succeeds (the bug answer was 429 on the 6th
    attempt); subsequent valid registrations then consume the budget and
    the one past the budget 429s."""
    c, _prov = app_client
    restore = _fresh_limiter(max_requests=5)
    try:
        probe = [
            c.post("/v2/users/", json={"name": ""}).status_code
            for _ in range(5)
        ]
        assert probe == [422] * 5, probe
        r = c.post("/v2/users/", json={"name": "Probe Survivor"})
        assert r.status_code == 201, r.text
        # Budget now holds 1 of 5 hits: four more valid registrations fit,
        # the sixth valid attempt 429s.
        more = [
            c.post("/v2/users/", json={"name": f"Exhaust {i}"}).status_code
            for i in range(4)
        ]
        assert more == [201] * 4, more
        r_last = c.post("/v2/users/", json={"name": "Exhaust 5"})
        assert r_last.status_code == 429, r_last.text
    finally:
        restore()