"""Issue #889 relevance regressions through the v2 route and PostgreSQL."""

import re
import runpy
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from service.db.ro import ReadOnlyDatabase
from service.listing_queries import listing_rules
from service.search_relevance import (
    PARACETAMOL_PATTERN,
    PEANUT_BUTTER,
    needs_medicine_fuzzy_filter,
    word_patterns,
)
from service.ratelimit import SlidingWindowRateLimiter
from service.routers import v2
from tests._db_provision import (
    _pg,
    deprovision,
    load_current_store_prices,
    provision_scratch,
)

_STAPLES = [
    ("mlijeko", "PUNOMASNO MLIJEKO 1 L", "ČOKSA ČOK MLIJEKO", "Mlijeko"),
    ("kruh", "KRUHA BIJELOG 500 G", "NOŽ ZA KRUH", "Pekara"),
    ("jaja", "SVJEŽE JAJE 10 KOM", "BOJA ZA JAJA", "Perad"),
    ("šećer", "BIJELI ŠEĆER 1 KG", "ŠEĆERNA VUNA", "Namirnice"),
    ("brašno", "PŠENIČNOG BRAŠNA 1 KG", "BRAŠNOMAT", "Namirnice"),
    ("ulje", "SUNCOKRETOVO ULJE 1 L", "FILTER ZA ULJE", "Namirnice"),
    ("rajčica", "SVJEŽE RAJČICE 500 G", "PASIRANA RAJČICA", "Povrće"),
    ("banane", "BANANA 1 KG", "BANANELLA BOMBONI", "Voće"),
    ("piletina", "SVJEŽE PILETINE 500 G", "PILETINAMIX", "Meso"),
    ("kava", "MLJEVENA KAVA 250 G", "KAVALIR ČOKOLADA", "Napitci"),
]
_BUTTERS = [
    "KIKIR.MASL.CREA.350g",
    "Maslac kiki.hr.280 g",
    "1000G NUTRI KIKIRI MASLAC GLAT",
    "MASLAC OD KIKIRIKIJA 350 G",
    "NAMAZ KIKRIKI KREMASTI ST. 310 G NUTZ",
]


@pytest.fixture(scope="module")
def relevance_db():
    provision = provision_scratch(with_schema=True)
    try:
        schema = Path(__file__).parents[1] / "service/db/cjena_schema.sql"
        _pg(schema.read_text(), database=provision.database)
        load_current_store_prices(provision.database)
        # Prices are float: the production contract stores them as
        # numeric(10,2) and the v2 router exposes them as float (_f).
        rows: list[tuple[str, str | None, float]] = [
            (name, category, price)
            for _, good, bad, category in _STAPLES
            for name, category, price in [(good, category, 2.0), (bad, None, 1.0)]
        ]
        rows += [(name, "Namazi", idx + 2.0) for idx, name in enumerate(_BUTTERS)]
        rows += [
            ("95G JAFFA BUTTONS KIKIRIKI MASL", "Slatkiši", 1.0),
            ("KEKS BUTTONS PEANUT BUTTER JAFFA", "Slatkiši", 1.0),
            ("M&M KIKIRIKI MASLAC", "Slatkiši", 1.0),
            ("PANCETA DALMATINSKA", "Meso", 1.0),
            ("PARACETAMOLSKI ORGANIZATOR", "Pribor", 1.0),
            ("PRCT.PHARMAS 20X500MG", "Lijekovi", 3.0),
            ("LOSION ZA TIJELO MLIJEKO", "Kozmetika", 1.0),
            ("ROBUSTA MLJEVENA 250 G", "Kava", 1.0),
            ("KOKOSOVO MLIJEKO 1 L", "Biljni napitci", 1.0),
            ("LOSION ZA TIJELO MLIJEKO 1 L", "Kozmetika", 1.0),
            ("MLIJEKO ZA DJECU", "Mlijeko", 2.5),
            ("FRANCK FILTER KAVA", "Kava", 2.5),
            ("FILTER ZA KAVU", "Kava", 1.0),
            ("ULJE ZA PRZENJE", "Namirnice", 2.5),
            ("MASLINOVO ULJE", "Namirnice", 3.0),
            ("PARACETAMOL500 TBL", "Lijekovi", 2.0),
            ("DES.MLIJ. MLIJEKO 28 G", "Mlijeko", 0.3),
            ("COKOLADNO MLIJEKO 200 ML", "Mlijeko", 0.4),
            ("TORTA KAVA 100 G", "Kava", 0.4),
            ("KAVA INSTANT 3 U 1 16 G", "Kava", 0.2),
            ("LIKERSKI NAPITAK OD KAVE 200 ML", "Kava", 0.3),
            ("TUNA U SUNCOKRETOVOM ULJU 100 G", "Ulje", 0.5),
            ("MIRISNO ULJE 10 ML", "Ulje", 0.6),
            ("MASLAC 250 G", "Namirnice", 10.0),
            ("MAJONEZA OD JAJA 165 G", "Majoneza", 0.1),
            ("ČOKOLADNA JAJA 120 G", "Slatkiši", 0.2),
            ("165G ZVIJEZDA MAJO DELIK TUBA", "Jaja", 0.3),
            ("TIJESTO ŠURLICE SVJ JAJA 400 G", "Tjestenina", 0.4),
            ("REZAČ JAJA", "Pribor", 0.5),
        ]
        values = ", ".join(
            f"({idx}, '{name}', "
            + (f"'{category}'" if category else "NULL")
            + f", {price})"
            for idx, (name, category, price) in enumerate(rows, 1)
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
            UPDATE prices p SET price_date = DATE '2026-12-07'
            FROM chain_products cp
            WHERE cp.id = p.chain_product_id
              AND (cp.name LIKE '%JAJA%' AND p.regular_price < 1
                   OR cp.name = '165G ZVIJEZDA MAJO DELIK TUBA');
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
    assert all("_search_tier" not in row for row in body["products"])
    return body


@pytest.mark.parametrize(
    ("query", "expected"), [(q, good) for q, good, _, _ in _STAPLES]
)
def test_889_staple_relevance_precedes_price_and_limit(api, query, expected):
    assert _search(api, query, limit=1)["products"][0]["name"] == expected
    assert _search(api, query)["products"][0]["name"] == expected


# Luna PR #218: inflected query forms must normalize to their full
# inflection group, so e.g. "mlijeka" returns milk, not nothing.
_INFLECTED_STAPLES = [
    ("mlijeka", "PUNOMASNO MLIJEKO 1 L"),
    ("mlijeku", "PUNOMASNO MLIJEKO 1 L"),
    ("mlijekom", "PUNOMASNO MLIJEKO 1 L"),
    ("kruha", "KRUHA BIJELOG 500 G"),
    ("kruhu", "KRUHA BIJELOG 500 G"),
    ("kruhom", "KRUHA BIJELOG 500 G"),
    ("jaja", "SVJEŽE JAJE 10 KOM"),
    ("jajetu", "SVJEŽE JAJE 10 KOM"),
    ("jajima", "SVJEŽE JAJE 10 KOM"),
    ("secera", "BIJELI ŠEĆER 1 KG"),
    ("brasna", "PŠENIČNOG BRAŠNA 1 KG"),
    ("bananu", "BANANA 1 KG"),
]


@pytest.mark.parametrize(("query", "expected"), _INFLECTED_STAPLES)
def test_889_inflected_forms_match_base_form_products(api, query, expected):
    assert _search(api, query, limit=1)["products"][0]["name"] == expected


def test_889_word_patterns_normalize_every_form_to_its_group():
    for query, base in [("mlijeka", "mlijeko"), ("kruha", "kruh"), ("jaja", "jaje")]:
        patterns = word_patterns(query)
        assert len(patterns) == 1
        assert rf"\m{base}\M" in patterns[0], query
        # The query form itself stays in the alternation as well.
        assert rf"\m{query}\M" in patterns[0], query


def test_889_paracetamol_keeps_medicine_and_rejects_food_and_substrings(api):
    body = _search(api, "paracetamol")
    assert {row["name"] for row in body["products"]} == {
        "PARACETAMOL500 TBL",
        "PRCT.PHARMAS 20X500MG",
    }
    assert "match" not in body


def test_889_milk_cosmetics_are_excluded_and_typos_still_get_suggestions(api):
    milk = _search(api, "mlijeko")
    assert [row["name"] for row in milk["products"][:2]] == [
        "PUNOMASNO MLIJEKO 1 L",
        "MLIJEKO ZA DJECU",
    ]
    assert all("LOSION" not in row["name"] for row in milk["products"])
    typo = _search(api, "mljeko")
    assert typo["match"] == "fuzzy"
    assert typo["products"][0]["name"] == "PUNOMASNO MLIJEKO 1 L"


def test_889_peanut_butter_precedes_cheaper_candy(api):
    assert [
        row["name"] for row in _search(api, "kikiriki maslac")["products"][:5]
    ] == _BUTTERS
    capped = _search(api, "kikiriki maslac", limit=5)
    assert {row["name"] for row in capped["products"]} == set(_BUTTERS)


def test_889_category_only_match_and_nonsense_query(api):
    assert "ROBUSTA MLJEVENA 250 G" in {
        row["name"] for row in _search(api, "kava")["products"]
    }
    assert _search(api, "qqqxyz")["products"] == []


@pytest.mark.parametrize("query", ["mlijeka", "mlijeku", "mlij", "mlijeko 1 l"])
def test_milk_listing_rules_cover_variants(query):
    rules = listing_rules(query)
    assert rules.accepts("PUNOMASNO MLIJEKO 1 L", "Mlijeko")
    assert not rules.accepts("KOKOSOVO MLIJEKO", "Napitci")
    assert not rules.accepts("LOSION ZA TIJELO MLIJEKO", None)
    assert not rules.accepts("MLIJEKO", "Kozmetika")
    assert listing_rules("kokosovo mlijeka").accepts("KOKOSOV NAPITAK", None)


@pytest.mark.parametrize("query", ["mlijeka", "mlijeku", "mlij", "mlijeko 1 l"])
def test_milk_variants_keep_dairy_intent_in_route(api, query):
    names = [row["name"] for row in _search(api, query)["products"]]
    assert names[0] == "PUNOMASNO MLIJEKO 1 L"
    assert all(
        word not in name for name in names for word in ("KOKOSOVO", "LOSION", "ČOKSA")
    )


@pytest.mark.parametrize(
    ("query", "staple", "accessory"),
    [
        ("kava", "FRANCK FILTER KAVA", "FILTER ZA KAVU"),
        ("mlijeko", "MLIJEKO ZA DJECU", "VRČ ZA MLIJEKO"),
        ("ulje", "ULJE ZA PRZENJE", "FILTER ZA ULJE"),
    ],
)
def test_staple_names_with_markers_keep_rank(query, staple, accessory):
    assert not v2._payload_accessory_demoted({"name": staple}, query)
    assert v2._payload_accessory_demoted({"name": accessory}, query)


def test_staples_with_markers_outrank_lower_tiers(api):
    assert "FRANCK FILTER KAVA" in {
        row["name"] for row in _search(api, "kava", limit=2)["products"]
    }
    oil = [row["name"] for row in _search(api, "ulje")["products"]]
    assert oil.index("ULJE ZA PRZENJE") < oil.index("MASLINOVO ULJE")


def test_paracetamol_pattern_guards_fuzzy_and_attached_doses():
    pattern = PARACETAMOL_PATTERN.replace(r"\m", r"\b").replace(r"\M", r"\b")
    assert re.search(pattern, "paracetamol500 tbl")
    assert not re.search(pattern, "paracetamolski organizator")
    assert not re.search(pattern, "metaparacetamol")
    assert needs_medicine_fuzzy_filter("paracetamo")
    assert not needs_medicine_fuzzy_filter("panceta")


def test_paracetamol_typo_suggests_only_medicine(api):
    body = _search(api, "paracetamo")
    assert body["match"] == "fuzzy"
    assert [row["name"] for row in body["products"]] == ["PARACETAMOL500 TBL"]


def test_butter_abbreviation_is_phrase_only():
    assert r"masl\." not in word_patterns("maslac")[0]
    assert r"masl\." in PEANUT_BUTTER


def test_plain_butter_outranks_peanut_spreads(api):
    assert _search(api, "maslac", limit=1)["products"][0]["name"] == "MASLAC 250 G"


def test_missing_abbreviation_tsv_is_optional(monkeypatch, caplog):
    original_open = Path.open

    def missing_tsv(path, *args, **kwargs):
        if path.name == "abbrev_hr.tsv":
            raise FileNotFoundError(path)
        return original_open(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", missing_tsv)
    module_path = Path(__file__).parents[1] / "service" / "search_relevance.py"
    search = runpy.run_path(str(module_path))
    assert search["_ABBREVIATIONS"] == {}
    assert search["word_patterns"]("maslac") == word_patterns("maslac")
    assert "Search abbreviations unavailable" in caplog.text


@pytest.mark.parametrize(
    ("query", "expected"),
    [
        ("kava", {"MLJEVENA KAVA 250 G", "FRANCK FILTER KAVA"}),
        ("mlijeko", {"PUNOMASNO MLIJEKO 1 L", "MLIJEKO ZA DJECU"}),
        ("ulje", {"SUNCOKRETOVO ULJE 1 L", "ULJE ZA PRZENJE"}),
    ],
)
def test_plain_staples_survive_small_limit_with_cheaper_composites(
    api, query, expected
):
    names = {row["name"] for row in _search(api, query, limit=2)["products"]}
    assert names == expected


@pytest.mark.parametrize("query", ["jaja", "jajima"])
def test_table_eggs_outrank_cheaper_newer_composites(api, query):
    products = _search(api, query, date="2026-12-07", limit=6)["products"]
    assert products[0]["name"] == "SVJEŽE JAJE 10 KOM"
    assert products[0]["chains"][0]["price_date"] == "2026-12-06"
    assert {row["name"] for row in products[1:]} == {
        "MAJONEZA OD JAJA 165 G",
        "ČOKOLADNA JAJA 120 G",
        "165G ZVIJEZDA MAJO DELIK TUBA",
        "TIJESTO ŠURLICE SVJ JAJA 400 G",
        "REZAČ JAJA",
    }
    assert (
        _search(api, "majoneza od jaja", date="2026-12-07", limit=1)["products"][0][
            "name"
        ]
        == "MAJONEZA OD JAJA 165 G"
    )
