"""Town availability and lexical/fuzzy precedence through the public v2 routes."""

from contextlib import asynccontextmanager
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from service import basket_lines
from service.db.ro import ReadOnlyDatabase
from service.ratelimit import SlidingWindowRateLimiter
from service.routers import v2
from tests._db_provision import (
    _pg,
    deprovision,
    load_current_store_prices,
    provision_scratch,
)

DATE = "2026-12-06"

_SEED = """
INSERT INTO cjena.towns(slug, name)
VALUES ('drenje-2', 'Drenje'), ('djakovo', 'Đakovo'), ('varazdin', 'Varaždin');

INSERT INTO chains(code) VALUES ('boso');
INSERT INTO stores(chain_id, code)
SELECT chains.id, s.code FROM chains CROSS JOIN (VALUES ('DRENJE'), ('DJAKOVO')) AS s(code);

INSERT INTO cjena.store_town
    (store_key, chain_code, store_code, town_slug, method, confidence)
VALUES ('boso:DRENJE', 'boso', 'DRENJE', 'drenje-2', 'manual', 1),
       ('boso:DJAKOVO', 'boso', 'DJAKOVO', 'djakovo', 'manual', 1);

INSERT INTO products(ean)
SELECT '171172' || lpad(i::text, 7, '0') FROM generate_series(1, 25) AS i;

INSERT INTO chain_products(chain_id, product_id, code, name)
SELECT c.id, p.id, n.code::text, n.name
FROM (VALUES
    (1, 1, 'MLIJE DUKAT 1 l TRAJ.2,8% PET'),
    (2, 2, 'MLIJEKO'),
    (3, 3, 'MLIJEKO PUNOMASNO 1 l'),
    (4, 4, 'KRUH'),
    (5, 5, 'KRUH BIJELI 500 g'),
    (6, 6, 'KRUH 500 g'),
    (7, 7, 'KRUH 1 kg'),
    (8, 8, 'JAJA 10 KOM'),
    (9, 9, 'RAJČICA'),
    (10, 10, 'RAJČICA CHERRY 250 g'),
    (11, 11, 'RAJČICA MINI ROMA 250 g'),
    (12, 12, 'CHERRY RAJČICE 400 g'),
    (13, 13, 'RAJČICA GRAPPOLO 500 g'),
    (14, 14, 'RAJČICA ŠLJIVA 500 g'),
    (15, 15, 'RAJČICA BEEF'),
    (16, 16, 'RAJČICE NA GRANI'),
    (17, 17, 'SJECKANA RAJČICA'),
    (18, 18, 'PASIRANA RAJČICA'),
    (19, 19, 'UMAK OD RAJČICE'),
    (20, 20, 'DALMATINSKA PANCETA CCA 350G'),
    (21, 21, 'KIKIRIKI MASLAC KREMA 310 g'),
    (22, 22, 'MASLAC OD KIKIRIKIJA 350 g'),
    (23, 23, 'VARAŽDINSKI KLIPIĆ'),
    (24, 2, 'KIFLA 100 g'),
    (25, 25, 'KREMASTI GEL ZA TUŠ. MED&MLJEKO')
) AS n(code, product, name)
JOIN products p ON p.ean = '171172' || lpad(n.product::text, 7, '0')
CROSS JOIN chains c;

INSERT INTO prices(chain_product_id, store_id, price_date, regular_price, available)
SELECT cp.id, s.id, pr.day::date, pr.cost, pr.active
FROM (VALUES
    (1, 'DRENJE', '2026-12-06', 0.89, true),
    (2, 'DJAKOVO', '2026-12-06', 1.10, true),
    (3, 'DJAKOVO', '2026-12-06', 1.20, true),
    (4, 'DJAKOVO', '2026-12-06', 0.70, true),
    (5, 'DRENJE', '2026-12-06', 1.30, true),
    (6, 'DRENJE', '2026-12-05', 0.50, true),
    (6, 'DRENJE', '2026-12-06', 0.50, false),
    (7, 'DRENJE', '2099-12-07', 0.60, true),
    (8, 'DRENJE', '2026-12-06', 2.00, true),
    (24, 'DRENJE', '2026-12-06', 0.25, true),
    (25, 'DJAKOVO', '2026-12-06', 0.90, true)
) AS pr(code, store, day, cost, active)
JOIN chain_products cp ON cp.code = pr.code::text
JOIN stores s ON s.code = pr.store
UNION ALL
SELECT cp.id, s.id, DATE '2026-12-06',
       CASE WHEN cp.code::int BETWEEN 17 AND 19 THEN 0.10 ELSE 1.50 END, true
FROM chain_products cp CROSS JOIN stores s
WHERE s.code = 'DJAKOVO' AND cp.code::int BETWEEN 9 AND 23;
"""


@pytest.fixture(scope="module")
def search_db():
    provision = provision_scratch(with_schema=True)
    try:
        schema = Path(__file__).parents[1] / "service/db/cjena_schema.sql"
        _pg(schema.read_text(), database=provision.database)
        load_current_store_prices(provision.database)
        _pg(_SEED, database=provision.database)
        _pg(
            f"GRANT USAGE ON SCHEMA public, cjena TO {provision.role};"
            f"GRANT SELECT ON ALL TABLES IN SCHEMA public, cjena TO {provision.role}",
            database=provision.database,
        )
        yield provision.dsn
    finally:
        deprovision(provision)


@pytest.fixture
def api(search_db, monkeypatch):
    db = ReadOnlyDatabase(search_db, min_size=1, max_size=1)
    monkeypatch.setattr(v2, "_v2db", lambda: db)
    monkeypatch.setattr(v2, "_limiter", SlidingWindowRateLimiter(1000))

    @asynccontextmanager
    async def lifespan(_app):
        await db.connect()
        try:
            yield
        finally:
            await db.close()

    app = FastAPI(lifespan=lifespan)
    app.include_router(v2.router, prefix="/v2")
    with TestClient(app) as client:
        yield client


def _search(api, q, town="drenje-2", **params):
    response = api.get(
        "/v2/search/", params={"q": q, "date": DATE, "town": town, **params}
    )
    assert response.status_code == 200, response.text
    return response.json()


def test_171_one_store_milk_candidate_precedes_limit(api):
    body = _search(api, "mlijeko", limit=1)
    (milk,) = body["products"]
    assert milk["name"] == "MLIJE DUKAT 1 l TRAJ.2,8% PET"
    assert milk["chains"][0]["min_price"] == 0.89
    assert body["store_source"] == "store_town"
    assert "match" not in body
    assert _search(api, "mlijeko", chains="lidl")["products"] == []


def test_171_same_listing_store_date_and_latest_availability(api):
    # A same-EAN listing in town with another name cannot make an out-of-town
    # name eligible. The default scope also excludes future and delisted rows.
    assert len(_search(api, "mlijeko")["products"]) == 1
    assert [p["name"] for p in _search(api, "kruh")["products"]] == [
        "KRUH BIJELI 500 g"
    ]
    assert [p["name"] for p in _search(api, "kruh", date="2026-12-05")["products"]] == [
        "KRUH 500 g"
    ]
    assert len(_search(api, "kruh", include_unavailable=True)["products"]) == 2
    assert _search(api, "jaja")["products"][0]["chains"][0]["min_price"] == 2.0


@pytest.mark.parametrize("q", ["rajčica", "rajčice"])
def test_171_fresh_tomatoes_win_candidate_limit_and_price_sort(api, q):
    body = _search(api, q, town="djakovo", limit=8)
    assert len(body["products"]) == 8
    assert all(p["chains"][0]["min_price"] == 1.50 for p in body["products"])
    body = _search(api, q, town="djakovo")
    assert [p["chains"][0]["min_price"] for p in body["products"]] == [1.50] * 8 + [
        0.10
    ] * 3


def test_171_basket_line_checks_store_price_before_retailer_cap(api, monkeypatch):
    monkeypatch.setattr(basket_lines, "MAX_LINE_MATCHES", 1)
    response = api.post(
        "/v2/basket-lines/?town=drenje-2",
        json={"lines": [{"query": "kruh", "amount": 1, "unit": "kg"}]},
    )
    assert response.status_code == 200, response.text
    [ranked] = response.json()["ranking"]
    assert ranked["total"] == 2.60  # two 500 g packs for a 1 kg line


def test_172_fuzzy_fallback_rejects_pancetta_and_flags_milk_typo(api):
    assert _search(api, "paracetamol", town="djakovo")["products"] == []
    body = _search(api, "mljeko", town="djakovo")
    assert body["match"] == "fuzzy"
    assert any(p["name"] == "MLIJEKO PUNOMASNO 1 l" for p in body["products"])
    assert _search(api, "mljeko", town="djakovo", fuzzy=False)["products"] == []


def test_172_lexical_matches_suppress_fuzzy_and_keep_reordered_names(api):
    peanut_butter = _search(api, "kikiriki maslac", town="djakovo")
    assert "match" not in peanut_butter
    assert {p["name"] for p in peanut_butter["products"]} == {
        "KIKIRIKI MASLAC KREMA 310 g",
        "MASLAC OD KIKIRIKIJA 350 g",
    }
    accented = _search(api, "varazdin", town="djakovo")
    assert "match" not in accented
    assert [p["name"] for p in accented["products"]] == ["VARAŽDINSKI KLIPIĆ"]
