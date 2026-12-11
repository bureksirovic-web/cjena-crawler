"""Launch regressions for the API, independent of the live price database."""

import asyncio
import os
import subprocess
import sys
from unittest.mock import AsyncMock

import pytest
from fastapi import Request
from fastapi.testclient import TestClient


@pytest.mark.parametrize(
    "public_mode, legacy_codes", [("1", (404, 404)), ("0", (200, 401))]
)
def test_public_mode_routes_and_lifespan(public_mode, legacy_codes):
    # Import in a fresh process because mounting and pool selection happen at boot.
    script = """
import sys
from unittest.mock import AsyncMock, patch
from fastapi.testclient import TestClient
from service.config import settings

with patch.object(settings, 'get_db', wraps=settings.get_db) as get_db:
    from service import main
    public = sys.argv[1] == '1'
    assert main.app.debug is not public
    if public:
        get_db.assert_not_called()
        assert main.db is None
    else:
        main.db = AsyncMock()
    main.v2_db = AsyncMock()
    with TestClient(main.app) as client:
        codes = [client.get(path).status_code for path in ('/v0/list', '/v1/prices/')]
        assert codes == [int(code) for code in sys.argv[2:]], codes
        assert client.get('/health').status_code == 200
        paths = client.get('/openapi.json').json()['paths']
        assert ('/v1/prices/' in paths) is not public
        assert '/v2/users/' in paths
    main.v2_db.connect.assert_awaited_once()
    main.v2_db.close.assert_awaited_once()
"""
    process = subprocess.run(
        [sys.executable, "-c", script, public_mode, *map(str, legacy_codes)],
        env={
            **os.environ,
            "PUBLIC_MODE": public_mode,
            "REG_DB_DSN": "",
            "DEBUG": "true",
        },
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert process.returncode == 0, process.stderr


def test_missing_category_index_warns_without_blocking_startup():
    script = """
from unittest.mock import AsyncMock
from fastapi.testclient import TestClient
from service import main

main.db = None
main.v2_db = AsyncMock()
main.v2_db.fetchval.return_value = False
with TestClient(main.app) as client:
    assert client.get('/health').status_code == 200
main.v2_db.fetchval.assert_awaited_once()
sql, name = main.v2_db.fetchval.await_args.args
assert 'pg_catalog.pg_index' in sql
assert name == 'public.idx_chain_products_category_trgm'
"""
    process = subprocess.run(
        [sys.executable, "-c", script],
        env={**os.environ, "PUBLIC_MODE": "1", "REG_DB_DSN": ""},
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert process.returncode == 0, process.stderr
    assert "idx_chain_products_category_trgm is missing or invalid" in process.stderr


def test_auth_cache_drops_misses_then_least_recently_used_hits(monkeypatch):
    from service.routers import auth

    lookup = AsyncMock(
        side_effect=lambda key: object() if key.startswith("valid") else None
    )
    monkeypatch.setattr(auth.db, "get_user_by_api_key", lookup)
    monkeypatch.setattr(auth, "CACHE_MAX_SIZE", 2)
    auth._auth_cache.clear()
    try:

        async def exercise():
            first = await auth._lookup_user_by_token("valid-a")
            for i in range(10):
                assert await auth._lookup_user_by_token(f"miss-{i}") is None
            assert await auth._lookup_user_by_token("valid-a") is first
            assert lookup.await_count == 11
            await auth._lookup_user_by_token("valid-b")
            await auth._lookup_user_by_token("valid-a")
            await auth._lookup_user_by_token("valid-c")
            assert list(auth._auth_cache) == ["valid-a", "valid-c"]
            assert not auth._auth_misses

        asyncio.run(exercise())
    finally:
        auth._auth_cache.clear()
        if hasattr(auth, "_auth_misses"):
            auth._auth_misses.clear()


@pytest.mark.parametrize(
    "peer, cf, forwarded, client_ip, headers, expected",
    [
        (
            "192.0.2.1",
            True,
            True,
            False,
            [("cf-connecting-ip", "203.0.113.1"), ("x-forwarded-for", "203.0.113.2")],
            "203.0.113.1",
        ),
        (
            "192.0.2.1",
            False,
            True,
            False,
            [("x-forwarded-for", "203.0.113.99, 203.0.113.2")],
            "203.0.113.2",
        ),
        (
            "192.0.2.1",
            False,
            False,
            False,
            [
                ("cf-connecting-ip", "203.0.113.1"),
                ("x-forwarded-for", "203.0.113.2"),
                ("x-cjena-client-ip", "203.0.113.3"),
            ],
            "192.0.2.1",
        ),
        (
            # Default OFF (PR #83 review): a loopback peer with a spoofed
            # X-Cjena-Client-IP falls through to the next trusted source.
            "::1",
            False,
            True,
            False,
            [
                ("x-cjena-client-ip", "::ffff:203.0.113.3"),
                ("x-forwarded-for", "203.0.113.2"),
            ],
            "203.0.113.2",
        ),
        (
            # Opt-in ON: TRUST_CLIENT_IP_HEADER=1 trusts the header from a
            # loopback peer, ahead of X-Forwarded-For.
            "::1",
            False,
            True,
            True,
            [
                ("x-cjena-client-ip", "::ffff:203.0.113.3"),
                ("x-forwarded-for", "203.0.113.2"),
            ],
            "203.0.113.3",
        ),
        (
            "127.0.0.1",
            True,
            True,
            True,
            [
                ("cf-connecting-ip", "2001:0db8::1%spoof"),
                ("x-cjena-client-ip", "203.0.113.3"),
                ("x-cjena-client-ip", "203.0.113.4"),
                ("x-forwarded-for", "203.0.113.2, invalid"),
            ],
            "127.0.0.1",
        ),
    ],
)
def test_client_key_trust(
    peer, cf, forwarded, client_ip, headers, expected, monkeypatch
):
    from service.routers import v2

    monkeypatch.setenv("TRUST_CF_IP", "1" if cf else "0")
    monkeypatch.setenv("TRUST_X_FORWARDED_FOR", "1" if forwarded else "0")
    monkeypatch.setenv("TRUST_CLIENT_IP_HEADER", "1" if client_ip else "0")
    monkeypatch.setattr(v2, "settings", type(v2.settings)())
    request = Request(
        {
            "type": "http",
            "client": (peer, 1),
            "headers": [(key.encode(), value.encode()) for key, value in headers],
        }
    )
    # RC5-T1 (#290): _client_key now returns (key, is_signed_ssr); these
    # cases set no SSR secret, so the key is element [0] and the trust
    # boundary under test is unchanged.
    assert v2._client_key(request)[0] == expected


def test_client_key_ipv6_keyed_by_64_prefix(monkeypatch):
    """PR #83 review (Hydrogen BLOCK): IPv6 rate-limit keys are /64 prefixes.

    Two different /128 addresses inside the same /64 must share ONE bucket;
    a different /64 gets its own key; IPv4 stays exact.
    """
    from service.ratelimit import SlidingWindowRateLimiter
    from service.routers import v2

    monkeypatch.setenv("TRUST_CLIENT_IP_HEADER", "0")
    monkeypatch.setattr(v2, "settings", type(v2.settings)())

    def key_for(peer):
        request = Request({"type": "http", "client": (peer, 1), "headers": []})
        # RC5-T1 (#290): _client_key returns (key, is_signed_ssr); no SSR
        # proof is present, so the key is element [0].
        return v2._client_key(request)[0]

    # Same /64 (first four groups) -> one key; IPv4 unchanged.
    assert key_for("2001:db8::1") == key_for("2001:db8::abcd") == "2001:db8::"
    assert key_for("2001:db8:0:1::1") == "2001:db8:0:1::"
    assert key_for("192.0.2.1") == "192.0.2.1"

    # Sharing a key means sharing a bucket: the second /128 in the same
    # /64 consumes the first one's budget.
    limiter = SlidingWindowRateLimiter(max_requests=1, window_seconds=60)
    assert limiter.allow(key_for("2001:db8::1"), now=100) == (True, 0)
    assert limiter.allow(key_for("2001:db8::abcd"), now=101) == (False, 59)


def test_registration_hour_window_and_generic_errors(monkeypatch):
    from service import main
    from service.routers import users

    now = 100.0
    # Retain the real settings and prevent test traffic from using a database.
    limiter = getattr(users, "_registration_limiter", None)
    if limiter is not None:
        limiter.reset()
        monkeypatch.setattr(limiter, "_clock", lambda: now)
    monkeypatch.setattr(users.settings, "reg_db_dsn", "")
    # The test client is loopback and forges X-Cjena-Client-IP; that trust
    # is opt-in (TRUST_CLIENT_IP_HEADER, default off) since the PR #83
    # review, so enable it for this scenario.
    monkeypatch.setattr(users.settings, "trust_client_ip_header", True)
    client = TestClient(main.app, client=("127.0.0.1", 1))

    def register(ip):
        return client.post(
            "/v2/users/", json={"name": "probe"}, headers={"X-Cjena-Client-IP": ip}
        )

    for _ in range(5):
        assert register("203.0.113.1").status_code == 503
    denied = register("203.0.113.1")
    assert denied.status_code == 429
    assert denied.headers["retry-after"] == "3600"
    assert register("203.0.113.2").json() == {
        "detail": "Registration is temporarily unavailable."
    }
    now += 3600
    assert register("203.0.113.1").status_code == 503
    if limiter is not None:
        limiter.reset()


def test_registration_db_exception_is_private(monkeypatch):
    from service import main
    from service.routers import users

    pool = AsyncMock()
    pool.connect.side_effect = RuntimeError("REG_DB_DSN internal-role @internal-host")
    monkeypatch.setattr(users.settings, "reg_db_dsn", "configured")
    monkeypatch.setattr(users.settings, "get_reg_db", lambda: pool)
    client = TestClient(main.app, client=("203.0.113.3", 1))
    response = client.post("/v2/users/", json={"name": "probe"})
    assert response.status_code == 503
    assert response.json() == {"detail": "Registration is temporarily unavailable."}


def test_registration_limiter_evicts_oldest_key_at_capacity():
    """PR #83 review (Hydrogen BLOCK): a full key map EVICTS, never rejects.

    The old preserve_active_keys mode 429'd a FRESH key when the oldest
    bucket was still active — an attacker filling the map with fresh keys
    locked everyone else out for the whole window. Now the coldest key is
    dropped to admit the new one.
    """
    from service.ratelimit import SlidingWindowRateLimiter

    limiter = SlidingWindowRateLimiter(max_requests=1, window_seconds=3600, max_keys=1)
    assert limiter.allow("203.0.113.1", now=100) == (True, 0)
    # Map is full and the oldest key is still active: the FRESH key is
    # still admitted (the oldest bucket is evicted instead).
    assert limiter.allow("203.0.113.2", now=101) == (True, 0)
    # The retained key still enforces its own budget.
    assert limiter.allow("203.0.113.2", now=102) == (False, 3599)


def test_fresh_key_never_429_when_key_map_full():
    """Eviction under pressure: flooding fresh keys stays bounded and every
    new key is admitted — a full map never produces a 429 for a fresh key."""
    from service.ratelimit import SlidingWindowRateLimiter

    limiter = SlidingWindowRateLimiter(max_requests=10, window_seconds=60, max_keys=2)
    for i in range(50):
        allowed, _ = limiter.allow(f"2001:db8::{i:x}", now=100.0 + i)
        assert allowed, f"fresh key {i} was rejected on a full map"
    assert len(limiter._hits) <= 2


def test_nonpositive_max_requests_denies_without_index_error():
    """Hydrogen MINOR: max_requests <= 0 used to raise IndexError on dq[0]
    (empty deque still satisfies len(dq) >= max_requests)."""
    from service.ratelimit import SlidingWindowRateLimiter

    limiter = SlidingWindowRateLimiter(max_requests=0, window_seconds=60)
    allowed, retry_after = limiter.allow("203.0.113.1", now=100.0)
    assert allowed is False
    assert retry_after == 60.0
