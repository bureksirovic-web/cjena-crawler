"""Agragold case-pack regression — cjena-crawler #222.

The retailer title describes one 1 kg bag while the offer price covers a
10 kg case.  The response must keep those facts distinct: ``base_quantity``
is the sellable outer amount, and the additive fields explain its inner pack.
"""

import datetime as dt
from decimal import Decimal

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from service.routers import v2


CLAIM_DATE = dt.date(2026, 12, 6)


def _price(chain_product_id: int, price: str) -> dict:
    value = Decimal(price)
    return {
        "chain_product_id": chain_product_id,
        "store_id": chain_product_id,
        "price_date": CLAIM_DATE,
        "eff_price": value,
        "regular_price": value,
        "special_price": None,
        "unit_price": value,
        "anchor_price": None,
        "anchor_price_date": None,
        "special_sale_type": None,
        "best_price_30": None,
    }


class _AgragoldDB:
    product = {
        "id": 222,
        "ean": "9007829025109",
        "brand": "Agragold",
        # The historical products.name value came from Metro.  It is a raw
        # retailer title, not a safe canonical title for a 10 kg case.
        "name": "1KG AGRAGOLD BIJ KRIST ŠEĆER",
        "quantity": None,
        "unit": None,
    }
    chain_products = [
        {
            "id": 1015538,
            "chain_id": 1,
            "product_id": 222,
            "code": "1015538",
            "name": "AGRAGOLD BIJ KRIST ŠEĆER",
            "brand": "Agragold",
            "category": None,
            "unit": "g (1kg)",
            "quantity": "10",
        },
        {
            "id": 263598,
            "chain_id": 2,
            "product_id": 222,
            "code": "263598",
            "name": "1KG AGRAGOLD BIJ KRIST ŠEĆER",
            "brand": "Agragold",
            "category": None,
            "unit": "G",
            "quantity": "10000 G",
        },
    ]

    async def fetchrow(self, sql, *args):
        if "WHERE ean = $1" in sql:
            return self.product
        return None

    async def fetchval(self, sql, *args):
        return None

    async def fetch(self, sql, *args):
        if "FROM public.products" in sql:
            return [self.product]
        if "FROM public.chain_products" in sql:
            return self.chain_products
        if "FROM public.prices" in sql and "anchor_price_date" in sql:
            return [_price(1015538, "8.49"), _price(263598, "9.63")]
        if "p.price_date >= $2::date" in sql:
            return []
        if "SELECT id, code FROM public.chains" in sql:
            return [{"id": 1, "code": "lidl"}, {"id": 2, "code": "metro"}]
        raise AssertionError(sql)


@pytest.fixture()
def client(monkeypatch):
    db = _AgragoldDB()
    monkeypatch.setattr(v2, "_v2db", lambda: db)
    app = FastAPI()
    app.include_router(v2.router, prefix="/v2")
    return TestClient(app)


def test_agragold_case_exposes_inner_and_outer_packs(client):
    response = client.get(
        "/v2/products/9007829025109/", params={"date": CLAIM_DATE.isoformat()}
    )
    assert response.status_code == 200, response.text
    product = response.json()

    # The title is annotated rather than silently rewriting the raw retailer
    # string.  The card's existing 10 kg size line now agrees with it.
    assert product["name"] == "1KG AGRAGOLD BIJ KRIST ŠEĆER (10 × 1 kg)"
    assert (product["unit"], product["base_quantity"]) == ("kg", 10.0)

    rows = {row["chain"]: row for row in product["chains"]}
    for row, price in ((rows["lidl"], 8.49), (rows["metro"], 9.63)):
        assert (row["unit"], row["base_quantity"]) == ("kg", 10.0)
        assert row["inner_pack_quantity"] == 1.0
        assert row["outer_pack_count"] == 10
        assert row["unit_price_min"] == pytest.approx(price / 10)
