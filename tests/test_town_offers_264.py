"""RC1 route regressions using real spatial and latest-price SQL."""

from contextlib import asynccontextmanager
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from service.config import settings
from service.db.ro import ReadOnlyDatabase
from service.ratelimit import SlidingWindowRateLimiter
from service.routers import v2
from tests._db_provision import (
    _pg,
    deprovision,
    provision_scratch,
    require_local_postgres,
)

PAPRIKA = "3859890104117"
OIL = "3858882210010"
LOCAL_OIL = "3859890104131"
FAR_ONLY = "3859890104148"


@pytest.fixture(scope="module")
def offers_db():
    require_local_postgres()
    provision = provision_scratch(with_schema=True)
    try:
        _pg(
            Path("service/db/cjena_schema.sql").read_text(), database=provision.database
        )
        _pg(
            f"""
            INSERT INTO cjena.towns (slug, name, municipality, county, lat, lon) VALUES
              ('valpovo', 'Valpovo', 'Grad Valpovo', 'OBŽ', 45.66, 18.42),
              ('ladimirevci', 'Ladimirevci', 'Grad Valpovo', 'OBŽ', 45.615, 18.42),
              ('drenje', 'Drenje', 'Općina Drenje', 'OBŽ', 45.50, 18.42),
              ('punitovci', 'Punitovci', 'Općina Punitovci', 'OBŽ', 45.54, 18.42),
              ('gorjani', 'Gorjani', 'Općina Gorjani', 'OBŽ', 45.56, 18.42),
              ('distant', 'Distant', 'Grad Valpovo', 'Other county', 46.00, 18.42),
              ('storeless', 'Storeless', 'Grad Valpovo', 'OBŽ', 45.695, 18.42);
            INSERT INTO public.chains (code) VALUES ('boso'), ('spar');
            INSERT INTO public.stores (chain_id, code, city, lat, lon)
            SELECT c.id, r.code, r.city, r.lat, r.lon
            FROM (VALUES
                ('spar', 'valpovo', 'Valpovo', 45.66, 18.42),
                ('boso', 'ladimirevci', 'Ladimirevci', NULL, NULL),
                ('spar', 'drenje', 'Drenje', 45.50, 18.42),
                ('boso', 'punitovci', 'Punitovci', NULL, NULL),
                ('boso', 'gorjani', 'Gorjani', 45.56, 18.42),
                ('boso', 'distant', 'Distant', 46.00, 18.42)
            ) r(chain, code, city, lat, lon)
            JOIN public.chains c ON c.code = r.chain;
            INSERT INTO cjena.store_town
              (store_key, chain_code, store_code, town_slug, method, confidence)
            SELECT c.code || ':' || s.code, c.code, s.code, s.code, 'manual', 1
            FROM public.stores s JOIN public.chains c ON c.id = s.chain_id;
            INSERT INTO public.products (ean, name) VALUES
              ('{PAPRIKA}', 'Paprika rajčica'), ('{OIL}', 'Zvijezda suncokretovo ulje 1 L'),
              ('{LOCAL_OIL}', 'Ulje Spar'), ('{FAR_ONLY}', 'Daleki proizvod');
            INSERT INTO public.chain_products (chain_id, product_id, code, name)
            SELECT c.id, p.id, p.ean, p.name
            FROM public.products p CROSS JOIN public.chains c;
            INSERT INTO public.prices
              (chain_product_id, store_id, price_date, regular_price, available)
            SELECT cp.id, s.id, today, r.price, r.available
            FROM (VALUES
                ('{PAPRIKA}', 'ladimirevci', current_date, 7.99, true),
                ('{PAPRIKA}', 'distant', current_date, 0.01, true),
                ('{OIL}', 'punitovci', current_date, 1.99, true),
                ('{OIL}', 'gorjani', current_date, 1.29, true),
                ('{FAR_ONLY}', 'distant', current_date, 1, true),
                ('{OIL}', 'drenje', current_date - 1, 0.99, true),
                ('{OIL}', 'drenje', current_date, 0.99, false),
                ('{LOCAL_OIL}', 'drenje', current_date, 2.49, true),
                ('{LOCAL_OIL}', 'punitovci', current_date, 0.49, true)
            ) r(ean, store, today, price, available)
            JOIN public.stores s ON s.code = r.store
            JOIN public.chain_products cp ON cp.code = r.ean AND cp.chain_id = s.chain_id;
            GRANT USAGE ON SCHEMA public, cjena TO {provision.role};
            GRANT SELECT ON ALL TABLES IN SCHEMA public, cjena TO {provision.role};
            """,
            database=provision.database,
        )
        yield provision.dsn
    finally:
        deprovision(provision)


@pytest.fixture
def offers_api(offers_db, monkeypatch):
    db = ReadOnlyDatabase(offers_db, min_size=1, max_size=2)

    @asynccontextmanager
    async def lifespan(_app):
        await db.connect()
        try:
            yield
        finally:
            await db.close()

    monkeypatch.setattr(settings, "get_v2_db", lambda: db)
    monkeypatch.setattr(v2, "_limiter", SlidingWindowRateLimiter(10_000))
    app = FastAPI(lifespan=lifespan)
    app.include_router(v2.router, prefix="/v2")
    with TestClient(app) as client:
        yield client


def get(client, path, **params):
    response = client.get(f"/v2/{path}/", params=params)
    assert response.status_code == 200, response.text
    return response.json()


def test_valpovo_lists_and_prices_ladimirevci(offers_api):
    stores = get(offers_api, "towns/valpovo/stores")["stores"]
    assert {s["store_code"] for s in stores} == {"valpovo", "ladimirevci"}
    detail = get(offers_api, f"products/{PAPRIKA}", town="valpovo")
    (offer,) = detail["chains"]
    assert (offer["chain"], offer["min_price"]) == ("boso", 7.99)
    assert detail["has_town_offer"] is False
    assert offer["offer_scope"] == "nearby"
    assert offer["town_name"] == "Ladimirevci"
    assert offer["distance_km"] == pytest.approx(5, abs=0.15)


def test_drenje_fallback_is_per_ean_and_prefers_local_prices(offers_api):
    detail = get(offers_api, f"products/{OIL}", town="drenje")
    (nearby,) = detail["chains"]
    assert (nearby["min_price"], nearby["offer_scope"], nearby["town_name"]) == (
        1.99,
        "nearby",
        "Punitovci",
    )
    assert nearby["distance_km"] == pytest.approx(4.45, abs=0.15)
    (local,) = get(offers_api, f"products/{LOCAL_OIL}", town="drenje")["chains"]
    assert (local["min_price"], local["offer_scope"], local["distance_km"]) == (
        2.49,
        "town",
        None,
    )
    assert (
        get(offers_api, f"products/{OIL}", town="drenje", chains="spar")["chains"] == []
    )
    (historical,) = get(
        offers_api, f"products/{OIL}", town="drenje", include_unavailable=True
    )["chains"]
    assert (historical["min_price"], historical["offer_scope"]) == (0.99, "town")


def test_search_and_basket_preserve_offer_provenance(offers_api):
    products = get(offers_api, "search", town="drenje", q="ulje")["products"]
    assert [p["ean"] for p in products] == [LOCAL_OIL, OIL]
    assert [p["chains"][0]["offer_scope"] for p in products] == ["town", "nearby"]
    basket = get(offers_api, "basket", town="drenje", eans=f"{OIL},{LOCAL_OIL}")
    by_store = {store["store_code"]: store for store in basket["stores"]}
    oil = by_store["punitovci"]["items"][0]
    assert (oil["price"], oil["offer_scope"], oil["town_name"]) == (
        1.99,
        "nearby",
        "Punitovci",
    )
    assert by_store["punitovci"]["items"][1]["price"] is None
    assert basket["ranking"] == []


def test_legacy_storeless_ring_remains(offers_api):
    result = get(offers_api, f"products/{OIL}", town="storeless")
    assert result["store_source"] == "town_radius"
    assert result["radius_km"] == 15
    # The first ring contains Valpovo, which has no available oil offer.
    # The new per-EAN widening leaves legacy storeless scope intact.
    assert result["chains"] == []


def test_only_offers_within_twenty_km_can_fill_the_gap(offers_api):
    assert get(offers_api, f"products/{FAR_ONLY}", town="drenje")["chains"] == []


def test_local_offer_does_not_run_nearby_query(offers_api, monkeypatch):
    async def unexpected_nearby(*args):
        pytest.fail("Looked up nearby stores for an item with a town offer")

    monkeypatch.setattr(v2, "_nearby_offer_stores", unexpected_nearby)
    detail = get(offers_api, f"products/{LOCAL_OIL}", town="drenje")
    assert detail["chains"][0]["min_price"] == 2.49
    assert detail["has_town_offer"] is True


def test_valpovo_shopping_list_uses_same_scope(offers_api):
    response = offers_api.post(
        "/v2/basket/lines", json={"town": "valpovo", "lines": [{"ean": PAPRIKA}]}
    )
    assert response.status_code == 200, response.text
    rows = {store["store_code"]: store for store in response.json()["stores"]}
    assert rows["ladimirevci"]["total"] == 7.99
    assert rows["valpovo"]["total"] is None
    assert "distant" not in rows


def test_openapi_documents_offer_locations(offers_api):
    paths = offers_api.get("/openapi.json").json()["paths"]

    def response_properties(path):
        return paths[path]["get"]["responses"]["200"]["content"]["application/json"][
            "schema"
        ]["properties"]

    chain = response_properties("/v2/products/{ean}/")["chains"]["items"]["properties"]
    search_chain = response_properties("/v2/search/")["products"]["items"][
        "properties"
    ]["chains"]["items"]["properties"]
    basket_item = response_properties("/v2/basket/")["stores"]["items"]["properties"][
        "items"
    ]["items"]["properties"]
    assert chain == search_chain == basket_item
    assert chain["offer_scope"]["enum"] == ["town", "nearby"]
    assert {"distance_km", "town_name"} <= chain.keys()
