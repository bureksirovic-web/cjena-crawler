"""tests/test_basket_opt_multi.py — issue #9 part 1 (GOAL F8): multi-store
(≤3) combination, proven at BOTH layers.

Owned glob for lane combo-optimizer-9 is ``tests/test_basket_opt*.py``; this
file matches it. It lives here (not in ``test_api_basket_plan.py``) because
that file is not in this lane's owned globs.

What already existed at base 521b32e (f8-threshold lane, merged 2026-12-07,
commit 2654f4f) and is NOT re-proven here:

- the three-store evaluation itself (``tests/test_basket_threshold.py``:
  a triple recommended only when it beats the best pair by the same
  threshold; below-margin triples keep "pair"; completion territory;
  scan cap; degenerate cases) and
- the API response's additive ``three_store`` / ``three_store_reason`` /
  ``min_saving_required_eur`` fields for non-triple outcomes.

What THIS file adds (falsifiable):

1. API level: a basket where a triple beats the best pair by the threshold
   comes back with ``recommendation == "multi"`` (the issue #9 / GOAL F8
   name) and the additive ``three_store`` object — the mapping itself is
   falsifiable: without it the body says "three_store" (the optimiser's
   internal name).
2. API level: a triple that does NOT beat the pair margin stays
   ``recommendation == "pair"`` with ``three_store`` still reported.
3. Optimiser level: the issue #9 draft fixture
   (jobs/2026-12-06-cjena-hr/drafts/test_basket_opt_extension.py, S1..S5)
   under the MERGED threshold rule — the draft predated the familiarity
   threshold and expected "multi" for a €1.00 triple improvement; with the
   threshold the triple is reported (total 4.00, improvement 0.00) but the
   recommendation stays "single". Falsifiable: fails (three_store is None)
   against the pre-#147 module (base 4b11f7d), quoted in the report.

Naming seam (documented in the report): the optimiser's canonical value is
``"three_store"`` (vendored contract, locked by existing tests); the API
response emits the issue #9 name ``"multi"`` for that case. No frontend or
test consumer of either value existed at merge time.
"""

from __future__ import annotations

import datetime as dt
from decimal import Decimal
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from service.basket_opt import StorePrices, optimize_basket

PLAN_URL = "/v2/basket/plan/"

# ---------------------------------------------------------------------------
# Optimiser level: the issue #9 draft fixture under the merged threshold
# ---------------------------------------------------------------------------


def test_issue9_draft_fixture_triple_reported_but_below_threshold():
    """The draft fixture from issue #9 (S1..S5), re-judged under #147.

    Layout (basket x,y,z,w qty 1 each):
      S1 {x:1, y:1}            S2 {z:5, w:5}
      S3 {z:1}                 S4 {w:1}
      S5 {x:1, y:1, z:1, w:2}  (the only complete store)

    Best single: S5 = 5.00. Best pair: (S4,S5) = x,y,z@S5 (1+1+1) + w@S4
    = 4.00 → saves 1.00 < the €2.00 floor → pair NOT recommended. Best
    triple: (S1,S3,S4) = 1+1+1+1 = 4.00 → improvement 0.00 < threshold →
    triple NOT recommended. The draft expected "multi" here; it predated
    the familiarity threshold. The triple is still COMPUTED and REPORTED.
    """
    stores = [
        StorePrices("S1", "One", "c1", {"x": 1.00, "y": 1.00}),
        StorePrices("S2", "Two", "c2", {"z": 5.00, "w": 5.00}),
        StorePrices("S3", "Three", "c3", {"z": 1.00}),
        StorePrices("S4", "Four", "c4", {"w": 1.00}),
        StorePrices("S5", "Five", "c5", {"x": 1.00, "y": 1.00, "z": 1.00, "w": 2.00}),
    ]
    res = optimize_basket(stores, {"x": 1, "y": 1, "z": 1, "w": 1})
    # The triple evaluation exists and finds the 4.00 plan ...
    assert res.three_store is not None
    assert res.three_store.total == Decimal("4.00")
    assert res.three_store.improvement_vs_pair == Decimal("0.00")
    # ... but neither the pair (saving 1.00 < 2.00) nor the triple
    # (improvement 0.00 < 2.00) clears the threshold: the answer is "single".
    assert res.pair is not None
    assert res.pair.saving_vs_single == Decimal("1.00")
    assert res.recommendation == "single"
    assert res.min_saving_required_eur == Decimal("2.00")


# ---------------------------------------------------------------------------
# API level: the response shape gains the "multi" recommendation value
# ---------------------------------------------------------------------------


class FakePool:
    """In-memory stand-in for the read-only v2 pool (same dispatch pattern
    as tests/test_api_basket_plan.py's FakePool, duplicated here because
    that file is not in this lane's owned globs)."""

    def __init__(
        self,
        *,
        town: dict[str, Any] | None = None,
        stores: list[dict[str, Any]] | None = None,
        products: dict[str, int] | None = None,
        chain_products: list[dict[str, Any]] | None = None,
        prices: list[dict[str, Any]] | None = None,
    ) -> None:
        self.town = town
        self.stores = stores or []
        self.products = products or {}
        self.chain_products = chain_products or []
        self.prices = prices or []

    async def fetchrow(self, sql: str, *args: Any):
        if "FROM cjena.towns" in sql:
            return dict(self.town) if self.town else None
        return None

    async def fetch(self, sql: str, *args: Any):
        if "FROM cjena.store_town" in sql:
            return [dict(r) for r in self.stores]
        if "FROM public.products" in sql:
            eans = args[0]
            return [
                {"id": pid, "ean": ean}
                for ean in eans
                if (pid := self.products.get(ean)) is not None
            ]
        if "FROM public.chain_products" in sql:
            pids = set(args[0])
            return [dict(r) for r in self.chain_products if r["product_id"] in pids]
        if "FROM public.prices" in sql:
            cps = set(args[0])
            return [dict(r) for r in self.prices if r["chain_product_id"] in cps]
        return []


TOWN = {"id": 1, "slug": "zagreb", "name": "Zagreb"}


def _store(sid: int, chain: str, code: str, addr: str) -> dict[str, Any]:
    return {"store_id": sid, "chain_code": chain, "store_code": code, "address": addr}


def _price(cp: int, sid: int, eff: float) -> dict[str, Any]:
    return {
        "chain_product_id": cp,
        "store_id": sid,
        "price_date": dt.date(2026, 12, 7),
        "eff_price": Decimal(str(eff)),
        "regular_price": Decimal(str(eff)),
        "special_price": None,
        "unit_price": Decimal(str(eff)),
    }


@pytest.fixture
def api(monkeypatch):
    """TestClient backed by a FakePool (same wiring as test_api_basket_plan)."""
    import service.routers.v2 as v2mod
    from service.config import settings
    from service.ratelimit import SlidingWindowRateLimiter

    monkeypatch.setattr(v2mod, "_limiter", SlidingWindowRateLimiter(1_000_000))

    def _client(pool: FakePool) -> TestClient:
        monkeypatch.setattr(settings, "get_v2_db", lambda: pool)
        app = FastAPI()
        app.include_router(v2mod.router, prefix="/v2")
        return TestClient(app)

    return _client


def _multi_pool(d_price_z: float) -> FakePool:
    """Four stores A,B,C,D; items X,Y,Z.

    A: 10/10/10, B: 5/10/10, C: 10/5/10, D: 10/10/<d_price_z>.
    d=1.00: best single D=21.00; best pair (B,D)/(C,D)=16.00 (saves 5.00,
      recommended); best triple (B,C,D)=11.00 (improves the pair by 5.00 →
      recommended, "multi").
    d=9.00: best single B/C=25.00 (tie → B by scan order); best pair
      (B,C)=20.00 (saves 5.00, recommended); triple (B,C,D)=19.00 improves
      the pair by only 1.00 (< €2.00) → stays "pair".
    """
    return FakePool(
        town=TOWN,
        stores=[
            _store(1, "alpha", "A1", "Ilica 1"),
            _store(2, "beta", "B2", "Trg 2"),
            _store(3, "gamma", "C3", "Ulica 3"),
            _store(4, "delta", "D4", "Put 4"),
        ],
        products={"X": 101, "Y": 102, "Z": 103},
        chain_products=[
            {"id": 1001, "chain_id": 1, "product_id": 101},
            {"id": 1002, "chain_id": 1, "product_id": 102},
            {"id": 1003, "chain_id": 1, "product_id": 103},
        ],
        prices=[
            _price(1001, 1, 10.00),
            _price(1001, 2, 5.00),
            _price(1001, 3, 10.00),
            _price(1001, 4, 10.00),
            _price(1002, 1, 10.00),
            _price(1002, 2, 10.00),
            _price(1002, 3, 5.00),
            _price(1002, 4, 10.00),
            _price(1003, 1, 10.00),
            _price(1003, 2, 10.00),
            _price(1003, 3, 10.00),
            _price(1003, 4, d_price_z),
        ],
    )


def test_api_triple_beating_pair_margin_recommends_multi(api):
    """Criterion 1 at the response level: a triple cheaper than every pair
    (by the threshold) is recommended — value "multi", additive object."""
    r = api(_multi_pool(1.00)).post(
        PLAN_URL,
        json={
            "town": "zagreb",
            "items": [
                {"ean": "X", "qty": 1},
                {"ean": "Y", "qty": 1},
                {"ean": "Z", "qty": 1},
            ],
        },
    )
    assert r.status_code == 200, r.text
    body = r.json()
    # The recommendation value is the issue #9 name ...
    assert body["recommendation"] == "multi"
    # ... carried by the additive three_store object (merged contract).
    ts = body["three_store"]
    assert ts is not None
    assert ts["total"] == 11.00
    assert ts["improvement_vs_pair"] == 5.00
    assert ts["saving_vs_single"] == 10.00
    assert ts["trustworthy"] is True
    assert {
        ts["store_a"]["store_id"],
        ts["store_b"]["store_id"],
        ts["store_c"]["store_id"],
    } == {
        "2",
        "3",
        "4",
    }
    split = {line["ean"]: line["store_id"] for line in ts["split"]}
    assert split == {"X": "2", "Y": "3", "Z": "4"}
    # The pair and single remain reported (additive contract unchanged).
    assert body["pair"]["total"] == 16.00
    assert body["pair"]["saving_vs_single"] == 5.00
    assert body["single"]["store_id"] == "4"
    assert body["single"]["total"] == 21.00
    assert body["min_saving_required_eur"] == 2.0
    assert body["degraded"] is False
    assert body["three_store_reason"] is None


def test_api_triple_below_pair_margin_stays_pair(api):
    """Criterion 2 at the response level: a triple that does NOT beat the
    best pair by the threshold leaves the recommendation at "pair" — the
    triple is still computed and reported."""
    r = api(_multi_pool(9.00)).post(
        PLAN_URL,
        json={
            "town": "zagreb",
            "items": [
                {"ean": "X", "qty": 1},
                {"ean": "Y", "qty": 1},
                {"ean": "Z", "qty": 1},
            ],
        },
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["recommendation"] == "pair"
    # pair: (B,C) = 5 + 5 + 10 = 20.00, saves 5.00 vs the best single
    # (B or C at 25.00; tie breaks to B by scan order).
    assert body["pair"]["total"] == 20.00
    assert body["pair"]["saving_vs_single"] == 5.00
    assert body["single"]["store_id"] == "2"
    assert body["single"]["total"] == 25.00
    # the triple (B,C,D) = 19.00 improves the pair by only 1.00 < 2.00.
    ts = body["three_store"]
    assert ts is not None
    assert ts["total"] == 19.00
    assert ts["improvement_vs_pair"] == 1.00
    assert body["degraded"] is False
