"""Falsifiable tests for cjena-hr#609 — two v2 API crashes on NULL data.

Defect 1 (GET /v2/basket/ → HTTP 500): ``_cheapest_price_rows`` keeps rows
whose ``eff_price`` is NULL (ranked last on purpose, cjena-crawler#36), and
the basket total loop did ``total += eff`` — ``TypeError`` on None. The fix
treats a NULL effective price as "not carried", the rule the plan endpoint
already applies (missing key or NULL = not carried, cjena-hr#247): the item
stays visible with ``price: null``, the EAN is listed in ``missing_eans``,
``complete`` is False and the store's total is None, so a silently
under-summed basket can never win the ranking.

Defect 2 (POST /v2/basket/plan/ → pseudo-EANs corrupted to None): the
duplicate-summing key was ``normalize_barcode(ean) if isinstance(ean, str)
and ean else ean`` — missing the ``or ean`` fallback every other call site
uses (``_parse_eans``, the product/history lookups). A pseudo-EAN the
normaliser rejects collapsed to key ``None``, and the optimiser answered
400 "basket ean must be a non-empty string, got None". The fix applies the
same ``(normalize_barcode(ean) or ean)`` fallback.

Both tests run against an in-memory ``FakePool`` (the pattern of
tests/test_api_basket_plan.py): deterministic, no live DB, no network.
Falsification standard: the defect-1 test 500s without the fix (TypeError
in the total loop); the mechanism test for defect 2 answers 400 without
the fix (key None) and 200 with it.
"""

from __future__ import annotations

import datetime as dt
from decimal import Decimal
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

BASKET_URL = "/v2/basket/"
PLAN_URL = "/v2/basket/plan/"

TOWN = {"id": 1, "slug": "zagreb", "name": "Zagreb"}


class FakePool:
    """In-memory stand-in for the read-only v2 pool (same pattern as
    tests/test_api_basket_plan.py): dispatches on SQL text and filters by
    query arguments. ``eff_price`` is computed from ``regular_price`` /
    ``special_price`` with the SAME COALESCE/LEAST rule as ``_EFF``, so a
    row with both prices NULL yields ``eff_price is None`` exactly like the
    real SQL does."""

    def __init__(
        self,
        *,
        stores: list[dict[str, Any]] | None = None,
        products: dict[str, int] | None = None,
        chain_products: list[dict[str, Any]] | None = None,
        prices: list[dict[str, Any]] | None = None,
    ) -> None:
        self.stores = stores or []
        self.products = products or {}
        self.chain_products = chain_products or []
        self.prices = prices or []

    @staticmethod
    def _eff(reg: Any, spec: Any) -> Any:
        a = reg if reg is not None else spec
        b = spec if spec is not None else reg
        if a is None or b is None:
            return None
        return min(a, b)

    async def fetchrow(self, sql: str, *args: Any):
        if "FROM cjena.towns" in sql:
            return dict(TOWN)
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
            rows = []
            for r in self.prices:
                if r["chain_product_id"] not in cps:
                    continue
                row = dict(r)
                row["eff_price"] = self._eff(
                    row.get("regular_price"), row.get("special_price")
                )
                rows.append(row)
            return rows
        return []


def _store(sid: int, chain: str, code: str, addr: str) -> dict[str, Any]:
    return {"store_id": sid, "chain_code": chain, "store_code": code, "address": addr}


def _price(cp: int, sid: int, *, reg: Any, spec: Any = None) -> dict[str, Any]:
    """One price row; ``reg=None, spec=None`` is the NULL-effective-price
    row defect 1 crashes on (LEAST(COALESCE(...)) is NULL when both are)."""
    return {
        "chain_product_id": cp,
        "store_id": sid,
        "price_date": dt.date(2026, 12, 5),
        "available": True,
        "regular_price": Decimal(str(reg)) if reg is not None else None,
        "special_price": Decimal(str(spec)) if spec is not None else None,
        "unit_price": Decimal(str(reg)) if reg is not None else None,
    }


@pytest.fixture
def api(monkeypatch):
    """Callable building a TestClient backed by a FakePool (same fixture
    pattern as tests/test_api_basket_plan.py)."""
    import service.routers.v2 as v2mod
    from service.config import settings
    from service.ratelimit import SlidingWindowRateLimiter

    # The router-level limiter is built at import time; give tests headroom.
    monkeypatch.setattr(v2mod, "_limiter", SlidingWindowRateLimiter(1_000_000))

    def _client(pool: FakePool) -> TestClient:
        # _v2db() resolves settings.get_v2_db() per request — patch the getter.
        monkeypatch.setattr(settings, "get_v2_db", lambda: pool)
        app = FastAPI()
        # Mount exactly as service/main.py does (prefix="/v2").
        app.include_router(v2mod.router, prefix="/v2")
        return TestClient(app)

    return _client


# ---------------------------------------------------------------------------
# Defect 1: a NULL eff_price row must never 500 GET /v2/basket/
# ---------------------------------------------------------------------------


def test_null_eff_price_basket_row_does_not_500(api):
    # Store 1 carries EAN "A1" with BOTH prices NULL (eff_price NULL — the
    # exact row _cheapest_price_rows used to index and the total loop used
    # to add: TypeError → 500). Store 2 carries "A1" priced 3.50.
    pool = FakePool(
        stores=[
            _store(1, "konzum", "K1", "Trg 1"),
            _store(2, "spar", "S2", "Ulica 2"),
        ],
        products={"A1": 101},
        chain_products=[{"id": 1001, "chain_id": 1, "product_id": 101}],
        prices=[
            _price(1001, 1, reg=None, spec=None),  # NULL effective price
            _price(1001, 2, reg=3.50),
        ],
    )
    r = api(pool).get(BASKET_URL, params={"town": "zagreb", "eans": "A1"})
    # Without the fix: 500 (TypeError: unsupported operand type(s) for +=
    # : 'Decimal' and 'NoneType').
    assert r.status_code == 200, r.text
    body = r.json()
    stores = {s["store_code"]: s for s in body["stores"]}
    # The NULL-priced store is incomplete: the item stays visible with a
    # null price, the EAN is reported missing, total None — it can never
    # win the ranking with a silently under-summed total.
    k1 = stores["K1"]
    assert k1["complete"] is False
    assert k1["missing_eans"] == ["A1"]
    assert k1["total"] is None
    assert k1["items"] == [{"ean": "A1", "price": None}]
    # The priced store is complete and ranked.
    s2 = stores["S2"]
    assert s2["complete"] is True
    assert s2["total"] == 3.50
    assert body["ranking"] == [
        {
            "chain": "spar",
            "chain_name": s2["chain_name"],
            "store_code": "S2",
            # Issue cjena-hr#800 (additive): ranking rows carry store_type.
            # The fake store rows predate the column and honestly yield null
            # ("unknown type", the #562 contract).
            "store_type": None,
            "total": 3.50,
            "offer_scope": "town",
            "distance_km": None,
            "town_name": None,
        }
    ]
    assert body["cheapest"]["store_code"] == "S2"


def test_null_eff_price_loses_to_priced_row_same_key(api):
    # cjena-crawler#36 semantics preserved: when a store has BOTH a NULL
    # row and a priced row for the same (store, ean), the cheapest-row
    # ranking still picks the priced row — the basket is complete.
    pool = FakePool(
        stores=[_store(1, "konzum", "K1", "Trg 1")],
        products={"A1": 101},
        chain_products=[{"id": 1001, "chain_id": 1, "product_id": 101}],
        prices=[
            _price(1001, 1, reg=None, spec=None),
            _price(1001, 1, reg=2.00),
        ],
    )
    r = api(pool).get(BASKET_URL, params={"town": "zagreb", "eans": "A1"})
    assert r.status_code == 200, r.text
    body = r.json()
    s = body["stores"][0]
    assert s["complete"] is True
    assert s["total"] == 2.00
    assert s["items"][0]["price"] == 2.00


# ---------------------------------------------------------------------------
# Defect 2: pseudo-EANs survive plan normalization (the `or ean` fallback)
# ---------------------------------------------------------------------------


def test_pseudo_ean_survives_plan_normalization(api):
    # Contract: a synthetic "chain:code" pseudo-EAN plans like any other
    # EAN — the key must never collapse to None.
    pool = FakePool(
        stores=[_store(1, "konzum", "K1", "Trg 1")],
        products={"konzum:12345": 101},
        chain_products=[{"id": 1001, "chain_id": 1, "product_id": 101}],
        prices=[_price(1001, 1, reg=1.99)],
    )
    r = api(pool).post(
        PLAN_URL, json={"town": "zagreb", "items": [{"ean": "konzum:12345", "qty": 1}]}
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["unknown_eans"] == []
    assert body["recommendation"] == "single"
    assert body["single"]["total"] == 1.99


def test_plan_key_keeps_ean_when_normalizer_returns_none(api, monkeypatch):
    # Mechanism (falsifies the defect): simulate a normaliser that rejects
    # a pseudo-EAN by returning None for it. WITHOUT the `or ean` fallback
    # the basket key becomes None and the optimiser answers 400 "basket
    # ean must be a non-empty string, got None"; WITH it, the raw EAN is
    # kept and the request completes (the unknown EAN is reported, not
    # fatal).
    import service.routers.v2 as v2mod

    real = v2mod.normalize_barcode

    def _rejecting(barcode):
        if barcode == "pseudo:1":
            return None
        return real(barcode)

    monkeypatch.setattr(v2mod, "normalize_barcode", _rejecting)
    pool = FakePool(
        stores=[_store(1, "konzum", "K1", "Trg 1")],
        products={},  # "pseudo:1" resolves to nothing → unknown, not fatal
        chain_products=[],
        prices=[],
    )
    r = api(pool).post(
        PLAN_URL, json={"town": "zagreb", "items": [{"ean": "pseudo:1", "qty": 1}]}
    )
    assert r.status_code == 200, r.text
    assert r.json()["unknown_eans"] == ["pseudo:1"]
    assert r.json()["recommendation"] == "none"


def test_plan_null_eff_price_store_not_crash(api):
    # Defect-1 adjacency on the plan path: a NULL-price store must not 500;
    # its NULL price reads as "not carried" (cjena-hr#247 rule), so the
    # priced store wins.
    pool = FakePool(
        stores=[
            _store(1, "konzum", "K1", "Trg 1"),
            _store(2, "spar", "S2", "Ulica 2"),
        ],
        products={"A1": 101},
        chain_products=[{"id": 1001, "chain_id": 1, "product_id": 101}],
        prices=[
            _price(1001, 1, reg=None, spec=None),
            _price(1001, 2, reg=4.00),
        ],
    )
    r = api(pool).post(
        PLAN_URL, json={"town": "zagreb", "items": [{"ean": "A1", "qty": 1}]}
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["recommendation"] == "single"
    assert body["single"]["store_id"] == "2"
    assert body["single"]["total"] == 4.00
