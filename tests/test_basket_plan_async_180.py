"""Tests for cjena-hr#180: basket-plan optimizer off the event loop.

POST /v2/basket/plan/ ran the synchronous O(S^2*I) optimizer directly inside
the async handler on a public, unauthenticated endpoint: one request could
block the whole worker for seconds. These tests prove:

1. the optimizer now runs in a worker thread (``asyncio.to_thread``) — the
   call is observed on a different thread than the event loop's;
2. the event loop stays RESPONSIVE while a plan runs — a trivial concurrent
   await ticks during the (deliberately slowed) optimizer call; without
   ``to_thread`` those ticks can only happen after the handler returns;
3. the documented store bound (80, = basket_opt.TRIPLE_SCAN_MAX_STORES) is
   enforced at the router by SELECTION, not rejection (follow-up to the
   merge gate: a hard 400 would make the frontend hide the plan in demo
   towns like Zagreb): over-cap towns get the 80 stores NEAREST the town
   centre (deterministic tie-break by store_id), chosen BEFORE any price
   lookup; 400 only when the town has no coordinates to rank by;
4. the cap boundary holds end-to-end: 80 stores × 50 items (the documented
   load-test point) is accepted and answered, with wall-clock recorded.

Falsification: tests 1–2 fail against the pre-fix handler (direct call, same
thread, no ticks during the request); the selection tests fail against both
the pre-fix handler (no bound at all) and a hard-400 variant (selection
assertions).
"""

from __future__ import annotations

import asyncio
import datetime as dt
import threading
import time
from decimal import Decimal
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

PLAN_URL = "/v2/basket/plan/"


class FakePool:
    """Minimal in-memory stand-in for the read-only v2 pool.

    Dispatches on SQL text like the FakePool in test_api_basket_plan.py;
    only the queries POST /v2/basket/plan/ issues are handled.
    """

    def __init__(
        self,
        *,
        town: dict[str, Any],
        stores: list[dict[str, Any]],
        products: dict[str, int],
        chain_products: list[dict[str, Any]],
        prices: list[dict[str, Any]],
    ) -> None:
        self.town = town
        self.stores = stores
        self.products = products
        self.chain_products = chain_products
        self.prices = prices
        self.queries: list[str] = []

    async def fetchrow(self, sql: str, *args: Any):
        self.queries.append(sql)
        if "FROM cjena.towns" in sql:
            return dict(self.town)
        return None

    async def fetch(self, sql: str, *args: Any):
        self.queries.append(sql)
        if "FROM cjena.store_town" in sql:
            return [dict(r) for r in self.stores]
        if "FROM public.products" in sql:
            return [
                {"id": pid, "ean": ean}
                for ean in args[0]
                if (pid := self.products.get(ean)) is not None
            ]
        if "FROM public.chain_products" in sql:
            pids = set(args[0])
            return [dict(r) for r in self.chain_products if r["product_id"] in pids]
        if "FROM public.prices" in sql:
            cps = set(args[0])
            return [dict(r) for r in self.prices if r["chain_product_id"] in cps]
        return []


TOWN = {"id": 1, "slug": "zagreb", "name": "Zagreb", "lat": 45.0, "lon": 17.0}


def _make_pool(
    n_stores: int,
    n_items: int,
    *,
    town: dict[str, Any] | None = None,
    far_cheap: bool = False,
) -> FakePool:
    """Synthetic pool: one chain, ``n_stores`` stores, ``n_items`` products.

    Stores sit on a deterministic ray from the town centre (store ``sid`` at
    distance ~``sid``), so the 80-nearest selection is unambiguous. Prices
    are deterministic and pairwise-distinct per (item, store) so no two
    stores share an identical price vector (no dedup) and every store
    carries every item; by default the NEAR stores are cheapest, and
    ``far_cheap=True`` inverts that (the farthest store is cheapest — the
    selection test uses it to prove the far store is dropped).
    """
    town_row = dict(town) if town is not None else dict(TOWN)
    tlat, tlon = town_row.get("lat"), town_row.get("lon")
    stores = [
        {
            "store_id": sid,
            "chain_code": "test",
            "store_code": f"T{sid}",
            "address": f"Ulica {sid}",
            "lat": None if tlat is None else float(tlat) + sid * 0.001,
            "lon": None if tlon is None else float(tlon) + sid * 0.001,
        }
        for sid in range(1, n_stores + 1)
    ]
    products = {f"E{i:03d}": 100 + i for i in range(n_items)}
    chain_products = [
        {"id": 10000 + i, "chain_id": 1, "product_id": pid}
        for i, pid in enumerate(products.values())
    ]
    prices: list[dict[str, Any]] = []
    for i, cp in enumerate(chain_products):
        for sid in range(1, n_stores + 1):
            base = 200 - sid if far_cheap else 100 + sid
            eff = Decimal(base + i) / 100
            prices.append(
                {
                    "chain_product_id": cp["id"],
                    "store_id": sid,
                    "price_date": dt.date(2026, 12, 5),
                    "eff_price": eff,
                    "regular_price": eff,
                    "special_price": None,
                    "unit_price": eff,
                }
            )
    return FakePool(
        town=town_row,
        stores=stores,
        products=products,
        chain_products=chain_products,
        prices=prices,
    )


def _basket(n_items: int) -> list[dict[str, Any]]:
    return [{"ean": f"E{i:03d}", "qty": 1} for i in range(n_items)]


@pytest.fixture
def app_factory(monkeypatch):
    """Build a FastAPI app wired exactly like service/main.py, with a FakePool."""
    import service.routers.v2 as v2mod
    from service.config import settings
    from service.ratelimit import SlidingWindowRateLimiter

    monkeypatch.setattr(v2mod, "_limiter", SlidingWindowRateLimiter(1_000_000))

    def _make(pool: FakePool) -> FastAPI:
        monkeypatch.setattr(settings, "get_v2_db", lambda: pool)
        app = FastAPI()
        app.include_router(v2mod.router, prefix="/v2")
        return app

    return _make


# ---------------------------------------------------------------------------
# 1. The optimizer runs on a worker thread, not the event loop thread.
# ---------------------------------------------------------------------------


def test_optimizer_runs_off_the_event_loop_thread(app_factory, monkeypatch):
    import service.routers.v2 as v2mod

    real = v2mod.optimize_basket
    seen_idents: list[int] = []

    def spy(*args: Any, **kwargs: Any):
        seen_idents.append(threading.get_ident())
        return real(*args, **kwargs)

    monkeypatch.setattr(v2mod, "optimize_basket", spy)
    app = app_factory(_make_pool(3, 2))

    async def main() -> httpx.Response:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            return await client.post(
                PLAN_URL, json={"town": "zagreb", "items": _basket(2)}
            )

    # The event loop (and the handler coroutine) is driven on this thread.
    loop_thread = threading.get_ident()
    r = asyncio.run(main())
    assert r.status_code == 200, r.text
    assert seen_idents, "optimizer was never called"
    # to_thread runs the call in a worker thread: its ident differs from the
    # thread hosting the event loop. A direct call would record loop_thread.
    assert all(ident != loop_thread for ident in seen_idents), (
        f"optimizer ran on the event-loop thread {seen_idents} == {loop_thread}"
    )


# ---------------------------------------------------------------------------
# 2. The event loop stays responsive while a plan runs.
# ---------------------------------------------------------------------------


def test_event_loop_responsive_while_plan_runs(app_factory, monkeypatch):
    import service.routers.v2 as v2mod

    real = v2mod.optimize_basket

    def slow(*args: Any, **kwargs: Any):
        # Stand in for the optimizer's CPU: block this thread briefly.
        time.sleep(0.4)
        return real(*args, **kwargs)

    monkeypatch.setattr(v2mod, "optimize_basket", slow)
    app = app_factory(_make_pool(3, 2))

    async def main() -> tuple[list[float], bool]:
        request_done = False
        tick_times: list[float] = []
        t0 = time.monotonic()

        async def ticker() -> None:
            while not request_done:
                await asyncio.sleep(0.02)
                tick_times.append(time.monotonic() - t0)

        async def do_request() -> None:
            nonlocal request_done
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://test"
            ) as client:
                r = await client.post(
                    PLAN_URL, json={"town": "zagreb", "items": _basket(2)}
                )
            assert r.status_code == 200, r.text
            request_done = True

        await asyncio.gather(do_request(), ticker())
        return tick_times, request_done

    ticks, done = asyncio.run(main())
    assert done
    # With the optimizer in a worker thread, the ticker fires many times
    # WHILE the request is in flight. With a direct (blocking) call the loop
    # is stalled for the whole 0.4 s sleep: the first tick can only land
    # after the handler returned.
    assert len(ticks) >= 5, f"loop stalled: only {len(ticks)} ticks during a 0.4 s plan"
    assert any(t < 0.3 for t in ticks), f"no tick during the plan: {ticks}"


# ---------------------------------------------------------------------------
# 3. The documented store bound (80) is enforced by nearest-80 SELECTION
#    (follow-up to the merge gate: a hard 400 hides the plan in demo towns
#    like Zagreb), deterministic, and 400 only without town coordinates.
# ---------------------------------------------------------------------------


def test_over_cap_selects_nearest_80_deterministically(app_factory):
    from service.routers.v2 import MAX_PLAN_STORES

    assert MAX_PLAN_STORES == 80, "documented bound changed"
    # far_cheap: the FARTHEST store (81) has the cheapest prices. Under
    # cjena-hr#247 price-first selection it is COMPLETE, so it now WINS
    # the over-cap subset (pre-#247 it was dropped by nearest-80).
    pool = _make_pool(81, 2, far_cheap=True)
    client = TestClient(app_factory(pool))
    r1 = client.post(PLAN_URL, json={"town": "zagreb", "items": _basket(2)})
    r2 = client.post(PLAN_URL, json={"town": "zagreb", "items": _basket(2)})
    assert r1.status_code == 200, r1.text
    body = r1.json()
    assert body["stores_considered"] == 80
    # cjena-hr#247 (orchestrator-granted flip): the farthest (cheapest)
    # COMPLETE store now WINS the over-cap selection — price-first ranking
    # replaces the old distance-only nearest-80 rule (pre-#247 this was
    # `!= "81"`).
    assert body["single"]["store_id"] == "81"
    # Determinism: two identical requests → byte-identical responses.
    assert r1.content == r2.content


def test_over_cap_without_town_coords_is_400(app_factory):
    from service.routers.v2 import MAX_PLAN_STORES

    pool = _make_pool(
        81,
        2,
        town={"id": 1, "slug": "zagreb", "name": "Zagreb", "lat": None, "lon": None},
    )
    client = TestClient(app_factory(pool))
    t0 = time.monotonic()
    r = client.post(PLAN_URL, json={"town": "zagreb", "items": _basket(2)})
    elapsed = time.monotonic() - t0
    assert r.status_code == 400, r.text
    assert str(MAX_PLAN_STORES) in r.json()["detail"]
    # Rejection, not a stall: no price query ran, no optimizer CPU spent.
    assert not any("FROM public.prices" in q for q in pool.queries), pool.queries
    assert elapsed < 5.0


def test_at_cap_store_count_is_accepted(app_factory):
    pool = _make_pool(80, 2)
    client = TestClient(app_factory(pool))
    r = client.post(PLAN_URL, json={"town": "zagreb", "items": _basket(2)})
    assert r.status_code == 200, r.text
    assert r.json()["stores_considered"] == 80


# ---------------------------------------------------------------------------
# 4. Load point: 80 stores × 50 items (the documented cap) end-to-end.
# ---------------------------------------------------------------------------


def test_cap_load_80_stores_50_items(app_factory):
    pool = _make_pool(80, 50)
    client = TestClient(app_factory(pool))
    t0 = time.monotonic()
    r = client.post(PLAN_URL, json={"town": "zagreb", "items": _basket(50)})
    elapsed = time.monotonic() - t0
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["stores_considered"] == 80
    assert body["basket_size"] == 50
    # The cap load point must stay bounded; 10 s is generous headroom over
    # the measured 8–28 ms (issue #180). A regression that re-blocks or
    # explodes the scan shows up here or in the evidence loadtest.
    print(
        f"\n[180] 80 stores x 50 items end-to-end wall-clock: {elapsed * 1000:.1f} ms"
    )
    assert elapsed < 10.0


def test_plan_keeps_pseudo_ean_when_normalizer_returns_none(app_factory, monkeypatch):
    from service.routers import v2

    ean = "test:123"
    pool = _make_pool(1, 1)
    pool.products[ean] = pool.products.pop("E000")
    real_normalize = v2.normalize_barcode
    monkeypatch.setattr(
        v2,
        "normalize_barcode",
        lambda value: None if value == ean else real_normalize(value),
    )
    response = TestClient(app_factory(pool)).post(
        PLAN_URL, json={"town": "zagreb", "items": [{"ean": ean, "qty": 2}]}
    )
    assert response.status_code == 200, response.text
    assert response.json()["single"]["total"] == 2.02
