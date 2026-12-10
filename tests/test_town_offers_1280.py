"""Exercise the same municipality scope across the public shopping routes."""

from contextlib import asynccontextmanager
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from service.db.ro import ReadOnlyDatabase
from service.routers import v2
from tests._db_provision import _pg, deprovision, provision_scratch

PAPRIKA = "3859890104117"
COFFEE = "1234567890128"
FAR_ONLY = "1234567890135"
OIL = "3858882210010"


@pytest.fixture
def town_client(monkeypatch):
    provision = provision_scratch(with_schema=True)
    try:
        _pg(
            Path("service/db/cjena_schema.sql").read_text(),
            database=provision.database,
        )
        _pg(
            f"""
            INSERT INTO cjena.towns (slug, name, municipality, county, lat, lon)
            VALUES ('valpovo','Valpovo','Grad Valpovo','Osječko-baranjska',45.6608,18.4186),
                   ('ladimirevci','Ladimirevci','Valpovo','Osječko-baranjska',45.6256,18.4486),
                   ('osijek','Osijek','Osijek','Osječko-baranjska',45.55,18.69),
                   ('petrijevci','Petrijevci','Općina Petrijevci','Osječko-baranjska',45.62,18.54),
                   ('josipovac','Josipovac','Osijek','Osječko-baranjska',45.58,18.57),
                   ('other-county','Drugo naselje','Valpovo','Istarska',45.02,14.15),
                   ('drenje-2','Drenje','Općina Drenje','Osječko-baranjska',45.38,18.28),
                   ('drenje','Drenje','Raša','Istarska',45.02,14.15);
            INSERT INTO chains (id, code) VALUES (1, 'boso');
            INSERT INTO stores (id, chain_id, code, address, city, lat, lon)
            VALUES (1, 1, 'valpovo', 'Ulica 1', 'Valpovo', 45.66,18.42),
                   (2, 1, 'ladimirevci', 'Braće Radića 9', 'Ladimirevci',45.6256,18.4486),
                   (3, 1, 'petrijevci', 'Ulica 3', 'Petrijevci',45.62,18.54),
                   (4, 1, 'osijek', 'Ulica 4', 'Osijek',45.55,18.69),
                   (5, 1, 'drenje', 'Ulica 5', 'Drenje',45.38,18.28),
                   (6, 1, 'josipovac', 'Ulica 6', 'Josipovac',45.58,18.57),
                   (7, 1, 'other-county', 'Ulica 7', 'Drugo naselje',45.02,14.15);
            INSERT INTO cjena.store_town
              (store_key, chain_code, store_code, town_slug, method, confidence)
            SELECT code, 'boso', code, CASE WHEN code = 'drenje' THEN 'drenje-2'
                                          ELSE code END, 'manual', 1
            FROM stores;
            INSERT INTO products (id, ean, name)
            VALUES (1, '{PAPRIKA}', 'Šafram paprika mljevena slatka 500 g'),
                   (2, '{COFFEE}', 'Kava 200 g'),
                   (3, '{FAR_ONLY}', 'Kava 400 g'),
                   (4, '{OIL}', 'Zvijezda suncokretovo ulje 1 L');
            INSERT INTO chain_products (id, chain_id, product_id, code, name)
            SELECT id, 1, id, ean, name FROM products;
            INSERT INTO prices (chain_product_id, store_id, price_date, regular_price, available)
            VALUES (1, 2, CURRENT_DATE, 7.99, true),
                   (1, 4, CURRENT_DATE, 5, true),
                   (1, 7, CURRENT_DATE, 4, true),
                   (4, 5, CURRENT_DATE, 1.59, true),
                   (2, 1, CURRENT_DATE - 1, 1, true),
                   (2, 1, CURRENT_DATE, 1, false),
                   (2, 3, CURRENT_DATE, 2, true),
                   (2, 4, CURRENT_DATE, 3, true),
                   (2, 6, CURRENT_DATE, 1.50, true),
                   (3, 4, CURRENT_DATE, 4, true);
            GRANT USAGE ON SCHEMA public, cjena TO {provision.role};
            GRANT SELECT ON ALL TABLES IN SCHEMA public, cjena TO {provision.role};
            """,
            database=provision.database,
        )

        @asynccontextmanager
        async def lifespan(app):
            db = ReadOnlyDatabase(provision.dsn)
            await db.connect()
            monkeypatch.setattr(v2, "_v2db", lambda: db)
            try:
                yield
            finally:
                await db.close()

        app = FastAPI(lifespan=lifespan)
        app.include_router(v2.router, prefix="/v2")
        with TestClient(app) as client:
            yield client
    finally:
        deprovision(provision)


def get(client, path, **params):
    response = client.get(f"/v2/{path}/", params=params)
    assert response.status_code == 200, response.text
    return response.json()


def test_valpovo_lists_searches_and_prices_ladimirevci(town_client):
    town = "valpovo"
    stores = get(town_client, f"towns/{town}/stores")["stores"]
    assert {row["store_code"] for row in stores} == {"valpovo", "ladimirevci"}
    product = get(town_client, f"products/{PAPRIKA}", town=town)
    assert [(row["chain"], row["min_price"]) for row in product["chains"]] == [
        ("boso", 7.99)
    ]
    assert product["store_source"] == "store_town"
    assert product.get("nearby_offer") is None
    search = get(town_client, "search", town=town, q="paprika")["products"]
    assert search[0]["ean"] == PAPRIKA
    assert search[0]["chains"][0]["min_price"] == 7.99
    basket = get(town_client, "basket", town=town, eans=PAPRIKA)
    branch = next(row for row in basket["stores"] if row["store_code"] == "ladimirevci")
    assert branch["town_name"] == "Ladimirevci"
    assert branch["items"][0]["price"] == 7.99
    plan = town_client.post(
        "/v2/basket/plan/", json={"town": town, "items": [{"ean": PAPRIKA, "qty": 1}]}
    )
    assert plan.status_code == 200, plan.text
    assert plan.json()["single"]["total"] == 7.99
    lines = town_client.post(
        "/v2/basket/lines", json={"town": town, "lines": [{"ean": PAPRIKA, "qty": 1}]}
    )
    assert lines.status_code == 200, lines.text
    assert any(
        row["store_code"] == "ladimirevci" and row["total"] == 7.99
        for row in lines.json()["stores"]
    )


def test_product_fallback_uses_priced_stores_and_keeps_scope(town_client):
    detail = get(town_client, f"products/{COFFEE}", town="valpovo")
    assert all(row["min_price"] is None for row in detail["chains"])
    assert detail["nearby_offer"]["city"] == "Petrijevci"
    assert detail["nearby_offer"]["price"] == 2
    assert 0 < detail["nearby_offer"]["distance_m"] < 20_000
    assert detail["national_price_range"] == {"min": 1.5, "max": 3}
    narrow = get(town_client, f"products/{COFFEE}", town="valpovo", radius_km=3)
    assert narrow["nearby_offer"] is None
    assert narrow["national_price_range"] == detail["national_price_range"]
    far = get(town_client, f"products/{FAR_ONLY}", town="valpovo")
    assert far["nearby_offer"] is None
    assert far["national_price_range"] == {"min": 4, "max": 4}


def test_drenje_namesake_keeps_its_own_scope(town_client):
    correct = get(town_client, f"products/{OIL}", town="drenje-2")
    other = get(town_client, f"products/{OIL}", town="drenje")
    search = get(town_client, "search", town="drenje-2", q="ulje")["products"]
    assert correct["chains"][0]["min_price"] == 1.59
    assert search[0]["ean"] == OIL
    assert not other["chains"]
    assert other["nearby_offer"] is None
