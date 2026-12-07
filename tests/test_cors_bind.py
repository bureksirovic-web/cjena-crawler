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

import os
import subprocess
import sys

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
    assert s.cors_origins == []


@pytest.mark.parametrize("credentials", ["true", "false"])
def test_wildcard_refused_at_boot(monkeypatch, credentials):
    monkeypatch.setenv("CORS_ALLOW_CREDENTIALS", credentials)
    monkeypatch.setenv("CORS_ORIGINS", "*")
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


def test_default_origin_gets_no_cors_grant(health_client):
    response = health_client.get("/health", headers={"Origin": EVIL})
    assert response.status_code == 200
    assert "access-control-allow-origin" not in response.headers


def test_explicit_origin_preflight():
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            """
from fastapi.testclient import TestClient
from service.main import app

client = TestClient(app)
allowed = 'https://a.example'
headers = {'Origin': allowed, 'Access-Control-Request-Headers': 'authorization'}
for method in ('GET', 'POST'):
    response = client.options('/health', headers={**headers, 'Access-Control-Request-Method': method})
    assert response.status_code == 200, response.text
    assert response.headers['access-control-allow-origin'] == allowed
    assert 'access-control-allow-credentials' not in response.headers
for method in ('PUT', 'DELETE', 'PATCH'):
    response = client.options('/health', headers={**headers, 'Access-Control-Request-Method': method})
    assert response.status_code == 400, response.text
response = client.options('/health', headers={'Origin': 'https://evil.example', 'Access-Control-Request-Method': 'GET'})
assert response.status_code == 400
assert 'access-control-allow-origin' not in response.headers
""",
        ],
        env={
            **os.environ,
            "CORS_ORIGINS": "https://a.example",
            "CORS_ALLOW_CREDENTIALS": "false",
        },
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
