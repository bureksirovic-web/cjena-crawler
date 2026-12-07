"""DB-free tests for per-LINE basket quantity validation (issue #40, audit F09-S2).

Claim under test: "Basket quantities are summed BEFORE validation: raw
quantities are added together, only the merged value is checked, and no upper
bound is set — an invalid individual quantity disappears into a valid-looking
sum."

Falsification standard: the duplicate-garbage tests below FAIL against the
pre-#40 endpoint (0 + 5 = 5 merged to a valid qty → 200; True + 1 = 2 → 200;
10**6 merged unbounded → 200) and PASS with the fix, because every line's qty
is now validated BEFORE the duplicate-EAN summing. The valid-duplicate test
proves the summing itself still works and the response shape is unchanged.

The tests run against an in-memory FakePool standing in for the read-only v2
pool (same pattern as tests/test_api_basket_plan.py), so they run offline
without ``cjena_api_test``. The v2 router is imported lazily inside the
fixture: a collection-time import would freeze the default rate limiter.
"""

from __future__ import annotations

import datetime as dt
from decimal import Decimal
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

PLAN_URL = "/v2/basket/plan/"
QTY_CAP = 999  # service.routers.v2.MAX_BASKET_LINE_QTY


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
# Garbage individual qty must be rejected BEFORE summing (the #40 claim).
# Each of these returned 200 pre-fix because the merged value looked valid.
# ---------------------------------------------------------------------------


def test_zero_qty_line_rejected_even_when_duplicate_sums_valid(api):
    # Pre-fix: 0 + 5 = 5 merged → optimiser sees a valid qty → 200.
    r = _post(api, [{"ean": "X", "qty": 0}, {"ean": "X", "qty": 5}], **STOCK_POOL_KW)
    assert r.status_code == 400
    assert "quantity" in r.json()["detail"]
    assert ">= 1" in r.json()["detail"]


def test_negative_qty_line_rejected_even_when_duplicate_sums_valid(api):
    # Pre-fix: -3 + 10 = 7 merged → 200; the -3 garbage vanished.
    r = _post(api, [{"ean": "X", "qty": -3}, {"ean": "X", "qty": 10}], **STOCK_POOL_KW)
    assert r.status_code == 400
    assert ">= 1" in r.json()["detail"]


def test_bool_qty_line_rejected_even_when_sum_is_int(api):
    # Pre-fix: True + 1 = 2 (an int!) → 200. bool is not a quantity.
    r = _post(api, [{"ean": "X", "qty": True}, {"ean": "X", "qty": 1}], **STOCK_POOL_KW)
    assert r.status_code == 400
    assert "must be an int, got bool" in r.json()["detail"]


def test_string_qty_line_rejected(api):
    # Pre-fix: "2" + "3" = "23" (str concatenation) → optimiser 400, but the
    # garbage line was never checked on its own; now it is, with a clear msg.
    r = _post(api, [{"ean": "X", "qty": "2"}, {"ean": "X", "qty": 3}], **STOCK_POOL_KW)
    assert r.status_code == 400
    assert "must be an int, got str" in r.json()["detail"]


def test_float_qty_line_rejected(api):
    r = _post(api, [{"ean": "X", "qty": 2.0}, {"ean": "X", "qty": 1}], **STOCK_POOL_KW)
    assert r.status_code == 400
    assert "must be an int, got float" in r.json()["detail"]


def test_none_qty_line_rejected(api):
    r = _post(api, [{"ean": "X", "qty": None}], **STOCK_POOL_KW)
    assert r.status_code == 400
    assert "must be an int, got NoneType" in r.json()["detail"]


def test_garbage_line_poisons_the_whole_basket(api):
    # A valid line must not launder an invalid sibling line.
    r = _post(
        api,
        [{"ean": "X", "qty": 1}, {"ean": "X", "qty": 0}],
        **STOCK_POOL_KW,
    )
    assert r.status_code == 400


# ---------------------------------------------------------------------------
# Upper bound: pre-fix there was NONE — 10**6 sailed through unbounded.
# ---------------------------------------------------------------------------


def test_absurd_qty_rejected_with_cap_message(api):
    r = _post(api, [{"ean": "X", "qty": 10**6}], **STOCK_POOL_KW)
    assert r.status_code == 400
    detail = r.json()["detail"]
    assert f"<= {QTY_CAP}" in detail
    assert "1000000" in detail


def test_qty_at_cap_passes(api):
    # Boundary: exactly MAX_BASKET_LINE_QTY is a valid line.
    r = _post(api, [{"ean": "X", "qty": QTY_CAP}], **STOCK_POOL_KW)
    assert r.status_code == 200
    assert r.json()["single"]["total"] == float(QTY_CAP)


def test_qty_one_above_cap_rejected(api):
    r = _post(api, [{"ean": "X", "qty": QTY_CAP + 1}], **STOCK_POOL_KW)
    assert r.status_code == 400


# ---------------------------------------------------------------------------
# The fix must not break the documented behaviour: duplicates still sum and
# the response shape stays stable.
# ---------------------------------------------------------------------------


def test_valid_duplicates_still_sum_and_shape_is_stable(api):
    # 2 + 3 = 5 units of X at 1.00 → single-store total 5.00, "single".
    r = _post(
        api,
        [{"ean": "X", "qty": 2}, {"ean": "X", "qty": 3}],
        **STOCK_POOL_KW,
    )
    assert r.status_code == 200
    body = r.json()
    assert body["recommendation"] == "single"
    assert body["single"]["store_id"] == "1"
    assert body["single"]["total"] == 5.00
    # comparable_items counts items priced in >= 2 stores (optimizer
    # semantics); a single-store pool therefore reports 0 — the coverage key
    # itself is present, which is what "shape stable" means here.
    assert body["coverage"]["comparable_items"] == 0
    assert body["unknown_eans"] == []
