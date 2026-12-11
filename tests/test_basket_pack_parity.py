"""tests/test_basket_pack_parity.py — cjena-crawler#285 (RC3-T3a, basket parity).

Astra finding (RC3 design, review item D): the basket queries lack pack
inputs — ``/v2/basket/`` items published the row's raw ``unit_price`` (the
crawler's fallback copy when the chain published none), while ``/v2/search``
and ``/v2/products`` published the canonical ``unit_price_min`` /
``base_quantity`` computed by ``canonicalise_pack`` from the listing's
``name``/``quantity``/``unit``. The same EAN could therefore quote one unit
price in search and another in the basket (the hr#1254 parity gap).

Fix under test: the basket endpoint passes each listing's quantity/unit/name
into ``canonicalise_pack``; basket items gain ``unit_price_min``, ``unit``,
``base_quantity`` and ``canonical_pack``. ``price``/``unit_price`` keep their
meaning (the web uses them per item); the legacy field names are the search
path's names.

Parity rule (issue #285 body): for the same listing, store and price date,
``/v2/basket`` and ``/v2/search`` return IDENTICAL ``unit_price_min`` and
``base_quantity``.

Fixture: the ``tests/test_eggunit_253.py`` FakeDB rows (Konzum egg EAN
``konzum:02000043``, "JAJA K PLUS M 10/1 GASTRO", quantity "1.00 ko",
unit_price == regular_price == 0.14 — the #45 per-piece fallback signature).

No database, no network, no clock.
"""

from __future__ import annotations

import asyncio
import datetime as dt
from decimal import Decimal
from typing import Any

import pytest

from tests.test_eggunit_253 import (
    CHAIN_ROWS,
    EAN,
    NAME,
    PRODUCT,
    RAW_PRICE,
    FakeDB,
    _latest_row,
)

CLAIM_DATE = dt.date(2026, 12, 8)  # same pinned clock as the eggunit suite


def _load_v2():
    """Import service.routers.v2 lazily, guard against limiter pinning.

    Mirrors tests/test_eggunit_253.py: v2 builds its rate limiter from
    settings at import time, so the rate limit is raised first.
    """
    from service.config import settings

    if settings.v2_rate_limit_per_min < 100_000:
        settings.v2_rate_limit_per_min = 100_000
    import service.routers.v2 as v2

    return v2


class BasketDB(FakeDB):
    """The eggunit FakeDB answering the basket's queries.

    The chain_products rows carry the FULL listing (name/quantity/unit):
    those are the pack inputs the basket endpoint must pass into
    canonicalise_pack (#285). The bare-row shape the old basket code needed
    no longer describes what the endpoint reads.
    """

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
            return [dict(self.product)]
        if "FROM public.chain_products" in sql:
            return self.cp_rows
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
        return await super().fetchrow(sql, *args)


def _egg_db(unit_price=RAW_PRICE, *, quantity="1.00 ko", regular=RAW_PRICE) -> BasketDB:
    """The measured Konzum egg listing rows (same as the eggunit fixture)."""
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
    return BasketDB(
        product=product,
        cp_rows=cp_rows,
        latest_rows=[
            _latest_row(
                105777,
                unit_price=unit_price,
                regular=regular,
                eff=regular,
            )
        ],
        chain_rows=CHAIN_ROWS,
    )


async def _basket_item(db: FakeDB, ean: str = EAN) -> dict[str, Any]:
    v2 = _load_v2()
    out = await v2.basket(town="osijek", eans=ean, chains=None)
    return out["stores"][0]["items"][0]


def _search_row(db: FakeDB) -> dict[str, Any]:
    """The canonical chain row for the same listing via /v2/products/."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    v2 = _load_v2()
    app = FastAPI()
    app.include_router(v2.router, prefix="/v2")
    client = TestClient(app)
    # Swap the DB for this call only (the eggunit suite's pattern).
    original = v2._v2db
    v2._v2db = lambda: db
    try:
        r = client.get(f"/v2/products/{EAN}/", params={"date": CLAIM_DATE.isoformat()})
    finally:
        v2._v2db = original
    assert r.status_code == 200, r.text
    return r.json()["chains"][0]


# ---------------------------------------------------------------------------
# The basket item carries the canonical pack (fails before the fix: the keys
# do not exist yet).
# ---------------------------------------------------------------------------


def test_basket_item_gains_canonical_pack_fields(monkeypatch):
    v2 = _load_v2()
    db = _egg_db()
    monkeypatch.setattr(v2, "_v2db", lambda: db)
    item = asyncio.run(_basket_item(db))
    # Additive fields only — the existing item keys keep their meaning.
    assert item["price"] == pytest.approx(0.14)
    assert item["unit_price"] == pytest.approx(0.14)
    assert item["unit_price_min"] == pytest.approx(0.14)
    assert item["base_quantity"] == pytest.approx(1)
    assert item["unit"] == "kom"
    assert item["canonical_pack"] is not None
    assert item["canonical_pack"]["pack_count"] == 1
    assert item["canonical_pack"]["evidence"] == "quantity"


# ---------------------------------------------------------------------------
# THE parity rule: for the same listing, store and price date, /v2/basket
# and /v2/search return identical unit_price_min and base_quantity.
# ---------------------------------------------------------------------------


def test_parity_unit_price_min_and_base_quantity_match_search(monkeypatch):
    db = _egg_db()
    v2 = _load_v2()
    monkeypatch.setattr(v2, "_v2db", lambda: db)
    item = asyncio.run(_basket_item(db))
    search_row = _search_row(db)
    # Identical unit price per base unit ...
    assert item["unit_price_min"] == pytest.approx(search_row["unit_price_min"])
    # ... and identical base quantity for the same listing.
    assert item["base_quantity"] == pytest.approx(search_row["base_quantity"])
    assert item["unit"] == search_row["unit"]
    assert item["canonical_pack"] == search_row["canonical_pack"]
    # Absolute pins from the measured row (guard against both sides moving
    # together by mistake): 0.14 per egg, not 0.014 per 10-pack.
    assert item["unit_price_min"] == pytest.approx(0.14)
    assert item["base_quantity"] == pytest.approx(1)


def test_parity_holds_for_a_divided_pack_too(monkeypatch):
    # A genuine 10-pack: the feed says "10 kom" AND the name says "10/1";
    # the division is corroborated (eggunit test_feed_agrees_with_name_token).
    # The basket must divide by the SAME base quantity as search.
    db = _egg_db(quantity="10 kom")
    v2 = _load_v2()
    monkeypatch.setattr(v2, "_v2db", lambda: db)
    item = asyncio.run(_basket_item(db))
    search_row = _search_row(db)
    assert item["unit_price_min"] == pytest.approx(search_row["unit_price_min"])
    assert item["base_quantity"] == pytest.approx(search_row["base_quantity"])
    assert item["base_quantity"] == pytest.approx(10)
    assert item["unit_price_min"] == pytest.approx(0.014)
    assert item["canonical_pack"] == search_row["canonical_pack"]


def test_parity_fallback_raw_unit_when_no_canonical_size(monkeypatch):
    # Luna FIX on PR #383: a listing whose unit does not canonicalise to a
    # size (here "dag") takes the raw-unit fallback on BOTH paths. The basket
    # must project exactly what the search row shows — unit "dag",
    # base_quantity None, unit_price_min None, canonical_pack None — instead
    # of inventing a division or a different unit.
    db = _dag_db()
    v2 = _load_v2()
    monkeypatch.setattr(v2, "_v2db", lambda: db)
    item = asyncio.run(_basket_item(db))
    search_row = _search_row(db)
    assert item["unit"] == search_row["unit"] == "dag"
    assert item["base_quantity"] is None
    assert search_row["base_quantity"] is None
    assert item["unit_price_min"] is None
    assert search_row["unit_price_min"] is None
    assert item["canonical_pack"] is None
    assert item["canonical_pack"] == search_row["canonical_pack"]


def _dag_db() -> BasketDB:
    """A listing whose unit does not canonicalise to a size (Luna FIX, #383).

    "ŠEĆER" with unit "dag" and no quantity/name size: canonicalise_pack
    yields size=None, unit_base=None, trusted=False, so both the basket and
    the search path fall back to the raw unit. Measured: parse_base_unit
    ("dag")[0] == "dag", is_piece_goods("ŠEĆER") is False.
    """
    product = dict(PRODUCT, id=105777, ean=EAN)
    cp_rows = [
        {
            "id": 105777,
            "chain_id": 28,
            "product_id": 105777,
            "code": "SECER",
            "name": "ŠEĆER",
            "brand": None,
            "category": None,
            "unit": "dag",
            "quantity": None,
        }
    ]
    return BasketDB(
        product=product,
        cp_rows=cp_rows,
        latest_rows=[
            _latest_row(
                105777,
                unit_price=Decimal("2.50"),
                regular=Decimal("2.50"),
                eff=Decimal("2.50"),
            )
        ],
        chain_rows=CHAIN_ROWS,
    )


# ---------------------------------------------------------------------------
# Luna FIX on PR #383 (head 0d40ff4): the basket divides by the row's OWN
# effective price (store scope), NOT by the chain minimum. This is deliberate:
# the design keeps the basket item's ``price`` meaning (the store's price), so
# ``unit_price_min`` must stay consistent with that same ``price`` — the
# invariant ``unit_price_min * base_quantity == price`` holds for the item.
# Search shows the chain MINIMUM (the cheapest offer); the two agree for the
# cheapest store and differ (by design) for a pricier one. Pinned here so the
# store-scope choice cannot silently flip to the chain minimum.
# ---------------------------------------------------------------------------


def test_basket_unit_price_follows_the_rows_own_eff_price_not_chain_min():
    # eff_price 3.00 is deliberately NOT the listing's chain minimum (the egg
    # listing's measured min is 0.14). The basket must divide by the row's own
    # eff_price — the store's price — not by some chain-minimum.
    v2 = _load_v2()
    cp = {"name": NAME, "quantity": "1.00 ko", "unit": "ko"}
    row = {
        "eff_price": Decimal("3.00"),
        "special_price": None,
        "price": Decimal("3.00"),
    }
    fields = v2._pack_parity_fields(
        cp, chain_code="konzum", price_row=row, product_name=None
    )
    # base_quantity is 1 for this per-piece listing, so unit_price_min == eff.
    assert fields["base_quantity"] == pytest.approx(1)
    assert fields["unit_price_min"] == pytest.approx(3.00)
    # The invariant: unit_price_min * base_quantity == the row's own eff_price.
    assert fields["unit_price_min"] * fields["base_quantity"] == pytest.approx(
        float(row["eff_price"])
    )
    # A NULL eff_price yields a NULL unit_price_min (no invented division).
    row_null = {"eff_price": None, "special_price": None, "price": None}
    fields_null = v2._pack_parity_fields(
        cp, chain_code="konzum", price_row=row_null, product_name=None
    )
    assert fields_null["unit_price_min"] is None


# ---------------------------------------------------------------------------
# Shape guards: additive keys must not disturb the existing basket shape.
# ---------------------------------------------------------------------------


def test_missing_item_shape_unchanged(monkeypatch):
    # A store that does not carry the EAN keeps the {"ean", "price": None}
    # shape — no pack fields are invented for an unpriced item (#609 rule).
    db = _egg_db()
    v2 = _load_v2()
    db.latest_rows = []  # no price rows at all
    monkeypatch.setattr(v2, "_v2db", lambda: db)
    out = asyncio.run(v2.basket(town="osijek", eans=EAN, chains=None))
    store = out["stores"][0]
    assert store["complete"] is False
    assert store["items"] == [{"ean": EAN, "price": None}]
