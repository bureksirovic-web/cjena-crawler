"""Regression coverage for the home grid's batched town search."""

import pytest
from asyncpg import QueryCanceledError
from fastapi import FastAPI
from fastapi.testclient import TestClient

from service.routers import v2

HOME_TERMS = ("mlijeko", "kruh", "jaja", "ulje", "šećer", "brašno", "kava", "sol")


def _first_priced_tile(products):
    for product in products:
        offers = [
            offer
            for offer in product["chains"]
            if offer["min_price"] is not None and offer["price_date"] is not None
        ]
        if offers:
            cheapest = min(offers, key=lambda offer: offer["min_price"])
            return {
                "status": "hit",
                "hit": {
                    "product": {
                        "ean": product["ean"],
                        "name": product["name"]
                        if product["name"] is not None
                        else product["ean"],
                    },
                    "cheapest": {
                        "price": cheapest["min_price"],
                        "date": cheapest["price_date"],
                        "chainCode": cheapest["chain"],
                    },
                },
            }
    return {"status": "no-price"}


@pytest.mark.parametrize("town", ["zagreb", "begluci", "orahovica", "does-not-exist"])
def test_staples_matches_home_grid(client, town, monkeypatch):
    expected = []
    for query in HOME_TERMS:
        search = client.get(
            "/v2/search/", params={"q": query, "town": town, "limit": 24}
        )
        if town == "does-not-exist":
            assert search.status_code == 404
            expected.append({"status": "no-price"})
        else:
            assert search.status_code == 200
            assert not search.json().get("degraded")
            expected.append(_first_priced_tile(search.json()["products"]))

    db = v2._v2db()
    statements = []
    fetch = db.fetch

    async def counted_fetch(sql, *args, **kwargs):
        statements.append(sql)
        return await fetch(sql, *args, **kwargs)

    monkeypatch.setattr(db, "fetch", counted_fetch)
    response = client.get("/v2/staples", params={"town": town})
    assert response.status_code == 200, response.text
    assert response.json() == {"town": town, "tiles": expected, "outage": False}
    assert len(statements) == 1


def test_staples_openapi():
    app = FastAPI()
    app.include_router(v2.router, prefix="/v2")
    operation = app.openapi()["paths"]["/v2/staples"]["get"]
    assert {param["name"] for param in operation["parameters"]} == {"town", "profile"}
    assert next(p for p in operation["parameters"] if p["name"] == "town")["required"]
    responses = operation["responses"]
    assert set(responses) == {"200", "422", "503"}
    assert responses["200"]["content"]["application/json"]["schema"]["$ref"]


@pytest.mark.parametrize(
    "params", [{}, {"town": " "}, {"town": "zagreb", "profile": "other"}]
)
def test_staples_rejects_invalid_input_without_querying(params, monkeypatch):
    def unexpected_db():
        pytest.fail("invalid inputs should be rejected before database access")

    monkeypatch.setattr(v2, "_v2db", unexpected_db)
    app = FastAPI()
    app.include_router(v2.router, prefix="/v2")
    with TestClient(app) as client:
        assert client.get("/v2/staples", params=params).status_code == 422


def test_staples_timeout_is_retryable(client, monkeypatch):
    async def timeout(*args, **kwargs):
        raise QueryCanceledError()

    monkeypatch.setattr(v2._v2db(), "fetch", timeout)
    response = client.get("/v2/staples", params={"town": "zagreb"})
    assert response.status_code == 503


def test_staples_selects_first_usable_price_and_breaks_chain_ties_by_code():
    products = [
        {"ean": "unpriced", "chains": [{"min_price": 0.1, "price_date": None}]},
        {
            "ean": "first",
            "name": None,
            "chains": [
                {"chain": "konzum", "min_price": 1.99, "price_date": "2026-12-01"},
                {"chain": "lidl", "min_price": 1.99, "price_date": "2026-12-06"},
            ],
        },
        {
            "ean": "cheaper",
            "chains": [
                {"chain": "lidl", "min_price": 0.90, "price_date": "2026-12-06"},
            ],
        },
    ]
    assert v2._first_priced_staple(products).model_dump(mode="json") == {
        "status": "hit",
        "hit": {
            "product": {"ean": "first", "name": "first"},
            "cheapest": {"chainCode": "konzum", "date": "2026-12-01", "price": 1.99},
        },
    }
