"""Tests for cjena-hr#247: the basket-plan cap must keep the cheapest COMPLETE store.

POST /v2/basket/plan/ capped its optimiser input at the MAX_PLAN_STORES (80)
stores NEAREST the town centre (cjena-hr#180). The optimiser only scores
stores carrying EVERY basket item for the "single" recommendation (rule F7),
so a distance-only cap silently dropped the true cheapest complete store.

Live case (Zagreb, 702 mapped store_town rows): GET /v2/basket/ ranked
Konzum Aleja Javora 2A (store 0010, 8,20 €, 6.8 km from the centre) the
cheapest, while the plan note said "Buy everything at Spar Jurja Zerjavica 2
for €8.40" — Spar 87082 (1.1 km) won only because the 80-nearest subset
excluded Konzum. Two contradictory "cheapest" answers for one town.

Fix under test: for over-cap towns the subset is selected by COMPLETE-basket
price FIRST — stores carrying every requested EAN are ranked by that store's
basket total (tie-break: squared distance to the town centre, then store_id);
stores that cannot carry the whole basket can never win "single", so they
fill any remaining slots by distance and rank last. Kept: the ≤80 bound, the
response contract, the 400-only-when-no-town-coords behaviour, and
determinism. Towns within the cap are untouched (byte-identical).

Falsification: the (a) tests fail against the pre-fix handler — the
nearest-80 selection drops the far cheapest complete store, so "single" is
either a nearer, pricier store (a1) or None (a2). The within-cap, fallback
and determinism tests hold both pre- and post-fix (contract preservation).
"""

from __future__ import annotations

import datetime as dt
import json
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

PLAN_URL = "/v2/basket/plan/"
GOLDEN_PATH = (
    Path(__file__).resolve().parent.parent
    / "evidence"
    / "plan-cap-247"
    / "within-cap-golden.json"
)


class FakePool:
    """Minimal in-memory stand-in for the read-only v2 pool.

    Dispatches on SQL text like the FakePool in test_basket_plan_async_180;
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
# (a) Over-cap town: the cheapest COMPLETE store is far from the centre.
# ---------------------------------------------------------------------------


def test_over_cap_picks_far_cheapest_complete_store(app_factory):
    """a1: 81 complete stores; the FARTHEST (81) is the cheapest.

    Pre-fix (nearest-80): store 81 is dropped and "single" is a nearer,
    pricier store (store 1). Post-fix: store 81 wins — the true cheapest
    complete store — even though it is the farthest away.
    """
    from service.routers.v2 import MAX_PLAN_STORES

    stores = _stores(81)
    prices: list[dict[str, Any]] = []
    for cp in (10000, 10001):
        # Store 81: complete and cheapest (€1.00 per item → €2.00 total).
        prices.append(_price_row(cp, 81, "1.00"))
        # Stores 1..80: complete but expensive, increasing with sid.
        for sid in range(1, 81):
            prices.append(_price_row(cp, sid, f"{50 + sid // 100}.{sid % 100:02d}"))
    pool = _pool(stores, prices)
    client = TestClient(app_factory(pool))
    r = client.post(PLAN_URL, json={"town": "zagreb", "items": _basket()})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["stores_considered"] == MAX_PLAN_STORES
    assert body["recommendation"] == "single"
    # The far cheapest COMPLETE store must win, not the nearest pricey one.
    assert body["single"]["store_id"] == "81", body["single"]
    assert body["single"]["total"] == 2.0


def test_over_cap_only_complete_store_is_far(app_factory):
    """a2 (the Zagreb mirror): the only store carrying EVERY item is far.

    Stores 1..80 carry E000 only (cheap, near); store 81 (far) is the only
    complete store. Pre-fix (nearest-80): store 81 is dropped, no store can
    finish the basket → "single" is None and the note degrades. Post-fix:
    store 81 is selected and wins "single".
    """
    from service.routers.v2 import MAX_PLAN_STORES

    stores = _stores(81)
    prices: list[dict[str, Any]] = []
    # E000: carried by every store, cheap near stores.
    for sid in range(1, 82):
        prices.append(_price_row(10000, sid, f"{1 + sid // 100}.{sid % 100:02d}"))
    # E001: carried ONLY by the far store 81, at €2.00.
    prices.append(_price_row(10001, 81, "2.00"))
    pool = _pool(stores, prices)
    client = TestClient(app_factory(pool))
    r = client.post(PLAN_URL, json={"town": "zagreb", "items": _basket()})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["stores_considered"] == MAX_PLAN_STORES
    # Pre-fix this is None (no complete store survived the distance-only cap).
    assert body["single"] is not None, body["single_reason"]
    assert body["single"]["store_id"] == "81", body["single"]
    # E000 at store 81 costs 1.81, E001 costs 2.00 → 3.81.
    assert body["single"]["total"] == pytest.approx(3.81)


# ---------------------------------------------------------------------------
# Fallback contract: NO complete store → the old nearest-80 selection holds.
# ---------------------------------------------------------------------------


def test_over_cap_no_complete_store_falls_back_to_nearest(app_factory):
    """When no store can carry the whole basket there is nothing to rank by
    price, so the pre-#247 nearest-80 selection must be preserved exactly:
    the far store is dropped and pair options come from the nearest stores.
    Holds pre- AND post-fix (behaviour-preservation contract)."""
    from service.routers.v2 import MAX_PLAN_STORES

    stores = _stores(81)
    prices: list[dict[str, Any]] = []
    # E000 at stores 1..40 and 81; E001 at stores 41..80. No complete store.
    for sid in list(range(1, 41)) + [81]:
        prices.append(_price_row(10000, sid, "1.00"))
    for sid in range(41, 81):
        prices.append(_price_row(10001, sid, "1.00"))
    pool = _pool(stores, prices)
    client = TestClient(app_factory(pool))
    r = client.post(PLAN_URL, json={"town": "zagreb", "items": _basket()})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["stores_considered"] == MAX_PLAN_STORES
    assert body["single"] is None
    assert body["pair"] is not None
    split_ids = {line["store_id"] for line in body["pair"]["split"]}
    # The far store (81) is outside the nearest-80 subset: never referenced.
    assert "81" not in split_ids


# ---------------------------------------------------------------------------
# (b) Within-cap town: response byte-identical pre/post fix (golden compare).
# ---------------------------------------------------------------------------


def test_within_cap_response_matches_pre_fix_golden(app_factory):
    """A within-cap town must be answered exactly as before the fix. The
    golden was captured from the UNFIXED handler (evidence/plan-cap-247/);
    `as_of` is normalised to today so the test is date-stable."""
    assert GOLDEN_PATH.exists(), f"missing golden capture: {GOLDEN_PATH}"
    golden = json.loads(GOLDEN_PATH.read_text())
    stores = _stores(5)
    prices: list[dict[str, Any]] = []
    for cp in (10000, 10001):
        for sid in range(1, 6):
            prices.append(_price_row(cp, sid, f"{2 + sid}.{cp - 10000}"))
    pool = _pool(stores, prices)
    client = TestClient(app_factory(pool))
    r = client.post(PLAN_URL, json={"town": "zagreb", "items": _basket()})
    assert r.status_code == 200, r.text
    body = r.json()
    body["as_of"] = dt.date.today().isoformat()
    golden["as_of"] = dt.date.today().isoformat()
    # Issue cjena-hr#800 (additive): every plan store object now carries
    # `store_type` — the REAL public.stores.type via the stores join. These
    # fake rows predate the column and honestly yield null ("unknown type",
    # the #562 contract), so the golden's store refs gain `"store_type":
    # None`. The golden FILE is the pre-#800 capture and stays untouched as
    # historical evidence; the additive key is normalized here.
    for ref in (
        golden["single"],
        golden["pair"]["store_a"],
        golden["pair"]["store_b"],
        golden["three_store"]["store_a"],
        golden["three_store"]["store_b"],
        golden["three_store"]["store_c"],
    ):
        ref.setdefault("store_type", None)
    assert body == golden


# ---------------------------------------------------------------------------
# (c) Determinism: the same over-cap request 3× → byte-identical responses.
# ---------------------------------------------------------------------------


def test_over_cap_determinism(app_factory):
    stores = _stores(81)
    prices: list[dict[str, Any]] = []
    for cp in (10000, 10001):
        prices.append(_price_row(cp, 81, "1.00"))
        for sid in range(1, 81):
            prices.append(_price_row(cp, sid, f"{50 + sid // 100}.{sid % 100:02d}"))
    pool = _pool(stores, prices)
    client = TestClient(app_factory(pool))
    bodies = [
        client.post(PLAN_URL, json={"town": "zagreb", "items": _basket()}).content
        for _ in range(3)
    ]
    assert bodies[0] == bodies[1] == bodies[2]
