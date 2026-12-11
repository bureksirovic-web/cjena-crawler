"""Owner regressions for plant milk and plain ingredients on the v2 routes."""

from contextlib import asynccontextmanager
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from service.db.ro import ReadOnlyDatabase
from service.ratelimit import SlidingWindowRateLimiter
from service.routers import v2
from tests._db_provision import (
    _pg,
    deprovision,
    load_current_store_prices,
    provision_scratch,
)

OAT_DRINKS = (
    ("konzum", "NAPITAK OD ZOBI 1 L", 2),
    ("kaufland", "ZOBENI NAPITAK 1 L", 2),
    ("lidl", "NAPITAK ZOB 1 L", 2),
    ("spar", "BIO NAPITAK NA BAZI ZOBI 1 L", 2),
    ("plodine", "NAPITAK NATUR PUR ZOB 1 L", 2),
)
SPECIFIC_PLANT_MILKS = [
    ("zobeno mlijeko", OAT_DRINKS),
    ("sojino mlijeko", (("boso", "NAPITAK OD SOJE 1 L", 1.35),)),
    ("bademovo mlijeko", (("ntl", "BADEMOV NAPITAK 1 L", 1.55),)),
    ("rižino mlijeko", (("studenac", "NAPITAK OD RIŽE 1 L", 1.65),)),
    ("kokosovo mlijeko", (("tommy", "KOKOS NAPITAK 1 L", 1.85),)),
]
# One matching drink per chain lets the generic basket line show every offer.
PLANT_DRINKS = (
    *(offer for _, offers in SPECIFIC_PLANT_MILKS for offer in offers),
    ("bipa", "BILJNI NAPITAK 1 L", 2.45),
)
PLANT_MILK_CASES = [*SPECIFIC_PLANT_MILKS, ("biljno mlijeko", PLANT_DRINKS)]
CHAINS = tuple(chain for chain, _, _ in PLANT_DRINKS)
OFFERS = [
    *((chain, name, None, "L", "1", price) for chain, name, price in PLANT_DRINKS),
    ("bipa", "BI HOME ABRAZIVNO MLIJEKO 500 ml", None, "L", "0.5", 1),
    ("bipa", "MLIJEKO 500 ml", "NEHRANA", "L", "0.5", 1),
    ("bipa", "LEDENA KAVA ZOBENO MLIJEKO 500 ml", None, "L", "0.5", 1),
    ("bipa", "NAPITAK OD ZOBI 500 ml", "Kozmetika", "L", "0.5", 1),
    ("bipa", "ZOBENO MLIJEKO 500 ml", None, "L", "0.5", 1),
    ("bipa", "MLIJEKO NAPITAK OD GRAŠKA 1 L", None, "L", "1", 1),
    ("konzum", "TRAJNO MLIJEKO 1 L", "Hrana", "L", "1", 2),
    ("konzum", "JUHA KREM GLJIVE 65 g", "Hrana", "kg", "0.065", 0.1),
    ("konzum", "SJECKANE GLJIVE 500 g", None, "kg", "0.5", 1),
    ("konzum", "GLJIVE ŠAMPINJONI 500 g", None, "kg", "0.5", 2),
    ("kaufland", "RISO GALLO RIŽOTO GLJIVE 500 g", "Hrana", "kg", "0.5", 1),
    ("kaufland", "SJECKANE GLJIVE 500 g", None, "kg", "0.5", 1),
    ("kaufland", "BIO ŠAMPINJONI 500 g", "Gljive", "kg", "0.5", 2),
    ("lidl", "ZAMRZ PIZZA GLJIV 500 g", None, "kg", "0.5", 1),
    ("lidl", "INST. TJ. MAGGI GLJIVE 500 g", None, "kg", "0.5", 1),
    ("lidl", "GLJIVE KREM JUHA 500 g", None, "kg", "0.5", 1),
    ("spar", "ČIPS LEĆA 100 g", None, "kg", "0.1", 0.1),
    ("spar", "LEĆA CRVENA 500 g", None, "kg", "0.5", 2),
    ("plodine", "ČIPS OD LEĆE 100 g", None, "kg", "0.1", 0.1),
]


@pytest.fixture(scope="module")
def matching_database():
    db = provision_scratch(with_schema=True)
    try:
        schema = Path(v2.__file__).resolve().parents[1] / "db" / "cjena_schema.sql"
        _pg(schema.read_text(), database=db.database)
        load_current_store_prices(db.database)
        _pg(
            f"""
            INSERT INTO cjena.towns (slug, name) VALUES ('djakovo', 'Đakovo');
            INSERT INTO chains (code)
                SELECT unnest(ARRAY[{", ".join(repr(c) for c in CHAINS)}]);
            INSERT INTO stores (chain_id, code) SELECT id, code FROM chains;
            INSERT INTO cjena.store_town
                (store_key, chain_code, store_code, town_slug, method, confidence)
                SELECT code, code, code, 'djakovo', 'manual', 1 FROM chains;
            GRANT USAGE ON SCHEMA public, cjena TO {db.role};
            GRANT SELECT ON ALL TABLES IN SCHEMA public, cjena TO {db.role};
            """,
            database=db.database,
        )
        for index, (chain, name, category, unit, quantity, price) in enumerate(OFFERS):
            _pg(
                f"""
                WITH product AS (
                    INSERT INTO products (ean) VALUES ('38500000{index:05}')
                    RETURNING id
                ), listing AS (
                    INSERT INTO chain_products
                        (chain_id, product_id, code, name, category, unit, quantity)
                    SELECT chains.id, product.id, '{index}', '{name}',
                           {repr(category) if category else "NULL"}, '{unit}', '{quantity}'
                    FROM chains, product WHERE chains.code = '{chain}'
                    RETURNING id, chain_id
                )
                INSERT INTO prices
                    (chain_product_id, store_id, price_date, regular_price)
                SELECT listing.id, stores.id, CURRENT_DATE, {price}
                FROM listing JOIN stores USING (chain_id);
                """,
                database=db.database,
            )
        yield db
    finally:
        deprovision(db)


@pytest.fixture
def matching_client(matching_database, monkeypatch):
    db = ReadOnlyDatabase(matching_database.dsn)

    @asynccontextmanager
    async def lifespan(app):
        await db.connect()
        try:
            yield
        finally:
            await db.close()

    monkeypatch.setattr(v2, "_v2db", lambda: db)
    monkeypatch.setattr(v2, "_limiter", SlidingWindowRateLimiter(max_requests=120))
    app = FastAPI(lifespan=lifespan)
    app.include_router(v2.router, prefix="/v2")
    with TestClient(app) as client:
        yield client


def _basket(client, *queries):
    response = client.post(
        "/v2/basket-lines/?town=djakovo",
        json={"lines": [{"query": query} for query in queries]},
    )
    assert response.status_code == 200, response.text
    return {store["chain"]: store["lines"] for store in response.json()["stores"]}


@pytest.mark.parametrize(
    ("query", "name"),
    [
        (" ZOBENO  MLIJEKO ", "NAPITAK OD ZOBI 1 L"),
        ("sojino mlijeko", "NAPITAK OD SOJE"),
        ("bademovo mlijeko", "BADEMOV NAPITAK"),
        ("rizino mlijeko", "NAPITAK OD RIŽE"),
        ("kokosovo mlijeko", "KOKOS NAPITAK"),
        ("biljno mlijeko", "NAPITAK ZOB"),
        ("biljno mlijeko", "BILJNI NAPITAK"),
    ],
)
def test_issue_165_plant_milk_synonym_table(query, name):
    from service.listing_queries import listing_rules

    rules = listing_rules(query)
    assert rules.required_name
    assert rules.accepts(name, None)
    assert not rules.accepts("MLIJEKO 1 L", None)
    assert not rules.accepts("NAPITAK RIŽOTO", None)


@pytest.mark.parametrize(("query", "offers"), PLANT_MILK_CASES)
@pytest.mark.parametrize("fuzzy", [True, False])
def test_issue_165_plant_milk_search(matching_client, query, offers, fuzzy):
    response = matching_client.get(
        "/v2/search/",
        params={"q": query, "town": "djakovo", "fuzzy": fuzzy},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["query"] == query
    assert sorted(
        (
            product["name"],
            [(chain["chain"], chain["min_price"]) for chain in product["chains"]],
        )
        for product in body["products"]
    ) == sorted((name, [(chain, price)]) for chain, name, price in offers)


@pytest.mark.parametrize(("query", "offers"), PLANT_MILK_CASES)
def test_issue_165_plant_milk_basket(matching_client, query, offers):
    basket = _basket(matching_client, query)
    assert set(basket) == set(CHAINS)
    chosen_offers = []
    for chain, (line,) in basket.items():
        assert line["query"] == query
        if line["missing"]:
            assert line["chosen"] is None and line["price"] is None
        else:
            chosen = line["chosen"]
            assert line["price"] == chosen["price"]
            chosen_offers.append((chain, chosen["name"], chosen["price"]))
    assert sorted(chosen_offers) == sorted(offers)


def test_issue_165_plant_and_bare_milk_basket(matching_client):
    basket = _basket(matching_client, "zobeno mlijeko", "mlijeko")
    for chain, name, _ in OAT_DRINKS:
        assert basket[chain][0]["chosen"]["name"] == name
        assert basket[chain][0]["query"] == "zobeno mlijeko"
    assert basket["konzum"][1]["chosen"]["name"] == "TRAJNO MLIJEKO 1 L"
    assert all(line["missing"] and line["chosen"] is None for line in basket["bipa"])


def test_issue_165_bare_milk_search(matching_client):
    response = matching_client.get(
        "/v2/search/", params={"q": "mlijeko", "town": "djakovo"}
    )
    assert response.status_code == 200, response.text
    assert [product["name"] for product in response.json()["products"]] == [
        "TRAJNO MLIJEKO 1 L"
    ]


def test_issue_166_plain_ingredients_and_composite_only_stores(matching_client):
    basket = _basket(matching_client, "gljive", "leća")
    assert basket["konzum"][0]["chosen"]["name"] == "GLJIVE ŠAMPINJONI 500 g"
    assert basket["kaufland"][0]["chosen"]["name"] == "BIO ŠAMPINJONI 500 g"
    assert basket["spar"][1]["chosen"]["name"] == "LEĆA CRVENA 500 g"
    for line in (basket["lidl"][0], basket["plodine"][1]):
        assert line["missing"] and line["chosen"] is None and line["price"] is None
