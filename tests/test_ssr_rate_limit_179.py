"""Issue #179: exercise the v2 limiter without a price database."""

import hmac
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from service.config import Settings
from service.ratelimit import SlidingWindowRateLimiter
from service.routers import v2

SHOPPER_A = "203.0.113.10"
SHOPPER_B = "203.0.113.11"
SECRET = "issue-179-fixture"
HEADER = "x-cjena-ssr-client"


def signed(ip: str) -> str:
    return f"{ip} {hmac.digest(SECRET.encode(), ip.encode(), 'sha256').hex()}"


@pytest.fixture
def api(monkeypatch):
    monkeypatch.setenv("TRUST_CLIENT_IP_HEADER", "1")
    monkeypatch.setenv("TRUST_CF_IP", "1")
    monkeypatch.setenv("CJENA_SSR_CLIENT_IP_SECRET", SECRET)
    monkeypatch.setenv("TRUST_X_FORWARDED_FOR", "0")
    monkeypatch.setattr(v2, "settings", Settings())
    monkeypatch.setattr(v2, "_limiter", SlidingWindowRateLimiter(1, clock=lambda: 0))
    db = AsyncMock()
    db.fetch.return_value = [{"code": "boso"}]
    monkeypatch.setattr(v2, "_v2db", lambda: db)
    app = FastAPI()
    app.include_router(v2.router, prefix="/v2")
    return app


@pytest.mark.parametrize("use_proof", [False, True])
def test_179_shoppers_have_separate_v2_budgets(api, use_proof):
    client = TestClient(api, client=("127.0.0.1", 1234))

    def chains(ip):
        headers = {HEADER: signed(ip)} if use_proof else {}
        return client.get("/v2/chains/", headers=headers)

    assert chains(SHOPPER_A).status_code == 200
    denied = chains(SHOPPER_A)
    assert denied.status_code == 429
    assert denied.headers["retry-after"] == "60"
    assert chains(SHOPPER_B).status_code == (200 if use_proof else 429)


@pytest.mark.parametrize(
    "peer, values, trust, secret",
    [
        ("192.0.2.1", [signed(SHOPPER_B)], True, SECRET),
        ("127.0.0.1", [SHOPPER_B], True, SECRET),
        ("127.0.0.1", [signed(SHOPPER_A).replace(SHOPPER_A, SHOPPER_B)], True, SECRET),
        ("127.0.0.1", [signed(SHOPPER_A), signed(SHOPPER_B)], True, SECRET),
        ("127.0.0.1", [signed(SHOPPER_B)], False, SECRET),
        ("127.0.0.1", [signed(SHOPPER_B)], True, ""),
    ],
)
def test_179_untrusted_proof_cannot_change_bucket(
    api, monkeypatch, peer, values, trust, secret
):
    monkeypatch.setattr(v2.settings, "trust_client_ip_header", trust)
    monkeypatch.setattr(v2.settings, "ssr_client_ip_secret", secret)
    client = TestClient(api, client=(peer, 1234))
    assert client.get("/v2/chains/").status_code == 200
    assert (
        client.get("/v2/chains/", headers=[(HEADER, v) for v in values]).status_code
        == 429
    )
