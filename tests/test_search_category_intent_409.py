"""Owner category-intent cases through the public search route on scratch PG."""

from contextlib import asynccontextmanager
from hashlib import sha256

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from service.config import Settings
from service.db.ro import ReadOnlyDatabase
from service.ratelimit import SlidingWindowRateLimiter
from service.routers import v2
from tests._db_provision import _pg, deprovision, provision_scratch, reload_cjena_schema


@pytest.fixture(scope="module")
def category_db():
    provision = provision_scratch(with_schema=True)
    try:
        reload_cjena_schema(provision)
        _pg(
            """
            INSERT INTO cjena.towns(slug, name) VALUES ('djakovo', 'Đakovo');
            INSERT INTO chains(code) VALUES ('spar'), ('lidl');
            INSERT INTO stores(chain_id, code) SELECT id, 'DJAKOVO' FROM chains;
            INSERT INTO cjena.store_town
                (store_key, chain_code, store_code, town_slug, method, confidence)
            SELECT code || ':DJAKOVO', code, 'DJAKOVO', 'djakovo', 'manual', 1
            FROM chains;

            CREATE TEMP TABLE fixture (
                id integer, chain text, name text, category text, price numeric
            );
            INSERT INTO fixture VALUES
                (1, 'spar', 'KREM JUHA OD BUNDEVE I MRKVE 620g', 'kava', 0.79),
                (2, 'spar', 'SONAX Sprej kava 300ml', 'HRANA;KOZMETIKA', 0.25),
                (3, 'spar', 'KAVA BARCAFFE &GO 1KG', 'HRANA;KUĆNE POTREPŠTINE;Piće', 0.30),
                (4, 'spar', 'KAVA BARCAFFE BIJE. KAVA 160 g', NULL, 0.50),
                (5, 'spar', 'Kava mljevena 100 g', 'HRANA', 2.89),
                (6, 'spar', 'Kava mljevena 500 g', 'HRANA', 6.99),
                (6, 'lidl', 'SONAX Sprej kava 300ml', 'KOZMETIKA', 0.15),
                (7, 'spar', 'ILLY KAVA U ZRNU 250 g', NULL, 5.50),
                (8, 'spar', 'DOLCE GUSTO KAPSULE 16 kom', NULL, 3.50),
                (9, 'spar', 'KAVA INSTANT GOLD 90 g NTL', NULL, 3),
                (10, 'spar', 'KAVA 250 G MLJEVENA FOLIJA ANAMARIJA', NULL, 5.20),
                (11, 'spar', 'KAVA GLORI 400 g MLJEV.VREĆ.', NULL, 6.99),
                (12, 'spar', 'KAVA INSTANT CREMA 75 g NTL', NULL, 3.49),
                (13, 'spar', 'KAVA MLJEVENA ZLATNA DZEZVA 200 G', NULL, 4.99),
                (14, 'spar', 'KAVA ARABESCA MINAS 500 g', NULL, 8),
                (15, 'spar', 'Gloria kava mljevena 250g', 'SREDSTVA ZA ČIŠĆENJE', 0.1),
                (16, 'spar', 'KAPSULE ZA PRANJE KAVA 20 KOM', 'HRANA;NEPREHRANA', 0.2),
                (17, 'spar', 'BOROVNICA S-BUDGET 450 g', 'HRANA', 0.55),
                (18, 'spar', 'JOGURT SKYR NATUR 400 G ALPIA', 'HRANA', 1.89),
                (19, 'lidl', 'SKYR OKUS BOROVNICE 150 G', 'HRANA', 2.19),
                (20, 'spar', 'SKYR JAGODA 150 G', 'HRANA', 0.59),
                (21, 'spar', 'BI HOME MINI VLAŽNI TOALETNI PAPIR 10/1', 'KOZMETIKA', 0.8),
                (22, 'spar', 'PALOMA TOALETNI PAPIR 10 kom', 'Hrana;PROIZVODI ZA KUĆANSTVO', 3.59),
                (23, 'spar', 'TOALETNI PAPIR 10 kom', 'HRANA', 0.99),
                (24, 'spar', 'NAPITAK BARISTA ZOB 1 L', 'PIĆE', 3.60),
                (25, 'spar', 'ZOBENI NAPITAK XXL 1 L', 'PIĆE', 1.49),
                (26, 'spar', 'ZOBENI NAPITAK 250 ml', 'PIĆE', 0.69),
                (27, 'spar', 'ZOBENI NAPITAK ČOKOLADA 1 L', 'PIĆE', 0.90),
                (28, 'spar', 'Riža dugo zrno 1 kg', 'HRANA', 1.79),
                (29, 'spar', 'ČOKOLADA MIKADO RIŽA 75 g', 'HRANA', 0.8),
                (30, 'spar', 'Riža na mlijeku 150 g', 'HRANA', 0.69),
                (31, 'spar', 'Naranča 1 kg', 'HRANA', 2.19),
                (32, 'spar', 'FRUC PIĆE NARANČA 1 L', 'PIĆE', 0.89),
                (33, 'spar', 'MIRISNA SVIJEĆA NARANČA 1 KOM', NULL, 0.79),
                (34, 'spar', 'MLIJEKO Z BREGOV 1 L', 'HRANA', 1.10),
                (35, 'spar', 'MLIJEKO 2,8% 1 L', 'HRANA', 1.15),
                (36, 'spar', 'SAPUN MLIJEKO 250 ML', 'KOZMETIKA', 0.50),
                (37, 'spar', 'MLIJEKO ČOK. 250 ML', 'HRANA', 0.49),
                (38, 'spar', 'KAVALIR 350 G', 'HRANA', 0.50),
                (39, 'spar', 'KAVA KLASIK NEPOZNATA KOLIČINA', 'HRANA', 0.11),
                (40, 'spar', 'LEDENA LIMUNADA 250 ml', 'PIĆE', 0.10),
                (41, 'spar', 'ČOK. MIKADO S RIŽOM 300 g', 'HRANA', 1),
                (42, 'spar', 'VLAŽANI TOALETNI PAPIR 10/1', 'KOZMETIKA', 0.7),
                (43, 'spar', 'KAVA KAPS CAFFE LATTE 160 G PERFETTO DG', 'HRANA', 0.5),
                (44, 'spar', 'RIŽA BASMATI 1 kg', 'HRANA', 2.49),
                (45, 'spar', 'RIŽA DUGOZRNATA 1 kg', 'HRANA', 1.49),
                (46, 'spar', 'RIŽA INTEGRALNA 500 g', 'HRANA', 1.69),
                (47, 'spar', 'RIŽA OKRUGLOG ZRNA 800 g', 'HRANA', 2.49),
                (48, 'spar', 'NARANČA BIO 1 kg', 'HRANA', 3.19),
                (49, 'spar', 'NARANČA 2 kg', 'HRANA', 3.79),
                (50, 'spar', 'NARANČA CRVENA 1 kg', 'HRANA', 2.79),
                (51, 'spar', 'NARANČA TAROCCO 1 kg', 'HRANA', 2.99),
                (52, 'spar', 'TRAJNO MLIJEKO 1 L', 'HRANA', 1.30),
                (53, 'spar', 'SVJEŽE MLIJEKO 1 L', 'HRANA', 1.40),
                (54, 'spar', 'MLIJEKO BEZ LAKTOZE 1 L', 'HRANA', 1.50);

            INSERT INTO products(ean)
            SELECT DISTINCT '88000000000' || lpad(id::text, 2, '0')
            FROM fixture ORDER BY 1;
            INSERT INTO chain_products(chain_id, product_id, code, name, category)
            SELECT c.id, p.id, f.id::text, f.name, f.category
            FROM fixture f
            JOIN products p ON p.ean = '88000000000' || lpad(f.id::text, 2, '0')
            JOIN chains c ON c.code = f.chain;
            INSERT INTO prices(chain_product_id, store_id, price_date, regular_price)
            SELECT cp.id, s.id, DATE '2026-12-11', f.price
            FROM fixture f JOIN chains c ON c.code = f.chain
            JOIN chain_products cp ON cp.code = f.id::text AND cp.chain_id = c.id
            JOIN stores s ON s.chain_id = c.id;
            GRANT USAGE ON SCHEMA public, cjena TO {role};
            GRANT SELECT ON ALL TABLES IN SCHEMA public, cjena TO {role};
            """.format(role=provision.role),
            database=provision.database,
        )
        yield provision.dsn
    finally:
        deprovision(provision)


@pytest.fixture
def api(category_db, monkeypatch):
    monkeypatch.setenv("SEARCH_CATEGORY_INTENT", "1")
    monkeypatch.setattr(v2, "settings", Settings())
    db = ReadOnlyDatabase(category_db, min_size=1, max_size=1)

    @asynccontextmanager
    async def lifespan(app):
        await db.connect()
        try:
            yield
        finally:
            await db.close()

    monkeypatch.setattr(v2, "_v2db", lambda: db)
    monkeypatch.setattr(v2, "_limiter", SlidingWindowRateLimiter(1000))
    app = FastAPI(lifespan=lifespan)
    app.include_router(v2.router, prefix="/v2")
    with TestClient(app) as client:
        yield client


def search(api, query, *, town="djakovo", **params):
    params = {"q": query, "date": "2026-12-11", **params}
    if town is not None:
        params["town"] = town
    response = api.get("/v2/search/", params=params)
    assert response.status_code == 200, response.text
    body = response.json()
    assert not body.get("degraded"), body
    return response


def ids(response):
    return [int(p["ean"][-2:]) for p in response.json()["products"]]


def test_coffee_intent_filters_owner_noise_before_limit(api):
    response = search(api, "KÁVA", limit=24)
    result = ids(response)
    assert set(result) == {*range(5, 15), 39, 43}
    assert len(result[:10]) == 10
    large = next(p for p in response.json()["products"] if p["ean"].endswith("6"))
    assert [offer["chain"] for offer in large["chains"]] == ["spar"]
    assert large["chains"][0]["min_price"] == 6.99


@pytest.mark.parametrize("town", ["djakovo", None])
def test_category_unit_price_breaks_name_ties_before_response_limit(api, town):
    assert ids(search(api, "kava", town=town, limit=1)) == [6]
    oats = search(api, "zobeni napitak", town=town, limit=1).json()["products"][0]
    assert oats["name"] == "ZOBENI NAPITAK XXL 1 L"
    offer = oats["chains"][0]
    assert offer["canonical_pack"]["unit_base"] == "l"
    assert offer["unit_price_min"] == 1.49


def test_skyr_variant_and_plain_fallback(api):
    exact = search(api, "skyr borovnica", limit=1)
    assert ids(exact) == [19]
    assert "match" not in exact.json()
    fallback = search(api, "skyr borovnica", chains="spar")
    assert ids(fallback) == [18]
    assert fallback.json()["match"] == "fuzzy"


@pytest.mark.parametrize(
    ("query", "expected"),
    [
        ("toaletni papir", {22}),
        ("vlažni toaletni papir", {21, 42}),
        ("riža", {28, 44, 45, 46, 47}),
        ("naranča", {31, 48, 49, 50, 51}),
        ("mlijeko", {34, 35, 52, 53, 54}),
        ("kava to go", {3}),
        ("sprej kava", {2}),
    ],
)
def test_intent_filters_and_explicit_variant_exceptions(api, query, expected):
    assert set(ids(search(api, query, limit=24, chains="spar"))) == expected


def test_basket_still_chooses_dry_rolls_when_wet_wipes_are_cheaper(api):
    response = api.post(
        "/v2/basket/lines",
        json={"town": "djakovo", "lines": [{"query": "toaletni papir", "amount": 1}]},
    )
    assert response.status_code == 200, response.text
    selections = {
        line["chosen"]["ean"]
        for store in response.json()["stores"]
        for line in store["lines"]
        if line["chosen"] is not None
    }
    assert selections == {"8800000000023"}


_GOLDEN_QUERIES = (
    "kava",
    "KÁVA",
    "kava to go",
    "sprej kava",
    "skyr borovnica",
    "skyr",
    "toaletni papir",
    "vlažni toaletni papir",
    "zobeni napitak",
    "zobeno mlijeko",
    "riža",
    "naranča",
    "mlijeko",
    "mlijeka",
    "barcaffe",
    "borovnica",
    "juha",
    "papir",
    "sonax",
    "jogurt",
)


def test_flag_off_matches_pre_change_response_bytes(api, monkeypatch):
    monkeypatch.setenv("SEARCH_CATEGORY_INTENT", "0")
    monkeypatch.setattr(v2, "settings", Settings())
    digest = sha256()
    for query in _GOLDEN_QUERIES:
        digest.update(search(api, query, limit=24).content)
    # Captured from f8d96ac against the same seed and request parameters.
    assert digest.hexdigest() == (
        "d906038bfe41cfcefbd2213934463a05ce4da3ee7146cf96be680af3a312fce3"
    )


def test_unmapped_query_keeps_legacy_response_with_flag_on(api, monkeypatch):
    enabled = search(api, "borovnica").content
    monkeypatch.delenv("SEARCH_CATEGORY_INTENT")
    settings = Settings()
    assert not settings.search_category_intent
    monkeypatch.setattr(v2, "settings", settings)
    assert search(api, "borovnica").content == enabled
