"""Regression tests for cjena-crawler#132 (S2 security).

The registration rate limiter used to be a ROUTE DEPENDENCY, which
FastAPI resolves BEFORE the request body is validated — so malformed
POSTs (422) consumed the per-IP budget. The issue's probe at cr#83's
head: 5x ``{"name":""}`` -> ``[422, 422, 422, 422, 422]`` then 429 on
the 6th attempt. Under a shared CGNAT/office IP, five typo'd
submissions (or a cheap attacker probe) locked the IP out of
registration for the whole window.

The fix moved the limiter accounting INSIDE the handler, after every
422-raising check and before the DB path. That code fix is already on
main (PR #139); this module adds the CI-run regression coverage #139
lacked (its own test lives under evidence/ and is not collected by
pytest). These tests pin both halves of the semantics:

1. 422s are FREE: five malformed registrations, then a sixth VALID one
   still succeeds (201, not 429). Falsification: on the pre-fix code
   the five 422s burned the budget and the sixth got 429.
2. The budget is still enforced for VALID requests: five valid
   registrations succeed, the sixth valid one gets 429 with
   Retry-After. Falsification: a fix that dropped the limiter (or only
   deferred it forever) would fail here.

Hermetic by design — no registration DB required. The DB path is
stubbed (a fake INSERT-only pool) because the unit under test is the
ORDERING of limiter vs. validation, which happens before any DB I/O;
the tests therefore run green in every environment (no availability
skip). The limiter is a FRESH SlidingWindowRateLimiter(max_requests=5)
installed as ``service.routers.v2._limiter`` — the module global that
``enforce_rate_limit`` reads at CALL time — so no other test's hits
leak in; the previous instance is saved and restored.

Import discipline (same NOTE as tests/test_users_register.py):
service.routers.users/v2 are imported INSIDE the fixture, not at
collection time — a collection-time import would freeze v2's
module-level ``_limiter`` from the default settings before conftest's
``client`` fixture can patch ``v2_rate_limit_per_min`` to 100_000.
The fixture patches that field before importing anyway, so the
import-time freeze (if it happens here) matches the value the client
fixture would have built.
"""

from __future__ import annotations

import pytest

# The issue's exact probe body: pydantic's min_length=1 rejects the
# empty name -> 422 BEFORE the handler body runs.
MALFORMED = {"name": ""}


class _FakeRegDB:
    """Stand-in for RegisterDatabase: answers the two calls the handler
    makes (connect, insert_user) so a VALID request reaches 201 without
    a real registration DB. The row shape matches service/db/reg.py's
    insert_user return (id + the honest-persistence flags + created_at).
    """

    async def connect(self) -> None:
        return None

    async def insert_user(
        self,
        name: str,
        api_key: str,
        email: str | None = None,
        phone: str | None = None,
        consent: bool | None = None,
    ) -> dict:
        return {
            "id": 1,
            "contacts_stored": True,
            "consent_stored": True,
            "created_at": "2026-12-08T00:00:00+00:00",
        }


@pytest.fixture
def client(monkeypatch):
    """TestClient for the registration route with a fresh 5-per-window
    budget and a stubbed registration DB. Saves/restores everything it
    touches so other lanes' tests in the same session are unaffected.
    """
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from service.config import settings
    from service.ratelimit import SlidingWindowRateLimiter
    from service.routers import users as users_router
    from service.routers import v2 as v2_router

    # Mirror conftest's client fixture: if v2 has not been imported yet,
    # its module-level _limiter is built from settings AT IMPORT TIME.
    # Patch the budget before the import so a later client-fixture user
    # sees the same 100_000/min limiter it would have built itself.
    monkeypatch.setattr(settings, "v2_rate_limit_per_min", 100_000)

    # Fresh 5-per-hour budget as the v2 module global that
    # enforce_rate_limit reads at call time.
    saved_limiter = v2_router._limiter
    v2_router._limiter = SlidingWindowRateLimiter(max_requests=5, window_seconds=3600)

    # The five-per-hour registration budget is a separate module global
    # (#83) that the handler now consumes on every valid request. Reset it
    # so each test starts with a fresh registration budget (otherwise a
    # valid request in an earlier test leaks a consumed slot into this one).
    users_router._registration_limiter.reset()

    # Stub the DB path: reg_db_dsn set (skip the 503 branch) and
    # get_reg_db answering with the fake pool.
    monkeypatch.setattr(
        settings, "reg_db_dsn", "postgresql://cjena_reg:stub@127.0.0.1:5432/stub"
    )
    monkeypatch.setattr(settings, "get_reg_db", lambda: _FakeRegDB())

    # Minimal app: only the registration router, no lifespan (no DB pool
    # connections). The router carries no rate-limit dependency anymore
    # (#132) — the accounting is inside the handler.
    app = FastAPI()
    app.include_router(users_router.router, prefix="/v2")
    with TestClient(app) as c:
        yield c

    v2_router._limiter = saved_limiter
    users_router._registration_limiter.reset()


def test_malformed_registrations_do_not_consume_budget(client):
    """#132 core regression: 5x 422, then the 6th (valid) still succeeds.

    Pre-fix (limiter as route dependency): the five malformed POSTs each
    consumed a slot, so the sixth — valid — got 429. The issue's probe.
    """
    codes = [client.post("/v2/users/", json=MALFORMED).status_code for _ in range(5)]
    assert codes == [422] * 5, codes
    r = client.post("/v2/users/", json={"name": "Ana Banić"})
    assert r.status_code == 201, r.text
    assert r.json()["name"] == "Ana Banić"


def test_valid_registrations_still_consume_budget(client):
    """Budget enforcement survives the fix: 5 valid -> 201, 6th -> 429.

    Falsification for the opposite error (dropping or deferring the
    limiter entirely): without accounting inside the handler, the sixth
    valid request would be 201 here.
    """
    codes = [
        client.post("/v2/users/", json={"name": f"burst-{i}"}).status_code
        for i in range(5)
    ]
    assert codes == [201] * 5, codes
    r = client.post("/v2/users/", json={"name": "burst-5"})
    assert r.status_code == 429, r.text
    assert "retry-after" in {k.lower() for k in r.headers}
