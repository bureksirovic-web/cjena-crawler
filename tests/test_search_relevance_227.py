"""Issue #227 relevance regressions through the v2 route and PostgreSQL.

piletina must not rank cat/pet food, toaletni papir must not rank wet
wipes or holders, and kečap must not rank snack-flavour crisps.
"""

from contextlib import asynccontextmanager

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from service.db.ro import ReadOnlyDatabase
from service.ratelimit import SlidingWindowRateLimiter
from service.routers import v2
from service.search_relevance import staple_name_patterns
from tests._db_provision import _pg, deprovision, provision_scratch

# (name, category, price): one true staple per query plus the junk classes
# reported in #227. Junk prices are deliberately lower so a plain price
# ordering would still promote them.
_FIXTURES = [
    # piletina: true staples vs pet food and snack flavours
    ("SVJEŽA PILETINA 1 kg", "Meso", 5.0),
    ("SVJEŽE PILETINE 800 G CONTINENT", "Meso", 6.0),
    ("PILETINA BIJELA 1 kg", "Meso", 5.5),
    ("HRANA ZA MAČKE PILETINA 85 g SHEBA", None, 0.5),
    ("HRANA ZA MAČKE PILETINA 100 g WISE CAT", None, 0.5),
    ("SUHA HRANA ZA MAČKE PILETINA 1 kg LOKI", None, 1.0),
    ("HRANA ZA PSE PILETINA 3 kg DARLING", None, 1.0),
    ("ČIPS BONITAS PILETINA 30g", None, 0.4),
    ("FELIX MM JUHA PILETINA", None, 0.6),
    ("HOBBY CAT PAŠTETA 100 g PILETINA", None, 0.7),
    # kečap: true ketchup vs snack-flavour crisps
    ("KEČAP 450ML DEVELEY", "Namirnice", 1.5),
    ("KEČAP 15 g SENNA", "Namirnice", 0.5),
    ("KEČAP BLAGI 1,3 KG SENNA", "Namirnice", 1.2),
    ("FLIPS CLIPSY SIR/KECAP/ORIGANO 150 g", None, 0.8),
    ("GRICKALICE DINI KEČAP 30G MARBO", None, 0.7),
    ("CLIPSY DINI FLIPS KEČAP 30 G MARBO", None, 0.7),
    ("DINOS FLIPS KEČAP 25G", None, 0.6),
    # toaletni papir: dry paper vs wet wipes, holders and soap
    ("TOALETNI PAPIR 3-SLOJNA 10x180 LIS", "Toaletne potrepštine", 3.0),
    ("VIOLETA TOALETNI PAPIR 3SL", "Toaletne potrepštine", 2.5),
    ("FLORALYS TOALETNI PAPIR 3SL", "Toaletne potrepštine", 4.0),
    ("VLAŽNI TOALETNI PAPIR 60 kom CEBA", "Toaletne potrepštine", 2.0),
    ("TOALETNI PAPIR VLAŽNI 60kom", "Toaletne potrepštine", 2.0),
    ("VLAŽNE MARAMICE TOALETNI PAPIR 56 kom", "Toaletne potrepštine", 2.0),
    ("DRŽAČ TOALETNOG PAPIRA", "Pribor", 5.0),
    ("SAPUN TOALETNI 100 g", "Kozmetika", 1.0),
]

_JUNK = {
    "piletina": {
        "HRANA ZA MAČKE PILETINA 85 g SHEBA",
        "HRANA ZA MAČKE PILETINA 100 g WISE CAT",
        "SUHA HRANA ZA MAČKE PILETINA 1 kg LOKI",
        "HRANA ZA PSE PILETINA 3 kg DARLING",
        "ČIPS BONITAS PILETINA 30g",
        "FELIX MM JUHA PILETINA",
        "HOBBY CAT PAŠTETA 100 g PILETINA",
    },
    "kečap": {
        "FLIPS CLIPSY SIR/KECAP/ORIGANO 150 g",
        "GRICKALICE DINI KEČAP 30G MARBO",
        "CLIPSY DINI FLIPS KEČAP 30 G MARBO",
        "DINOS FLIPS KEČAP 25G",
    },
    "toaletni papir": {
        "VLAŽNI TOALETNI PAPIR 60 kom CEBA",
        "TOALETNI PAPIR VLAŽNI 60kom",
        "VLAŽNE MARAMICE TOALETNI PAPIR 56 kom",
        "DRŽAČ TOALETNOG PAPIRA",
        "SAPUN TOALETNI 100 g",
    },
}
_TRUE_TOP1 = {
    "piletina": {
        "SVJEŽA PILETINA 1 kg",
        "SVJEŽE PILETINE 800 G CONTINENT",
        "PILETINA BIJELA 1 kg",
    },
    "kečap": {"KEČAP 450ML DEVELEY", "KEČAP 15 g SENNA", "KEČAP BLAGI 1,3 KG SENNA"},
    "toaletni papir": {
        "TOALETNI PAPIR 3-SLOJNA 10x180 LIS",
        "VIOLETA TOALETNI PAPIR 3SL",
        "FLORALYS TOALETNI PAPIR 3SL",
    },
}


@pytest.fixture(scope="module")
def relevance_db():
    provision = provision_scratch(with_schema=True)
    try:
        from pathlib import Path

        schema_sql = Path(__file__).parents[1] / "service/db/cjena_schema.sql"
        _pg(schema_sql.read_text(), database=provision.database)
        values = ", ".join(
            f"({idx}, '{name}', "
            + (f"'{category}'" if category else "NULL")
            + f", {price})"
            for idx, (name, category, price) in enumerate(_FIXTURES, 1)
        )
        _pg(
            f"""
            INSERT INTO cjena.towns(slug, name) VALUES ('djakovo', 'Đakovo');
            INSERT INTO chains(code) VALUES ('spar');
            INSERT INTO stores(chain_id, code) SELECT id, 'DJAKOVO' FROM chains;
            INSERT INTO cjena.store_town
                (store_key, chain_code, store_code, town_slug, method, confidence)
            VALUES ('spar:DJAKOVO', 'spar', 'DJAKOVO', 'djakovo', 'manual', 1);
            CREATE TEMP TABLE fixture(code int, name text, category text, price numeric);
            INSERT INTO fixture VALUES {values};
            INSERT INTO products(ean) SELECT lpad(code::text, 13, '8') FROM fixture;
            INSERT INTO chain_products(chain_id, product_id, code, name, category)
            SELECT c.id, p.id, f.code::text, f.name, f.category
            FROM fixture f
            JOIN products p ON p.ean = lpad(f.code::text, 13, '8')
            CROSS JOIN chains c;
            INSERT INTO prices(chain_product_id, store_id, price_date, regular_price)
            SELECT cp.id, s.id, DATE '2026-12-06', f.price
            FROM fixture f JOIN chain_products cp ON cp.code = f.code::text
            CROSS JOIN stores s;
            GRANT USAGE ON SCHEMA public, cjena TO {provision.role};
            GRANT SELECT ON ALL TABLES IN SCHEMA public, cjena TO {provision.role};
            """,
            database=provision.database,
        )
        yield provision.dsn
    finally:
        deprovision(provision)


@pytest.fixture
def api(relevance_db, monkeypatch):
    db = ReadOnlyDatabase(relevance_db, min_size=1, max_size=1)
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
    app.include_router(v2.router)
    with TestClient(app) as client:
        yield client


def _search(api, query, **params):
    response = api.get(
        "/search/",
        params={"q": query, "town": "djakovo", "date": "2026-12-06", **params},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert "degraded" not in body
    return body


@pytest.mark.parametrize("query", list(_TRUE_TOP1))
def test_227_true_staple_outranks_junk(api, query):
    names = [row["name"] for row in _search(api, query, limit=5)["products"]]
    assert names[0] in _TRUE_TOP1[query], names
    assert not _JUNK[query] & set(names[:3]), names


@pytest.mark.parametrize(
    ("query", "expected"),
    [
        ("piletina", "piletina"),
        ("piletine", "piletina"),
        ("piletinu", "piletina"),
        ("kečap", "kecap"),
        ("kecapa", "kecap"),
        ("toaletni papir", "toaletni papir"),
    ],
)
def test_227_staple_patterns_exist_for_new_keys(query, expected):
    patterns = staple_name_patterns(query)
    assert patterns is not None, query
    composite, _qualifier = patterns
    assert composite


def test_227_ketchup_inflections_join_the_staple_group():
    from service.search_relevance import word_patterns

    assert len(word_patterns("kečap")) == 1
    assert r"\mkecap\M" in word_patterns("kečap")[0]
    assert r"\mkecapa\M" in word_patterns("kecapa")[0]
