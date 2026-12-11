"""Exercise the v2 limiter without a price database (issues #179, #260, #290)."""

import asyncio
import hmac
import logging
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
    # RC5-T1 (#290): signed SSR calls route to their own bucket; give it the
    # same 1-request budget so the trust-separation assertions below observe
    # bucket separation, not budget size.
    monkeypatch.setattr(
        v2, "_ssr_limiter", SlidingWindowRateLimiter(1, clock=lambda: 0), raising=False
    )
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
    # RC5-T1 (#290): signed SSR traffic now routes to the dedicated SSR bucket.
    # Give it the real configured budget (default 1200/min) so the eight
    # concurrent shoppers below exercise separation, not bucket size.
    monkeypatch.setattr(
        v2,
        "_ssr_limiter",
        SlidingWindowRateLimiter(settings.v2_ssr_rate_limit_per_min, clock=lambda: 0),
        raising=False,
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

        # RC5-T1 (#290) rewrites the pre-#290 shared-budget block below: the
        # direct client and that same shopper's SSR requests NO LONGER share
        # one budget. New separation contract: direct stays capped at 120 on
        # its own key, the SSR burst runs on the dedicated bucket, and
        # neither side exhausts the other.
        async with client(SHOPPER_A) as direct:
            for _ in range(74):
                assert (await direct.get(path)).status_code == 200

            shoppers = await asyncio.gather(
                *(shop(f"203.0.113.{host}") for host in range(10, 18))
            )
            assert Counter(status for visits in shoppers for status in visits) == {
                200: 368
            }

            # The direct budget is independent of the SSR burst above: it
            # still caps at the per-IP limit on its own key (74 + 46 = 120).
            for _ in range(46):
                assert (await direct.get(path)).status_code == 200
            denied = await direct.get(path)
            assert denied.status_code == 429
            assert denied.headers["retry-after"] == "60"

            # The same shopper's signed SSR traffic is NOT throttled by the
            # exhausted direct budget — it runs on the dedicated SSR bucket.
            async with client("127.0.0.1", {HEADER: signed(SHOPPER_A)}) as ssr:
                assert (await ssr.get(path)).status_code == 200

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


# --------------------------------------------------------------------------
# RC5-T1 (issue #290): the dedicated SSR limiter bucket.
#
# Before #290 a signed SSR loopback call shared the public 120/min budget
# with the shopper's direct calls. After #290 a VERIFIED signed-SSR proof
# routes to its own bucket (V2_SSR_RATE_LIMIT_PER_MIN, default 1200/min);
# unsigned loopback and public callers keep the public bucket unchanged.
# Every count asserted below is one the OLD shared 120/min bucket would
# reject (Astra critique B).
# --------------------------------------------------------------------------


@pytest.fixture
def api_290(monkeypatch):
    """Production-shaped budgets: public 120/min, SSR 1200/min."""
    monkeypatch.setenv("TRUST_CLIENT_IP_HEADER", "1")
    monkeypatch.setenv("TRUST_CF_IP", "1")
    monkeypatch.setenv("CJENA_SSR_CLIENT_IP_SECRET", SECRET)
    monkeypatch.setenv("TRUST_X_FORWARDED_FOR", "0")
    monkeypatch.setenv("V2_RATE_LIMIT_PER_MIN", "120")
    monkeypatch.setenv("V2_SSR_RATE_LIMIT_PER_MIN", "1200")
    monkeypatch.setattr(v2, "settings", Settings())
    monkeypatch.setattr(
        v2, "_limiter", SlidingWindowRateLimiter(120, clock=lambda: 0), raising=False
    )
    monkeypatch.setattr(
        v2,
        "_ssr_limiter",
        SlidingWindowRateLimiter(1200, clock=lambda: 0),
        raising=False,
    )
    db = AsyncMock()
    db.fetch.return_value = [{"code": "boso"}]
    monkeypatch.setattr(v2, "_v2db", lambda: db)
    app = FastAPI()
    app.include_router(v2.router, prefix="/v2")
    return app


def test_290_eight_signed_shoppers_keep_full_ssr_budget(api_290):
    """8 signed SSR identities x 200 calls each: all 1600 return 200.

    200 calls per shopper is past the OLD shared 120/min bucket, so this
    fails pre-#290; on the dedicated SSR bucket (1200/min) every identity
    keeps its own budget.
    """
    path = "/v2/chains/"

    async def shop(host: int) -> list[int]:
        ip = f"203.0.113.{host}"
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=api_290, client=("127.0.0.1", 1234)),
            base_url="http://test",
            headers={HEADER: signed(ip)},
        ) as ssr:
            statuses: list[int] = []
            for _ in range(200):
                statuses.append((await ssr.get(path)).status_code)
                await asyncio.sleep(0)  # Interleave eight independent sessions.
            return statuses

    async def run():
        results = await asyncio.gather(*(shop(host) for host in range(20, 28)))
        assert Counter(status for visits in results for status in visits) == {200: 1600}

    asyncio.run(run())


def test_290_direct_calls_still_capped_at_120(api_290):
    """One shopper's DIRECT calls keep the public budget: 120 succeed, the
    121st is 429 — unchanged from before #290."""
    client = TestClient(api_290, client=("203.0.113.30", 1234))
    for _ in range(120):
        assert client.get("/v2/chains/").status_code == 200
    denied = client.get("/v2/chains/")
    assert denied.status_code == 429
    assert denied.headers["retry-after"] == "60"


def test_290_unsigned_loopback_still_capped_at_120(api_290):
    """Unsigned loopback calls keep the public bucket: 120 succeed, the
    121st is 429 — the SSR bucket never sees them."""
    client = TestClient(api_290, client=("127.0.0.1", 1234))
    for _ in range(120):
        assert client.get("/v2/chains/").status_code == 200
    assert client.get("/v2/chains/").status_code == 429


def test_290_bad_signature_falls_back_to_public_bucket(api_290):
    """A forged signature (valid shape, wrong MAC) never reaches the SSR
    bucket: the caller is capped at 120 like any public client, and a later
    valid proof still gets its own untouched budget."""
    client = TestClient(api_290, client=("127.0.0.1", 1234))
    forged = {HEADER: f"203.0.113.99 {'0' * 64}"}
    for _ in range(120):
        assert client.get("/v2/chains/", headers=forged).status_code == 200
    denied = client.get("/v2/chains/", headers=forged)
    assert denied.status_code == 429
    # The forged calls exhausted only the public bucket; the SSR bucket is
    # still fresh for a verified identity.
    valid = {HEADER: signed(SHOPPER_A)}
    assert client.get("/v2/chains/", headers=valid).status_code == 200


def test_290_shared_proxy_ip_does_not_merge_buckets(api_290):
    """Shared-IP burst: 8 signed identities behind ONE cf-connecting-ip.

    The verified proof IP takes precedence over the proxy header, so each
    identity keeps its own SSR bucket: all 8 x 200 = 1600 calls return 200.
    If the shared proxy IP were the key, the 1200/min bucket would exhaust
    at call 1201.
    """
    path = "/v2/chains/"
    shared_proxy_ip = "198.51.100.9"

    async def shop(host: int) -> list[int]:
        ip = f"203.0.113.{host}"
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=api_290, client=("127.0.0.1", 1234)),
            base_url="http://test",
            headers={HEADER: signed(ip), "cf-connecting-ip": shared_proxy_ip},
        ) as ssr:
            statuses: list[int] = []
            for _ in range(200):
                statuses.append((await ssr.get(path)).status_code)
                await asyncio.sleep(0)
            return statuses

    async def run():
        results = await asyncio.gather(*(shop(host) for host in range(30, 38)))
        assert Counter(status for visits in results for status in visits) == {200: 1600}

    asyncio.run(run())


def test_290_secret_unset_matches_legacy_and_warns_once(api_290, monkeypatch, caplog):
    """Secret unset => behaviour IDENTICAL to today plus exactly ONE
    startup warning.

    Without CJENA_SSR_CLIENT_IP_SECRET a signed proof can never validate,
    so the call shares the public 120/min bucket (429 at 121) exactly as
    before #290 — and the operator gets one warning that the dedicated
    bucket is unused, never one per request or per Settings build.
    """
    monkeypatch.setattr(v2.settings, "ssr_client_ip_secret", "")
    monkeypatch.setattr(v2, "_ssr_secret_warning_emitted", False)

    # Legacy behaviour: signed header present but secret unset -> public
    # bucket -> capped at 120 exactly like every other caller.
    client = TestClient(api_290, client=("127.0.0.1", 1234))
    headers = {HEADER: signed(SHOPPER_A)}
    for _ in range(120):
        assert client.get("/v2/chains/", headers=headers).status_code == 200
    assert client.get("/v2/chains/", headers=headers).status_code == 429

    # Exactly ONE warning with the secret unset — a second call is silent.
    with caplog.at_level(logging.WARNING, logger="service.routers.v2"):
        v2._warn_ssr_secret_unset()
        unset_warnings = [r for r in caplog.records if r.name == "service.routers.v2"]
        assert len(unset_warnings) == 1
        v2._warn_ssr_secret_unset()
        assert len([r for r in caplog.records if r.name == "service.routers.v2"]) == 1

    # And NO warning at all when the secret IS set.
    monkeypatch.setattr(v2.settings, "ssr_client_ip_secret", SECRET)
    monkeypatch.setattr(v2, "_ssr_secret_warning_emitted", False)
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="service.routers.v2"):
        v2._warn_ssr_secret_unset()
    assert [r for r in caplog.records if r.name == "service.routers.v2"] == []
