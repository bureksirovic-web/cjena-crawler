"""Exercise the v2 limiter without a price database (issues #179 and #260)."""

import asyncio
import hmac
from collections import Counter
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI, Request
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


def test_260_concurrent_signed_shoppers_have_separate_v2_budgets(api, monkeypatch):
    # Explicit default-off (Luna FIX #261): the `api` fixture set
    # TRUST_CLIENT_IP_HEADER=1, so pin it back to "0" instead of relying on
    # the variable being absent, and assert the effective setting is False
    # before any request exercises the per-IP bucket.
    monkeypatch.setenv("TRUST_CLIENT_IP_HEADER", "0")
    monkeypatch.delenv("V2_RATE_LIMIT_PER_MIN", raising=False)
    settings = Settings()
    assert settings.trust_client_ip_header is False
    monkeypatch.setattr(v2, "settings", settings)
    monkeypatch.setattr(
        v2,
        "_limiter",
        SlidingWindowRateLimiter(settings.v2_rate_limit_per_min, clock=lambda: 0),
    )
    path = "/v2/chains/"

    def client(ip: str, headers: dict[str, str] | None = None) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            transport=httpx.ASGITransport(app=api, client=(ip, 1234)),
            base_url="http://test",
            headers=headers,
        )

    async def shop(ip: str) -> list[int]:
        statuses: list[int] = []
        headers = {HEADER: signed(ip), "cf-connecting-ip": "127.0.0.1"}
        async with client("127.0.0.1", headers) as ssr:
            for _ in range(46):
                statuses.append((await ssr.get(path)).status_code)
                await asyncio.sleep(0)  # Interleave eight independent sessions.
        return statuses

    async def run():
        async with client("127.0.0.1") as local:
            for _ in range(120):
                assert (await local.get(path)).status_code == 200
            assert (await local.get(path)).status_code == 429
            unsigned = await local.get(path, headers={"x-cjena-client-ip": SHOPPER_A})
            assert unsigned.status_code == 429

        # A direct client and that same shopper's SSR requests share one budget.
        async with client(SHOPPER_A) as direct:
            for _ in range(74):
                assert (await direct.get(path)).status_code == 200

            shoppers = await asyncio.gather(
                *(shop(f"203.0.113.{host}") for host in range(10, 18))
            )
            assert Counter(status for visits in shoppers for status in visits) == {
                200: 368
            }

            denied = await direct.get(path)
            assert denied.status_code == 429
            assert denied.headers["retry-after"] == "60"
            async with client("127.0.0.1", {HEADER: signed(SHOPPER_A)}) as ssr:
                assert (await ssr.get(path)).status_code == 429

        async with client("192.0.2.1") as public:
            for _ in range(120):
                assert (await public.get(path)).status_code == 200
            assert (await public.get(path)).status_code == 429

    asyncio.run(run())


@pytest.mark.parametrize("trust_proxy, expected", [(False, 429), (True, 200)])
def test_260_other_limiters_keep_legacy_ssr_policy(
    api, monkeypatch, trust_proxy, expected
):
    monkeypatch.setattr(v2.settings, "trust_client_ip_header", trust_proxy)
    limiter = SlidingWindowRateLimiter(1, clock=lambda: 0)

    @api.get("/other-limiter/")
    async def other_limiter(request: Request):
        v2.check_rate_limit(request, limiter)

    client = TestClient(api, client=("127.0.0.1", 1234))
    assert client.get("/other-limiter/").status_code == 200
    response = client.get("/other-limiter/", headers={HEADER: signed(SHOPPER_A)})
    assert response.status_code == expected


@pytest.mark.parametrize(
    "peer, values, trust, secret",
    [
        ("192.0.2.1", [signed(SHOPPER_B)], True, SECRET),
        ("127.0.0.1", [SHOPPER_B], True, SECRET),
        ("127.0.0.1", [signed(SHOPPER_A).replace(SHOPPER_A, SHOPPER_B)], True, SECRET),
        ("127.0.0.1", [signed(SHOPPER_A), signed(SHOPPER_B)], True, SECRET),
        ("127.0.0.1", [signed(SHOPPER_B)], True, ""),
        ("127.0.0.1", [signed(SHOPPER_B)], False, ""),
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
