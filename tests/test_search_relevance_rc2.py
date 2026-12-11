"""Issue #277 (RC2-T2): riža/šećer/banane staple intents.

Derived products (vanilin/rum šećer, čokolada s rižom, čokoladna banana,
sok banana) are priced LOWER than the plain staples, so a plain price
ordering would promote them. They must be demoted below the plain staples,
never filtered: junk stays present at limit=20, and a deliberate
"vanilin šećer" query still returns vanilin šećer first.

Issue #354 (RC2-T2d): multi-word queries drop the head noun. "skyr
borovnica" matched on the cheaper secondary word (borovnica) and returned
fruit/cleaner/nectar/tea above skyr. The junk rows below are seeded BEFORE
the skyr rows so the pre-fix EAN ordering promotes them, and priced below
plain skyr so a price ordering would too. The head noun must keep the top
tiers; junk stays present (demote, never filter).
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

# (name, category, price): the plain staples of #277 plus the derived
# products reported in the sweep. Junk prices are deliberately lower than
# every plain price so a plain price ordering would still promote them.
_FIXTURES = [
    # šećer: plain sugar vs vanilla/rum sugar sachets
    ("ŠEĆER KRIST 1 kg", "Namirnice", 0.95),
    ("SECER BIJELI 1 KG VIRO", "Namirnice", 0.99),
    ("Šećer u prahu", "Namirnice", 0.99),
    ("VANILIN ŠEĆER 8 g", None, 0.19),
    ("RUM ŠEĆER 10 g", None, 0.42),
    ("VANIL ŠEĆER 6x8 g", None, 0.28),
    # riža: plain rice vs chocolate, cracker and milk-rice preparations
    ("RIŽA DUGO ZRNO 800g", "Namirnice", 1.59),
    ("RIZA RIO PAK 1 KG", "Namirnice", 1.89),
    ("RIŽA JASMIN MC 1kg", "Namirnice", 2.29),
    ("COKOLADA S RIZOM 75 G", None, 1.00),
    ("COKOLADA MIKADO RIZA 75 G", None, 0.89),
    ("KREKER ADVENT RIŽA 100 g", None, 0.80),
    ("Riža na mlijeku jagoda", None, 0.69),
    # banane: three plain packs vs derived banana products
    ("BANANE 1 kg", "Voće", 1.49),
    ("BANANE BIO 1 kg", "Voće", 1.99),
    ("BANANE CHIQUITA 1 kg", "Voće", 1.79),
    ("ČOKOLADNA BANANA 17G", None, 0.30),
    ("BANANKO 30G", None, 0.35),
    ("SOK BANANA 125 ML", None, 0.45),
]

# Issue #354 (RC2-T2d): "skyr borovnica". The junk rows match the query
# ONLY through the secondary word "borovnica" (fruit, blueberry cleaner,
# nectar, tea) and are seeded BEFORE the skyr rows so the pre-fix EAN
# ordering promotes them; every price is BELOW plain skyr so a price
# ordering would promote them too.
_SKYR_FIXTURES = [
    # junk first: lower EAN than any skyr row
    ("BOROVNICA SMRZNUTA 450 G", "Smrznuta hrana", 1.99),
    ("SREDSTVO ZA CISCENJE BOROVNICA 750 ML", None, 1.49),
    ("NEKTAR BOROVNICA 1 L", None, 0.99),
    ("CAJ BOROVNICA 20 VRECICA", None, 0.79),
    # plain skyr: priced above all junk
    ("SKYR PRIRODNI 150 G", "Mlijecni proizvodi", 2.49),
    ("SKYR SVJEZI 200 G", "Mlijecni proizvodi", 2.29),
    # flavoured skyr: the ideal match for "skyr borovnica"
    ("SKYR BOROVNICA 150 G", "Mlijecni proizvodi", 1.99),
    ("SKYR OKUS BOROVNICE 150 G", "Mlijecni proizvodi", 1.89),
]

_SKYR_PLAIN = {"SKYR PRIRODNI 150 G", "SKYR SVJEZI 200 G"}
_SKYR_FLAVOURED = {"SKYR BOROVNICA 150 G", "SKYR OKUS BOROVNICE 150 G"}
_SKYR_JUNK = {
    "BOROVNICA SMRZNUTA 450 G",
    "SREDSTVO ZA CISCENJE BOROVNICA 750 ML",
    "NEKTAR BOROVNICA 1 L",
    "CAJ BOROVNICA 20 VRECICA",
}

_PLAIN = {
    "šećer": {"ŠEĆER KRIST 1 kg", "SECER BIJELI 1 KG VIRO", "Šećer u prahu"},
    "riža": {"RIŽA DUGO ZRNO 800g", "RIZA RIO PAK 1 KG", "RIŽA JASMIN MC 1kg"},
    "banane": {"BANANE 1 kg", "BANANE BIO 1 kg", "BANANE CHIQUITA 1 kg"},
}
_JUNK = {
    "šećer": {"VANILIN ŠEĆER 8 g", "RUM ŠEĆER 10 g", "VANIL ŠEĆER 6x8 g"},
    "riža": {
        "COKOLADA S RIZOM 75 G",
        "COKOLADA MIKADO RIZA 75 G",
        "KREKER ADVENT RIŽA 100 g",
        "Riža na mlijeku jagoda",
    },
    "banane": {"ČOKOLADNA BANANA 17G", "BANANKO 30G", "SOK BANANA 125 ML"},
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
            for idx, (name, category, price) in enumerate(_FIXTURES + _SKYR_FIXTURES, 1)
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


@pytest.mark.parametrize("query", ("šećer", "riža", "banane"))
def test_277_plain_before_derived(api, query):
    names = [row["name"] for row in _search(api, query, limit=20)["products"]]
    plain = [name for name in names if name in _PLAIN[query]]
    junk = [name for name in names if name in _JUNK[query]]
    # Every plain product ranks above every derived one.
    assert set(plain) == _PLAIN[query], names
    # Derived products stay present: demote, never filter.
    assert junk, f"derived products must survive at limit=20: {names}"
    assert max(names.index(name) for name in plain) < min(
        names.index(name) for name in junk
    ), names
    # Top-3 is free of junk.
    assert not set(names[:3]) & _JUNK[query], names


@pytest.mark.parametrize(
    ("query", "staple"),
    [
        ("secera", "šećer"),
        ("seceru", "šećer"),
        ("riže", "riža"),
        ("rižom", "riža"),
        ("banana", "banane"),
        ("bananu", "banane"),
    ],
)
def test_277_inflected_forms_keep_plain_first(api, query, staple):
    names = [row["name"] for row in _search(api, query, limit=20)["products"]]
    plain = [name for name in names if name in _PLAIN[staple]]
    junk = [name for name in names if name in _JUNK[staple]]
    assert plain, f"no plain product for {query!r}: {names}"
    assert not set(names[:3]) & _JUNK[staple], names
    if junk:
        assert max(names.index(name) for name in plain) < min(
            names.index(name) for name in junk
        ), names


def test_277_vanilin_secer_query_still_returns_vanilin_first(api):
    names = [row["name"] for row in _search(api, "vanilin šećer", limit=20)["products"]]
    assert names[0] == "VANILIN ŠEĆER 8 g", names


@pytest.mark.parametrize(
    "query", ("šećer", "secera", "riža", "riza", "banane", "banana")
)
def test_277_staple_patterns_exist_for_new_keys(query):
    patterns = staple_name_patterns(query)
    assert patterns is not None, query
    composite, _qualifier = patterns
    assert composite


def test_277_riza_inflections_join_the_staple_group():
    from service.search_relevance import word_patterns

    assert len(word_patterns("riža")) == 1
    assert r"\mriza\M" in word_patterns("riža")[0]
    # An inflected form resolves to the same group, not a bare stem.
    assert r"\mriza\M" in word_patterns("rižom")[0]


# --- Issue #354 (RC2-T2d): skyr head-noun protection ----------------------


def test_354_skyr_borovnica_keeps_head_noun_above_fruit(api):
    names = [
        row["name"] for row in _search(api, "skyr borovnica", limit=20)["products"]
    ]
    skyr = _SKYR_PLAIN | _SKYR_FLAVOURED
    # Deliberate two-word queries are not filtered: junk survives at
    # limit=20, it is only demoted.
    assert set(names) == skyr | _SKYR_JUNK, names
    # The head noun wins: top-3 is free of fruit/cleaner/nectar/tea, and a
    # flavoured skyr (the ideal match) is among the top results.
    assert not set(names[:3]) & _SKYR_JUNK, names
    assert _SKYR_FLAVOURED & set(names[:3]), names
    # Every skyr product ranks above every junk product.
    assert max(names.index(name) for name in skyr) < min(
        names.index(name) for name in _SKYR_JUNK
    ), names


def test_354_plain_skyr_query_still_returns_skyr(api):
    names = [row["name"] for row in _search(api, "skyr", limit=20)["products"]]
    assert names, "a plain skyr query must not regress"
    assert set(names[:3]) <= _SKYR_PLAIN | _SKYR_FLAVOURED, names
    assert _SKYR_PLAIN & set(names[:3]), names


def test_354_staple_patterns_exist_for_skyr():
    patterns = staple_name_patterns("skyr")
    assert patterns is not None, "skyr needs a staple intent, not just a token"
    composite, _qualifier = patterns
    assert composite
    # The derived classes from the bug report must demote: fruit, cleaner,
    # nectar and tea.
    for marker in ("borovnic", "cistac", "nektar", "caj"):
        assert marker in composite, composite
