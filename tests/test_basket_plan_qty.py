"""DB-free tests for cjena-hr#842: POST /v2/basket/plan/ qty contract.

Issue: the request schema declares ``qty`` optional (``Any = None``) but the
endpoint 400'd on an OMITTED qty with an error leaking the Python type name
("quantity for ean '...' must be an int, got NoneType"). The web frontend
always sends qty (web/lib/api.ts getTwoStorePlan), so this was contract
drift, not a live user break.

Fix under test (option a — make the contract honest): an OMITTED qty now
defaults to 1, the same contract GET /v2/basket/ documents for its lines
(service/basket_lines.py: "qty must be an integer (optional, default 1)").
An explicitly-sent ``"qty": null`` is NOT an omission and stays a 400 with
the #40 audit wording (locked by tests/test_basket_qty_40.py, owned by the
qty-validate-40 lane) — the distinction is made via ``model_fields_set``.

Falsification standard: test_omitted_qty_defaults_to_one FAILS against the
pre-fix endpoint (400 "got NoneType") and PASSES with the fix; the explicit-
null test proves omission and null stay separable. The 0/negative/string
tests prove the #40 bounds still fire on the lines that carry a qty.

Same in-memory FakePool pattern as tests/test_basket_qty_40.py, so these
tests run offline without ``cjena_api_test``. The v2 router is imported
lazily inside the fixture: a collection-time import would freeze the default
rate limiter.
"""

from __future__ import annotations

import datetime as dt
from decimal import Decimal
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

PLAN_URL = "/v2/basket/plan/"


class FakePool:
    """In-memory stand-in for the read-only v2 pool (dispatch on SQL text)."""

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
        if "FROM public.stores" in sql:
            return []  # radius fallback not needed: store list is non-empty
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


TOWN = {"id": 1, "slug": "zagreb", "name": "Zagreb"}

# One store carrying X at 1.00 — enough for a valid-basket 200 plan.
STOCK_POOL_KW = dict(
    town=TOWN,
    stores=[
        {
            "store_id": 1,
            "chain_code": "spar",
            "store_code": "S1",
            "address": "Ilica 1",
        }
    ],
    products={"X": 101},
    chain_products=[{"id": 1001, "chain_id": 1, "product_id": 101}],
    prices=[
        {
            "chain_product_id": 1001,
            "store_id": 1,
            "price_date": dt.date(2026, 12, 5),
            "eff_price": Decimal("1.00"),
            "regular_price": Decimal("1.00"),
            "special_price": None,
            "unit_price": Decimal("1.00"),
        }
    ],
)


@pytest.fixture
def api(monkeypatch):
    """Return a callable building a TestClient backed by a FakePool."""
    import service.routers.v2 as v2mod
    from service.config import settings
    from service.ratelimit import SlidingWindowRateLimiter

    # The router-level limiter is built at import time; give tests headroom.
    monkeypatch.setattr(v2mod, "_limiter", SlidingWindowRateLimiter(1_000_000))

    def _client(**pool_kw: Any) -> TestClient:
        pool = FakePool(**pool_kw)
        # _v2db() resolves settings.get_v2_db() per request — patch the getter.
        monkeypatch.setattr(settings, "get_v2_db", lambda: pool)
        app = FastAPI()
        # Mount exactly as service/main.py does (prefix="/v2").
        app.include_router(v2mod.router, prefix="/v2")
        return TestClient(app)

    return _client


def _post(api, items, **pool_kw):
    return api(**pool_kw).post(PLAN_URL, json={"town": "zagreb", "items": items})


# ---------------------------------------------------------------------------
# The #842 fix itself: an OMITTED qty is optional and defaults to 1.
# ---------------------------------------------------------------------------


def test_omitted_qty_defaults_to_one(api):
    # Pre-fix: 400 "quantity for ean 'X' must be an int, got NoneType".
    # With the fix: treated as qty=1 → single-store total 1.00, "single".
    r = _post(api, [{"ean": "X"}], **STOCK_POOL_KW)
    assert r.status_code == 200
    body = r.json()
    assert body["recommendation"] == "single"
    assert body["single"]["total"] == 1.00  # the default, not 0
    assert body["unknown_eans"] == []


def test_omitted_qty_sums_with_explicit_duplicates(api):
    # Omission must not launder into a different sum: 1 (default) + 2 = 3.
    r = _post(
        api,
        [{"ean": "X"}, {"ean": "X", "qty": 2}],
        **STOCK_POOL_KW,
    )
    assert r.status_code == 200
    assert r.json()["single"]["total"] == 3.00


def test_explicit_null_qty_still_400(api):
    # "qty": null is an explicit value, NOT an omission (#842 keeps the #40
    # audit wording; locked by tests/test_basket_qty_40.py).
    r = _post(api, [{"ean": "X", "qty": None}], **STOCK_POOL_KW)
    assert r.status_code == 400
    assert "must be an int" in r.json()["detail"]


# ---------------------------------------------------------------------------
# The #40 bounds must still fire on lines that DO carry a qty.
# ---------------------------------------------------------------------------


def test_zero_qty_rejected(api):
    r = _post(api, [{"ean": "X", "qty": 0}], **STOCK_POOL_KW)
    assert r.status_code == 400
    assert ">= 1" in r.json()["detail"]


def test_negative_qty_rejected(api):
    r = _post(api, [{"ean": "X", "qty": -3}], **STOCK_POOL_KW)
    assert r.status_code == 400
    assert ">= 1" in r.json()["detail"]


def test_string_qty_rejected_with_readable_message(api):
    # The 400 wording must not leak beyond the type name the client can see
    # in its own JSON ("str"); no "NoneType"-style leak on THIS path.
    r = _post(api, [{"ean": "X", "qty": "2"}], **STOCK_POOL_KW)
    assert r.status_code == 400
    detail = r.json()["detail"]
    assert "must be an int, got str" in detail
    assert "NoneType" not in detail


def test_valid_qty_passes(api):
    r = _post(api, [{"ean": "X", "qty": 3}], **STOCK_POOL_KW)
    assert r.status_code == 200
    assert r.json()["single"]["total"] == 3.00
