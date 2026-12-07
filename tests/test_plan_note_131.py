"""Falsifiable tests for issue bureksirovic-web/cjena-hr#131 (part 1).

Symptom (live, town=pitomaca, 1 item): POST /v2/basket/plan/ returned
``degraded: true`` and the note "A two-store visit could not be assessed:
coverage too thin to trust a two-store saving: only 1 of 1 basket items
(100%) are carried by 2+ stores" — self-contradictory (100 % coverage, yet
"too thin") and wrong in kind: a 1-item cart needs no split, so coverage
cannot be "thin for a saving"; there IS no saving claim to make.

Fix under test (service/routers/v2.py, basket_plan note/degraded region):
- basket_size == 1 with a real single-store offer (recommendation "single")
  → note is the plain Croatian sentence "Jedan artikl — nema što dijeliti."
  and ``degraded`` is False. Honest semantics: a 1-item cart is not
  "degraded coverage", it is "no split possible" — degraded=true would tell
  the UI to warn about partial data that is not partial.
- A 1-item cart that NO store carries still degrades honestly: the
  recommendation is "none" (a genuine gap), so degraded stays True.
- Multi-item carts on thin coverage keep the thin-coverage degraded note
  verbatim (no regression): comparable_items < 2 → pair untrustworthy →
  degraded True, note carries "coverage too thin".

Falsification standard: test (a) FAILS without the fix (pre-fix the
endpoint returns degraded=True and the English thin-coverage note — quoted
in evidence/plan-note-131/prefix-run.log) and PASSES with it. Test (b)
passes both before and after (regression guard). Tests run against an
in-memory FakePool (same wiring as tests/test_api_basket_plan.py); no live
DB needed.
"""

from __future__ import annotations

import datetime as dt
from decimal import Decimal
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

PLAN_URL = "/v2/basket/plan/"

PLAIN_ONE_ITEM_NOTE = "Jedan artikl — nema što dijeliti."


class FakePool:
    """In-memory stand-in for the read-only v2 pool.

    Dispatches on SQL text and filters rows by query arguments (copied
    pattern from tests/test_api_basket_plan.py — duplicated here so this
    file is self-contained and owns its own evidence).
    """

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
            return []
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
        "price_date": dt.date(2026, 12, 5),
        "eff_price": Decimal(str(eff)),
        "regular_price": Decimal(str(eff)),
        "special_price": None,
        "unit_price": Decimal(str(eff)),
    }


@pytest.fixture
def api(monkeypatch):
    """Return a callable building a TestClient backed by a FakePool."""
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
# (a) 1-item cart → plain note, NOT degraded (FAILS pre-fix)
# ---------------------------------------------------------------------------


def test_one_item_cart_gets_plain_note_not_thin_coverage(api):
    """The #131 repro: 1 item carried by 2+ stores. Pre-fix the endpoint
    answered degraded=True with 'coverage too thin ... only 1 of 1 basket
    items (100%)'. Post-fix: plain Croatian note, degraded=False."""
    pool = FakePool(
        town=TOWN,
        stores=[
            _store(1, "plodine", "P1", "Ilica 1"),
            _store(2, "konzum", "K2", "Trg 2"),
        ],
        products={"X": 101},
        chain_products=[{"id": 1001, "chain_id": 1, "product_id": 101}],
        prices=[_price(1001, 1, 1.00), _price(1001, 2, 2.00)],
    )
    r = api(pool).post(
        PLAN_URL, json={"town": "zagreb", "items": [{"ean": "X", "qty": 1}]}
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["basket_size"] == 1
    assert body["recommendation"] == "single"
    assert body["degraded"] is False  # no split possible != degraded coverage
    assert body["note"] == PLAIN_ONE_ITEM_NOTE
    assert "coverage too thin" not in body["note"]
    assert "100%" not in body["note"]


def test_one_item_cart_duplicate_ean_is_still_one_item(api):
    """Two raw entries with the same EAN sum to basket_size 1 server-side;
    the plain note must apply too (the split is still impossible)."""
    pool = FakePool(
        town=TOWN,
        stores=[_store(1, "plodine", "P1", "Ilica 1")],
        products={"X": 101},
        chain_products=[{"id": 1001, "chain_id": 1, "product_id": 101}],
        prices=[_price(1001, 1, 1.00)],
    )
    r = api(pool).post(
        PLAN_URL,
        json={
            "town": "zagreb",
            "items": [{"ean": "X", "qty": 1}, {"ean": "X", "qty": 2}],
        },
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["basket_size"] == 1
    assert body["degraded"] is False
    assert body["note"] == PLAIN_ONE_ITEM_NOTE


def test_one_item_cart_no_store_carries_it_still_degrades(api):
    """Honest degraded semantics: a 1-item cart NO store carries is a real
    gap (recommendation 'none') — the plain 'no split possible' note would
    hide it, so degraded stays True and the note explains the gap."""
    pool = FakePool(
        town=TOWN,
        stores=[_store(1, "plodine", "P1", "Ilica 1")],
        products={"X": 101},
        chain_products=[{"id": 1001, "chain_id": 1, "product_id": 101}],
        prices=[],  # in catalogue, no price rows → carried nowhere
    )
    r = api(pool).post(
        PLAN_URL, json={"town": "zagreb", "items": [{"ean": "X", "qty": 1}]}
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["basket_size"] == 1
    assert body["recommendation"] == "none"
    assert body["degraded"] is True
    assert body["note"] != PLAIN_ONE_ITEM_NOTE


# ---------------------------------------------------------------------------
# (b) multi-item thin cart keeps the thin-coverage note (regression guard;
#     passes pre-fix AND post-fix)
# ---------------------------------------------------------------------------


def test_multi_item_thin_cart_keeps_thin_coverage_note(api):
    """3-item cart; only Y is carried by 2+ stores (1 of 3 comparable →
    thin). The saving claim is untrustworthy → degraded=True and the note
    must still carry the thin-coverage caveat. This lane must not change it."""
    pool = FakePool(
        town=TOWN,
        stores=[
            _store(1, "plodine", "P1", "Ilica 1"),  # X, Y, Z complete
            _store(2, "konzum", "K2", "Trg 2"),  # Y only
        ],
        products={"X": 101, "Y": 102, "Z": 103},
        chain_products=[
            {"id": 1001, "chain_id": 1, "product_id": 101},
            {"id": 1002, "chain_id": 1, "product_id": 102},
            {"id": 1003, "chain_id": 1, "product_id": 103},
            {"id": 1002, "chain_id": 2, "product_id": 102},
        ],
        prices=[
            _price(1001, 1, 1.00),
            _price(1002, 1, 2.00),
            _price(1003, 1, 3.00),
            _price(1002, 2, 1.50),
        ],
    )
    r = api(pool).post(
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
    assert body["basket_size"] == 3
    assert body["degraded"] is True
    assert "coverage too thin" in body["note"]
    assert "1 of 3" in body["note"]
    assert body["note"] != PLAIN_ONE_ITEM_NOTE


def test_two_item_thin_cart_not_plain_note(api):
    """A 2-item cart where only 1 item is comparable is thin (fraction 0.5
    is NOT < 0.5, but comparable_items 1 < 2 → thin): keeps the caveat.
    Guards against over-broad application of the 1-item rule."""
    pool = FakePool(
        town=TOWN,
        stores=[
            _store(1, "plodine", "P1", "Ilica 1"),  # X, Y
            _store(2, "konzum", "K2", "Trg 2"),  # X only
        ],
        products={"X": 101, "Y": 102},
        chain_products=[
            {"id": 1001, "chain_id": 1, "product_id": 101},
            {"id": 1002, "chain_id": 1, "product_id": 102},
        ],
        prices=[_price(1001, 1, 1.00), _price(1002, 1, 2.00), _price(1001, 2, 0.90)],
    )
    r = api(pool).post(
        PLAN_URL,
        json={
            "town": "zagreb",
            "items": [{"ean": "X", "qty": 1}, {"ean": "Y", "qty": 1}],
        },
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["basket_size"] == 2
    assert body["note"] != PLAIN_ONE_ITEM_NOTE
