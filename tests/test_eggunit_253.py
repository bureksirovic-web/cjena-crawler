"""tests/test_eggunit_253.py — cjena-crawler #253 (S2), measured lane fix-1254-eggunit.

Bug: the #482 name-first canonicalisation published
``unit_price_min = min_price / base_quantity`` where base_quantity came from
the product NAME's pack token ("JAJA K PLUS M 10/1 GASTRO" -> 10), even when
the row's own arithmetic proved per-piece pricing. Measured 2026-12-10
(read-only, staging cjena; evidence in cjena-hr branch fix-1254-eggunit
commit d100ce84, evidence/fix-1254-eggunit/*.json):

  EAN konzum:02000043 "JAJA K PLUS M 10/1 GASTRO" — crawler quantity
  "1.00 ko" (1 piece), unit_price == regular_price = 0.14 (the #45
  per-piece fallback signature: the chain published no unit price, the
  crawler copied the selling price, base.py:811), yet /v2/search/ and
  /v2/products/ published unit_price_min = 0.014 with base_quantity = 10
  while /v2/basket/ published the raw 0.14 — a 10x disagreement on the
  same EAN. Market proof: 10/1 egg packs are EUR 1.69-3.55, so EUR 0.14
  per pack is 12-24x below every comparable; EUR 0.14 per egg
  (EUR 1.40/pack) is in market.

Fix under test: the per-piece canonicalisation guard in
``service.routers.v2._aggregate_chains`` — when the row's arithmetic
proves per-piece pricing (the #45 signature, or the feed quantity
resolving to exactly one piece), the name's pack token must not divide
the price: the feed's quantity is published (base_quantity 1,
unit_price_min = min_price), or, when the feed says nothing about the
count, the name token is quarantined (no fabricated scale). Rows whose
feed quantity AGREES with the name token, or that carry an independent
unit price, are untouched.

No database, no network, no clock.
"""

from __future__ import annotations

import datetime as dt
from decimal import Decimal
from typing import Any

import pytest

CLAIM_DATE = dt.date(2026, 12, 8)  # synthetic "checked day", pinned clock

# The measured row (evidence/fix-1254-eggunit/wire-basket-branch-rows.json).
EAN = "konzum:02000043"
NAME = "JAJA K PLUS M 10/1 GASTRO"
RAW_PRICE = Decimal("0.14")  # == unit_price: the #45 per-piece fallback


def _latest_row(cp_id: int, *, unit_price, regular, eff=None, store_id=903):
    return {
        "chain_product_id": cp_id,
        "store_id": store_id,
        "price_date": CLAIM_DATE,
        "eff_price": eff if eff is not None else regular,
        "regular_price": regular,
        "special_price": None,
        "unit_price": unit_price,
        "anchor_price": None,
        "anchor_price_date": None,
        "special_sale_type": None,
        "best_price_30": None,
    }


class FakeDB:
    """Answers the v2 router's parameterised queries by SQL marker."""

    def __init__(self, *, product, cp_rows, latest_rows, chain_rows):
        self.product = product
        self.cp_rows = cp_rows
        self.latest_rows = latest_rows
        self.chain_rows = chain_rows

    async def fetch(self, sql, *args):
        if "FROM public.prices" in sql and "anchor_price_date" in sql:
            return self.latest_rows
        if "p.price_date >= $2::date" in sql:  # history window: no history
            return []
        if "FROM public.chain_products" in sql:
            return self.cp_rows
        if "SELECT id, code FROM public.chains" in sql:
            return self.chain_rows
        if "WHERE id = ANY" in sql:
            return [self.product]
        raise AssertionError(f"FakeDB got unexpected SQL: {sql}")

    async def fetchrow(self, sql, *args):
        if "WHERE ean = $1" in sql:
            return self.product
        return None

    async def fetchval(self, sql, *args):
        return None


PRODUCT: dict[str, Any] = {
    "id": 105777,
    "ean": EAN,
    "brand": None,
    "name": None,
    "quantity": None,
    "unit": None,  # products.unit is NULL on every row (measured)
}
CHAIN_ROWS = [{"id": 28, "code": "konzum"}]


@pytest.fixture()
def client_factory(monkeypatch):
    """Build a TestClient around the REAL v2 router with a swapped-in FakeDB."""
    from fastapi import FastAPI

    import service.routers.v2 as v2

    def _make(db: FakeDB) -> "object":
        from fastapi.testclient import TestClient

        monkeypatch.setattr(v2, "_v2db", lambda: db)
        app = FastAPI()
        app.include_router(v2.router, prefix="/v2")
        return TestClient(app)

    return _make


def _egg_db(unit_price, *, quantity="1.00 ko", regular=RAW_PRICE, eff=None):
    """The measured Konzum egg row, with a configurable unit_price."""
    product = dict(PRODUCT, id=105777, ean=EAN)
    cp_rows = [
        {
            "id": 105777,
            "chain_id": 28,
            "product_id": 105777,
            "code": "02000043",
            "name": NAME,
            "brand": None,
            "category": None,
            "unit": "ko",
            "quantity": quantity,
        }
    ]
    return FakeDB(
        product=product,
        cp_rows=cp_rows,
        latest_rows=[
            _latest_row(
                105777,
                unit_price=unit_price,
                regular=regular,
                eff=eff if eff is not None else regular,
            )
        ],
        chain_rows=CHAIN_ROWS,
    )


def _detail(client, ean: str):
    r = client.get(f"/v2/products/{ean}/", params={"date": CLAIM_DATE.isoformat()})
    assert r.status_code == 200, r.text
    return r.json()


# ---------------------------------------------------------------------------
# THE measured case: no 10x division, feed quantity published.
# ---------------------------------------------------------------------------


def test_konzum_egg_row_publishes_raw_price_not_tenfold_division(client_factory):
    # The regression fixture from the issue: unit_price_min must equal the
    # raw price (0.14-class), never 0.014, and base_quantity must come from
    # the feed (1 piece), not the name token (10).
    db = _egg_db(unit_price=RAW_PRICE)  # unit_price == price: #45 signature
    row = _detail(client_factory(db), EAN)["chains"][0]
    assert row["chain"] == "konzum"
    assert row["code"] == "02000043"
    # The 10x division is gone: the headline price publishes un-divided.
    assert row["unit_price_min"] == pytest.approx(0.14)
    assert row["unit_price_min"] != pytest.approx(0.014)
    # base_quantity is the FEED's quantity (1 piece), not the name's 10.
    assert row["base_quantity"] == pytest.approx(1)
    assert row["unit"] == "kom"
    assert row["min_price"] == pytest.approx(0.14)
    # The feed quantity travels with the row.
    assert row["quantity"] == "1.00 ko"


def test_konzum_egg_row_survives_a_second_store_same_shape(client_factory):
    # 186 stores carried the same row (measured); the guard is per-row, so
    # every store row of the chain publishes the same un-divided price.
    db = _egg_db(unit_price=RAW_PRICE)
    db.latest_rows.append(
        _latest_row(105777, unit_price=RAW_PRICE, regular=RAW_PRICE, store_id=906)
    )
    row = _detail(client_factory(db), EAN)["chains"][0]
    assert row["unit_price_min"] == pytest.approx(0.14)
    assert row["base_quantity"] == pytest.approx(1)
    assert row["n_stores"] == 2


# ---------------------------------------------------------------------------
# The guard must NOT fire where the division is corroborated.
# ---------------------------------------------------------------------------


def test_feed_agrees_with_name_token_still_divides(client_factory):
    # A genuine 10-pack: the feed says "10 kom" AND the name says "10/1".
    # The division is corroborated by the retailer's own quantity — the
    # guard stays out (source "name+quantity"), unit_price_min = price/10.
    db = _egg_db(unit_price=RAW_PRICE, quantity="10 kom")
    row = _detail(client_factory(db), EAN)["chains"][0]
    assert row["base_quantity"] == pytest.approx(10)
    assert row["unit_price_min"] == pytest.approx(0.014)


def test_independent_unit_price_disproves_the_fallback(client_factory):
    # A row whose unit_price DIFFERS from its own prices is an independent
    # per-base-unit statement — not the #45 fallback. With the feed silent
    # on the count, the guard never fires on such a chain: the name token
    # keeps dividing.
    db = _egg_db(unit_price=Decimal("0.018"), quantity=None)
    row = _detail(client_factory(db), EAN)["chains"][0]
    assert row["base_quantity"] == pytest.approx(10)
    assert row["unit_price_min"] == pytest.approx(0.014)


def test_signature_with_placeholder_neto_keeps_name_division(client_factory):
    # The #45 signature ALONE is not a trigger: the #245/#228 pack-total
    # rows (pivac "JAJA M 20 komada*PIVAC", NETO "0,2" = 20/100) carry the
    # same signature and are PINNED to divide by the name token
    # (test_pack_size_482.py::test_pivac_egg_card_245). The feed's
    # ONE-PIECE statement is the discriminator — a placeholder fraction is
    # not one.
    db = _egg_db(unit_price=RAW_PRICE, quantity="0,2")
    row = _detail(client_factory(db), EAN)["chains"][0]
    assert row["base_quantity"] == pytest.approx(10)
    assert row["unit_price_min"] == pytest.approx(0.014)


# ---------------------------------------------------------------------------
# EAN parity: /v2/basket/ and /v2/search|products/ agree on the same row.
# ---------------------------------------------------------------------------


def test_basket_and_search_agree_on_the_egg_ean(client_factory, monkeypatch):
    # The issue's parity requirement: for the same EAN the basket item's
    # unit price and the search/product canonical unit price must agree.
    # Before the fix: basket 0.14 (raw) vs search 0.014 (10x divided).
    import asyncio

    from service.config import settings

    if settings.v2_rate_limit_per_min < 100_000:
        settings.v2_rate_limit_per_min = 100_000
    import service.routers.v2 as v2

    db = _egg_db(unit_price=RAW_PRICE)
    # Search/product surface: the canonical chain row.
    search_row = _detail(client_factory(db), EAN)["chains"][0]

    # Basket surface: the same DB answers the basket's queries.
    class BasketDB(FakeDB):
        async def fetch(self, sql, *args):
            if "cjena.store_town st" in sql:
                return [
                    {
                        "store_id": 903,
                        "chain_code": "konzum",
                        "store_code": "0903",
                        "address": None,
                        "store_type": None,
                    }
                ]
            if "FROM public.products" in sql:
                return [{"id": 105777, "ean": EAN}]
            if "FROM public.chain_products" in sql:
                return [{"id": 105777, "chain_id": 28, "product_id": 105777}]
            if "FROM public.prices" in sql:
                return self.latest_rows
            return await super().fetch(sql, *args)

        async def fetchrow(self, sql, *args):
            if "cjena.towns" in sql:
                return {
                    "id": 1,
                    "slug": "osijek",
                    "name": "Osijek",
                    "municipality": None,
                    "county": None,
                    "lat": None,
                    "lon": None,
                    "town_has_mapping": True,
                }
            return None

    monkeypatch.setattr(v2, "_v2db", lambda: BasketDB(**_egg_kwargs(db)))
    out = asyncio.run(v2.basket(town="osijek", eans=EAN, chains=None))
    item = out["stores"][0]["items"][0]
    # Parity: the basket's raw unit price equals the search canonical one.
    assert item["unit_price"] == pytest.approx(search_row["unit_price_min"])
    assert item["unit_price"] == pytest.approx(0.14)


def _egg_kwargs(db: FakeDB) -> dict[str, Any]:
    return {
        "product": db.product,
        "cp_rows": db.cp_rows,
        "latest_rows": db.latest_rows,
        "chain_rows": db.chain_rows,
    }


# ---------------------------------------------------------------------------
# Pure-function unit tests for the guard helpers.
# ---------------------------------------------------------------------------


def test_feed_piece_quantity_resolves_only_one_piece():
    from service.routers.v2 import _feed_piece_quantity

    assert _feed_piece_quantity("1.00 ko") == Decimal(1)
    assert _feed_piece_quantity("1 kom") == Decimal(1)
    assert _feed_piece_quantity("10 kom") is None
    assert _feed_piece_quantity("1 L") is None
    assert _feed_piece_quantity("0,5 kg") is None
    assert _feed_piece_quantity(None) is None
    assert _feed_piece_quantity("") is None


def test_per_piece_evidence_signature_and_independent_price():
    from service.routers.v2 import _per_piece_evidence

    # The #45 fallback signature: unit_price == the row's own price.
    assert _per_piece_evidence(
        [
            {
                "unit_price": Decimal("0.14"),
                "regular_price": Decimal("0.14"),
                "special_price": None,
                "eff_price": Decimal("0.14"),
            }
        ]
    ) == (False, True)
    # An independent unit price (differs from every price) disproves it.
    assert _per_piece_evidence(
        [
            {
                "unit_price": Decimal("0.18"),
                "regular_price": Decimal("1.80"),
                "special_price": None,
                "eff_price": Decimal("1.80"),
            }
        ]
    ) == (True, False)
    # Rows without a unit price carry no statement.
    assert _per_piece_evidence(
        [
            {
                "unit_price": None,
                "regular_price": Decimal("4.50"),
                "special_price": None,
                "eff_price": Decimal("4.50"),
            }
        ]
    ) == (False, False)
