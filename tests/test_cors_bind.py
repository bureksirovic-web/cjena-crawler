"""Issue #57 regression tests: CORS credentials + default bind address.

Falsification protocol (ran 2026-12-06, lane cors-fix): with the fix reverted
(`git stash` in fork/), every test in this file FAILS — quoted in
cors-fix-report.md. A test that passes both with and without the fix would be
decoration.

Two classes of test here:

1. Config tests — instantiate Settings() directly with env vars patched.
   No DB, no app, no skips: they must run everywhere.
2. App-behaviour tests — drive the REAL app (service.main) through
   TestClient and assert on the CORS headers it actually sends. /health
   needs no DB, so these run without a database too (no skips).

The browser rule these assert against (Fetch spec, credentials mode
'include'): a response is only usable for a CREDENTIALED cross-origin
request if it carries Access-Control-Allow-Credentials: true AND a
non-wildcard Access-Control-Allow-Origin. Pre-fix, Starlette 0.46.2 sent
ACAC: true with a reflected origin for ANY origin carrying a cookie —
i.e. any website could make credentialed cross-origin requests. Post-fix,
credentials are off unless an operator opts in with an explicit origin list.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from service.config import Settings

EVIL = "https://evil.example"


# --------------------------------------------------------------------------
# 1. Bind address (issue #57, defect 2)
# --------------------------------------------------------------------------


def test_default_bind_is_loopback(monkeypatch):
    """Safe default: with HOST unset the API binds loopback only, so a rig
    demo is not exposed to the whole tailnet/LAN by default."""
    monkeypatch.delenv("HOST", raising=False)
    assert Settings().host == "127.0.0.1"


def test_host_env_override_still_widens_bind(monkeypatch):
    """The owner's escape hatch must survive: HOST=0.0.0.0 (or a specific
    interface) still widens the bind. Changing the default must not make
    widening impossible."""
    monkeypatch.setenv("HOST", "0.0.0.0")
    assert Settings().host == "0.0.0.0"


# --------------------------------------------------------------------------
# 2. CORS config (issue #57, defect 1)
# --------------------------------------------------------------------------


def test_cors_credentials_default_off(monkeypatch):
    """The public API needs no credentialed CORS: credentials default off."""
    monkeypatch.delenv("CORS_ALLOW_CREDENTIALS", raising=False)
    monkeypatch.delenv("CORS_ORIGINS", raising=False)
    s = Settings()
    assert s.cors_allow_credentials is False
    assert s.cors_origins == ["*"]


def test_wildcard_plus_credentials_refused_at_boot(monkeypatch):
    """The exact issue-#57 combination (wildcard origins + credentials) is
    refused at construction, so it cannot be re-introduced by env alone."""
    monkeypatch.setenv("CORS_ALLOW_CREDENTIALS", "true")
    monkeypatch.delenv("CORS_ORIGINS", raising=False)
    with pytest.raises(ValueError, match="CORS_ORIGINS"):
        Settings()


def test_explicit_origins_may_enable_credentials(monkeypatch):
    """An operator who genuinely needs credentialed CORS must name origins;
    that combination is accepted and the list is parsed."""
    monkeypatch.setenv("CORS_ALLOW_CREDENTIALS", "true")
    monkeypatch.setenv("CORS_ORIGINS", "https://a.example, https://b.example")
    s = Settings()
    assert s.cors_allow_credentials is True
    assert s.cors_origins == ["https://a.example", "https://b.example"]


# --------------------------------------------------------------------------
# 3. App behaviour — the headers the REAL app sends (no DB needed: /health)
# --------------------------------------------------------------------------


@pytest.fixture(scope="module")
def health_client():
    # No context manager on purpose: `with TestClient(...)` runs the app
    # lifespan, which connects the DB pools. /health needs no DB, and these
    # tests must run (never skip) without one.
    import service.main as main

    return TestClient(main.app)


def test_credentialed_request_from_foreign_origin_is_not_enabled(health_client):
    """THE falsifying case. A request from an untrusted origin that carries a
    cookie is a credentialed cross-origin request. Pre-fix the app answered
    Access-Control-Allow-Credentials: true with the evil origin reflected —
    a browser would ACCEPT it (measured: scratch/cors-probe.py, case 1).
    Post-fix the app must not enable credentialed CORS at all."""
    r = health_client.get("/health", headers={"Origin": EVIL, "Cookie": "session=x"})
    assert r.status_code == 200
    assert "access-control-allow-credentials" not in r.headers, (
        "credentialed CORS is enabled for an arbitrary origin — the issue #57 "
        "misconfiguration is back"
    )


def test_public_read_still_allowed_from_any_origin(health_client):
    """The fix must not break the public API's purpose: an ordinary
    (non-credentialed) read from ANY origin still gets
    Access-Control-Allow-Origin: * and no credentials header."""
    r = health_client.get("/health", headers={"Origin": EVIL})
    assert r.status_code == 200
    assert r.headers.get("access-control-allow-origin") == "*"
    assert "access-control-allow-credentials" not in r.headers


def test_preflight_get_with_authorization_succeeds(health_client):
    """A browser preflight for GET + Authorization (what /v1 consumers send)
    must still pass, without enabling credentials."""
    r = health_client.options(
        "/health",
        headers={
            "Origin": EVIL,
            "Access-Control-Request-Method": "GET",
            "Access-Control-Request-Headers": "authorization",
        },
    )
    assert r.status_code == 200
    assert r.headers.get("access-control-allow-origin") == "*"
    assert "access-control-allow-credentials" not in r.headers
    assert "GET" in r.headers.get("access-control-allow-methods", "")


def test_preflight_rejects_methods_the_routes_do_not_have(health_client):
    """The middleware refuses methods the app does not serve (400), not
    waved through with allow-methods: * as it was pre-fix.

    Since issue #66 the app serves GET and POST (POST only on the
    registration route /v2/users/), so a POST preflight is now ALLOWED;
    PUT/DELETE/PATCH remain refused — the allow-list is still bounded by
    what the routes actually use."""
    r = health_client.options(
        "/health",
        headers={"Origin": EVIL, "Access-Control-Request-Method": "POST"},
    )
    assert r.status_code == 200  # POST is a served method since #66
    assert "POST" in r.headers.get("access-control-allow-methods", "")
    for method in ("PUT", "DELETE", "PATCH"):
        r = health_client.options(
            "/health",
            headers={"Origin": EVIL, "Access-Control-Request-Method": method},
        )
        assert r.status_code == 400, method
        assert "Disallowed CORS method" in r.text
