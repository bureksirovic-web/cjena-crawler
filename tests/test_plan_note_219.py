"""Regression tests for cjena-crawler#219: the plan note must not claim an
absolute the capped store subset cannot support.

POST /v2/basket/plan/ bounds its optimiser input at MAX_PLAN_STORES (80)
stores for over-cap towns (cjena-hr#180; the subset selection is #247).
The optimiser's ``uncarryable`` note was phrased absolutely — "N item(s)
carried by no store" — which is false whenever a carrying store sits
outside the considered subset: GET /v2/basket/ prices that item in the
FULL town store set for the same ``as_of``, so the two views contradicted
each other (live shape: Zagreb, 701 mapped stores).

Fix under test: over-cap plans pass ``store_set_capped=True`` to
``optimize_basket``, which scopes the note to the considered set
("not carried by any of the N stores considered"). Within-cap plans keep
the absolute phrasing — there the claim covers every store in the town
and stays true.

Falsification: against the pre-fix handler the scoped tests fail — the
over-cap note says "carried by no store" even though the basket view
prices the item in the town; the within-cap test holds both pre- and
post-fix (contract preservation).
"""

from __future__ import annotations

import datetime as dt
from decimal import Decimal
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

PLAN_URL = "/v2/basket/plan/"
BASKET_URL = "/v2/basket/"


class FakePool:
    """Minimal in-memory stand-in for the read-only v2 pool.

    Dispatches on SQL text like the FakePool in test_plan_cap_complete_247;
    handles the queries POST /v2/basket/plan/ AND GET /v2/basket/ issue.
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

    async def fetchrow(self, sql: str, *args: Any):
        if "FROM cjena.towns" in sql:
            return dict(self.town)
        return None

    async def fetch(self, sql: str, *args: Any):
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


def _stores(n: int) -> list[dict[str, Any]]:
    """Stores 1..n on a deterministic ray from the town centre: store ``sid``
    sits at distance ~``sid`` (larger sid = farther), so distance-based
    selection is unambiguous."""
    tlat, tlon = TOWN["lat"], TOWN["lon"]
    return [
        {
            "store_id": sid,
            "chain_code": "test",
            "store_code": f"T{sid}",
            "address": f"Ulica {sid}",
            "lat": float(tlat) + sid * 0.001,
            "lon": float(tlon) + sid * 0.001,
        }
        for sid in range(1, n + 1)
    ]


def _catalog(n_items: int) -> tuple[dict[str, int], list[dict[str, Any]]]:
    """Two fixed products E000/E001 (or n_items of them) with stable ids."""
    products = {f"E{i:03d}": 100 + i for i in range(n_items)}
    chain_products = [
        {"id": 10000 + i, "chain_id": 1, "product_id": pid}
        for i, pid in enumerate(products.values())
    ]
    return products, chain_products


def _price_row(cp_id: int, store_id: int, eff: str) -> dict[str, Any]:
    d = Decimal(eff)
    return {
        "chain_product_id": cp_id,
        "store_id": store_id,
        "price_date": dt.date(2026, 12, 5),
        "eff_price": d,
        "regular_price": d,
        "special_price": None,
        "unit_price": d,
    }


def _pool(stores: list[dict[str, Any]], prices: list[dict[str, Any]]) -> FakePool:
    products, chain_products = _catalog(2)
    return FakePool(
        town=dict(TOWN),
        stores=stores,
        products=products,
        chain_products=chain_products,
        prices=prices,
    )


def _basket() -> list[dict[str, Any]]:
    return [{"ean": "E000", "qty": 1}, {"ean": "E001", "qty": 1}]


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
# (a) Over-cap town: the only carrying store lies outside the 80-subset.
# ---------------------------------------------------------------------------


def _carrier_outside_subset_pool() -> FakePool:
    """81 stores; E000 is carried by the 80 NEAREST stores, E001 ONLY by the
    farthest store 81 — outside the nearest-80 subset (no store is complete,
    so #247 degenerates to the pre-#247 nearest-80 selection)."""
    from service.routers.v2 import MAX_PLAN_STORES

    stores = _stores(MAX_PLAN_STORES + 1)
    prices: list[dict[str, Any]] = []
    for sid in range(1, MAX_PLAN_STORES + 1):  # E000: the nearest 80 stores
        prices.append(_price_row(10000, sid, "1.00"))
    prices.append(_price_row(10001, MAX_PLAN_STORES + 1, "2.00"))  # E001: far store
    return _pool(stores, prices)


def test_over_cap_note_is_scoped_not_absolute(app_factory):
    """The plan note must not assert 'carried by no store' when the claim
    only covers the capped subset: it is scoped to the considered stores."""
    from service.routers.v2 import MAX_PLAN_STORES

    client = TestClient(app_factory(_carrier_outside_subset_pool()))
    r = client.post(PLAN_URL, json={"town": "zagreb", "items": _basket()})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["stores_considered"] == MAX_PLAN_STORES
    assert body["recommendation"] == "none"
    scoped = f"not carried by any of the {MAX_PLAN_STORES} stores considered"
    assert scoped in body["note"], body["note"]
    assert scoped in body["pair_reason"], body["pair_reason"]
    assert scoped in body["three_store_reason"], body["three_store_reason"]
    # The absolute claim must be gone everywhere the note surfaces it.
    assert "carried by no store" not in body["note"]
    assert "E001" in body["note"]


def test_basket_view_prices_item_plan_note_agrees(app_factory):
    """Same town, same as_of: GET /v2/basket/ prices E001 in the town (the
    far store carries it), so the plan note must not claim the item is
    carried nowhere — the scoped note is the agreeing answer."""
    client = TestClient(app_factory(_carrier_outside_subset_pool()))
    basket_r = client.get(BASKET_URL, params={"town": "zagreb", "eans": "E000,E001"})
    assert basket_r.status_code == 200, basket_r.text
    plan_r = client.post(PLAN_URL, json={"town": "zagreb", "items": _basket()})
    assert plan_r.status_code == 200, plan_r.text
    basket_body = basket_r.json()
    plan_body = plan_r.json()
    # The two views speak for the same as_of.
    assert basket_body["as_of"] == plan_body["as_of"]
    # The basket view (full town store set) prices E001 somewhere: the far
    # store T81 carries it even though the plan's subset does not include it.
    carriers = [
        s["store_code"]
        for s in basket_body["stores"]
        for item in s["items"]
        if item["ean"] == "E001" and item["price"] is not None
    ]
    assert carriers, "basket view must price E001 in the town"
    # ... and the plan note agrees: scoped to the considered subset, never
    # the absolute "carried by no store" the basket view contradicts.
    assert "carried by no store" not in plan_body["note"]
    assert "not carried by any of the 80 stores considered" in plan_body["note"]


# ---------------------------------------------------------------------------
# (b) Within-cap town: the absolute claim is TRUE — keep the old wording.
# ---------------------------------------------------------------------------


def test_within_cap_note_stays_absolute(app_factory):
    """With every store in the town considered, 'carried by no store' is an
    accurate absolute claim and the wording must not change (contract
    preservation; the #247 within-cap golden compares byte-identical)."""
    stores = _stores(5)
    prices: list[dict[str, Any]] = []
    for sid in range(1, 6):  # E000 everywhere; E001 carried by NOBODY
        prices.append(_price_row(10000, sid, "1.00"))
    client = TestClient(app_factory(_pool(stores, prices)))
    r = client.post(PLAN_URL, json={"town": "zagreb", "items": _basket()})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["recommendation"] == "none"
    assert "carried by no store" in body["note"], body["note"]
    assert "stores considered" not in body["note"], body["note"]


# ---------------------------------------------------------------------------
# (c) Optimiser unit level: the new flag scopes the note, default does not.
# ---------------------------------------------------------------------------


def test_optimize_basket_store_set_capped_flag():
    from service.basket_opt import StorePrices, optimize_basket

    stores = [
        StorePrices("A", "A", "alpha", {"x": 1.00}),
        StorePrices("B", "B", "beta", {"y": 2.00}),
    ]
    basket = {"x": 1, "y": 1, "ghost": 1}
    default = optimize_basket(stores, basket)
    capped = optimize_basket(stores, basket, store_set_capped=True)
    assert default.pair_reason is not None
    assert default.three_store_reason is not None
    assert "carried by no store" in default.pair_reason
    assert "carried by no store" in default.three_store_reason
    assert capped.pair_reason is not None
    assert capped.three_store_reason is not None
    assert "not carried by any of the 2 stores considered" in capped.pair_reason
    assert "not carried by any of the 2 stores considered" in capped.three_store_reason
    # The scoped note still names the items.
    assert "ghost" in capped.pair_reason
