"""Issue #314 (RC2 search relevance): inflected-query recall + suggestions.

Acceptance criterion: "a test with >=10 inflected queries (mlijeka, jaja,
kruha, jogurta, piva…) finding the base product."

Two layers are covered here:

1. Unit layer (no DB): ``word_patterns`` keeps its byte-identical
   pre-#314 output when no lemma lookup is given, and gains the base-form
   alternative only when the lookup resolves the query word. Hunspell
   suggestions are produced for misspelled queries and never for correct
   ones or when the binding/dictionary is unavailable.

2. DB layer: a scratch database seeded the way the nightly batch leaves it
   (``product_name_lemmas`` + ``query_lemma_lookup`` populated by
   scripts/backfill_name_lemmas.py) must let >=10 inflected queries find
   the base product, including the forms the reviewed ``_INFLECTIONS``
   table does NOT cover (jogurta, piva, pelene, sira, keksa,
   deterdženta). The delta case proves the lemma path is the cause: the
   same query returns 0 results when the lemma tables are absent.

The lookup rows seeded below are the mappings the offline CLASSLA run
produced for these forms (verified 2026-12-11 with the standard hr
models: jogurta→jogurt, piva→pivo, pelene→pelena, sira→sir, keksa→keks,
deterdženta→deterdžent). The test asserts the QUERY-TIME path given that
batch output; the batch itself is exercised by the sweep rerun, not here
(CLASSLA + models live outside the repo).
"""

from contextlib import asynccontextmanager
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from service import lemma_lookup as lemma_mod
from service.db.ro import ReadOnlyDatabase
from service.ratelimit import SlidingWindowRateLimiter
from service.routers import v2
from service.search_relevance import word_patterns
from service.spelling_suggestions import suggestions
from tests._db_provision import (
    _pg,
    deprovision,
    provision_scratch,
    reload_cjena_schema,
)

_REPO_ROOT = Path(__file__).resolve().parents[1]

# (inflected query, base product name that must be found). The first ten
# are the issue's own list plus close variants; the last six are forms
# _INFLECTIONS does NOT cover, which only the lemma lookup can resolve.
_INFLECTION_CASES = [
    # covered by the reviewed _INFLECTIONS table already (must keep working)
    ("mlijeka", "MLIJEKO CJELOVITO 1L"),
    ("jaja", "JAJA L 10 kom"),
    ("kruha", "KRUH BIJELI 500g"),
    ("ulja", "ULJE MASLINOVO 1L"),
    ("šećera", "ŠEĆER KRIST 1kg"),
    ("riže", "RIŽA DUGO ZRNO 800g"),
    ("banana", "BANANE 1 kg"),
    ("maslaca", "MASLAC SLATKI 250g"),
    # NOT in _INFLECTIONS: only the lemma lookup resolves these
    ("jogurta", "JOGURT PRIRODNI 500ml"),
    ("piva", "PIVO SVJETLO 0.5L"),
    ("pelene", "PELENA BASIC 4 kom"),
    ("sira", "SIR SVJEŽI 300g"),
    ("keksa", "KEKS ČOKOLADA 150g"),
    ("deterdženta", "DETERDŽENT GEL 1L"),
]

# The lookup rows the nightly batch produces for the forms above
# (folded surfaces; verified against CLASSLA 2026-12-11).
_LOOKUP_SEED = [
    ("jogurta", "jogurt"),
    ("piva", "pivo"),
    ("pelene", "pelena"),
    ("sira", "sir"),
    ("keksa", "keks"),
    ("deterdzenta", "deterdzent"),
]

# product_name_lemmas rows for the seeded listings (lemma of the name).
_NAME_LEMMA_SEED = [
    ("MLIJEKO CJELOVITO 1L", ["mlijeko"]),
    ("JAJA L 10 kom", ["jaje"]),
    ("KRUH BIJELI 500g", ["kruh"]),
    ("ULJE MASLINOVO 1L", ["ulje"]),
    ("ŠEĆER KRIST 1kg", ["secer"]),
    ("RIŽA DUGO ZRNO 800g", ["riza"]),
    ("BANANE 1 kg", ["banana"]),
    ("MASLAC SLATKI 250g", ["maslac"]),
    ("JOGURT PRIRODNI 500ml", ["jogurt"]),
    ("PIVO SVJETLO 0.5L", ["pivo"]),
    ("PELENA BASIC 4 kom", ["pelena"]),
    ("SIR SVJEŽI 300g", ["sir"]),
    ("KEKS ČOKOLADA 150g", ["keks", "cokolada"]),
    ("DETERDŽENT GEL 1L", ["deterdzent", "gel"]),
]


def _q(name: str) -> str:
    """SQL string literal for a product name (single-quote escaped)."""
    return "'" + name.replace("'", "''") + "'"


@pytest.fixture(scope="module")
def lemma_db():
    """Scratch DB with schema + #314 migration + seeded lemma tables."""
    # The lemma_lookup cache is PROCESS-GLOBAL and another module's
    # /search/ test may have loaded it from a database WITHOUT the lemma
    # rows (static pairs only) before this module runs. Drop it at SETUP
    # (not only in teardown) so this module always loads from its own DB.
    lemma_mod.reset()
    provision = provision_scratch(with_schema=True)
    try:
        # reload_cjena_schema applies cjena_schema.sql AND restores the #180
        # current_store_prices projection + role grants that the schema's
        # DROP SCHEMA cjena CASCADE would otherwise wipe (the search path
        # reads cjena.current_store_prices since #180). The #314 migration
        # lives in the public schema, so it is unaffected by that drop.
        reload_cjena_schema(provision)
        migration_sql = _REPO_ROOT / "service/db/migrations/2026-12-11_name_lemmas.sql"
        _pg(migration_sql.read_text(), database=provision.database)
        # The batch's lookup key is the (surface, lemma) pair (Luna review
        # FIX round 8, PR #396); apply the follow-up migration so the seeded
        # DB matches the post-batch schema. The seed rows below are unique
        # per surface, so they are valid under either key.
        multi_sql = _REPO_ROOT / "service/db/migrations/2026-12-11_name_lemma_multi.sql"
        _pg(multi_sql.read_text(), database=provision.database)
        listings = ", ".join(
            f"({i}, {_q(name)})"
            for i, (name, _lemmas) in enumerate(_NAME_LEMMA_SEED, 1)
        )
        lemma_rows = ", ".join(
            f"('{surface}', '{lemma}')" for surface, lemma in _LOOKUP_SEED
        )
        name_lemma_rows = ", ".join(
            f"({i}, ARRAY[{', '.join(_q(lem) for lem in lemmas)}]::text[])"
            for i, (_name, lemmas) in enumerate(_NAME_LEMMA_SEED, 1)
        )
        _pg(
            f"""
            INSERT INTO cjena.towns(slug, name) VALUES ('djakovo', 'Đakovo');
            INSERT INTO chains(code) VALUES ('spar');
            INSERT INTO stores(chain_id, code) SELECT id, 'DJAKOVO' FROM chains;
            INSERT INTO cjena.store_town
                (store_key, chain_code, store_code, town_slug, method, confidence)
            VALUES ('spar:DJAKOVO', 'spar', 'DJAKOVO', 'djakovo', 'manual', 1);
            INSERT INTO products(ean)
            SELECT lpad(g::text, 13, '8') FROM generate_series(1, 14) g;
            INSERT INTO chain_products(chain_id, product_id, code, name)
            SELECT c.id, p.id, g::text, n.name
            FROM (VALUES {listings}) AS n(g, name)
            JOIN products p ON p.ean = lpad(n.g::text, 13, '8')
            CROSS JOIN chains c;
            INSERT INTO prices(chain_product_id, store_id, price_date, regular_price)
            SELECT cp.id, s.id, DATE '2026-12-06', 1.99
            FROM chain_products cp CROSS JOIN stores s;
            INSERT INTO public.query_lemma_lookup(surface, lemma)
            VALUES {lemma_rows};
            INSERT INTO public.product_name_lemmas(chain_product_id, name_lemmas)
            SELECT cp.id, l.name_lemmas
            FROM (VALUES {name_lemma_rows}) AS l(g, name_lemmas)
            JOIN chain_products cp ON cp.code = l.g::text;
            GRANT USAGE ON SCHEMA public, cjena TO {provision.role};
            GRANT SELECT ON ALL TABLES IN SCHEMA public, cjena TO {provision.role};
            """,
            database=provision.database,
        )
        yield provision.dsn
    finally:
        deprovision(provision)
        lemma_mod.reset()


@pytest.fixture
def api(lemma_db, monkeypatch):
    # Function-scoped safety net: whatever ran between the module fixture's
    # setup and this test, the cache must reflect the CURRENT lemma_db.
    lemma_mod.reset()
    db = ReadOnlyDatabase(lemma_db, min_size=1, max_size=1)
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


@pytest.mark.parametrize("query,base", _INFLECTION_CASES)
def test_314_inflected_query_finds_base_product(api, query, base):
    """Acceptance: each inflected query returns the base product."""
    body = _search(api, query, limit=20)
    names = [row["name"] for row in body["products"]]
    assert base in names, f"query {query!r} did not find {base!r}: {names}"


def test_314_lemma_path_is_the_cause(monkeypatch):
    """Delta: without the lemma tables these queries return 0 results.

    Proves the recall gain comes from the #314 lemma path, not from a side
    effect: a scratch DB provisioned WITHOUT the #314 migration (the
    pre-#314 state) makes the same query find nothing, while the seeded
    lemma DB above finds the base product. Uses its own provision so the
    module fixture is never mutated.
    """
    provision = provision_scratch(with_schema=True)
    try:
        # Pre-#314 state: schema + the #180 projection restored, but NO
        # lemma tables (reload_cjena_schema never creates them). The search
        # path reads cjena.current_store_prices, so the projection must be
        # present for the query to answer at all.
        reload_cjena_schema(provision)
        # Seed the SAME listings but NO lemma tables (pre-#314 state).
        listings = ", ".join(
            f"({i}, {_q(name)})" for i, (name, _l) in enumerate(_NAME_LEMMA_SEED, 1)
        )
        _pg(
            f"""
            INSERT INTO cjena.towns(slug, name) VALUES ('djakovo', 'Đakovo');
            INSERT INTO chains(code) VALUES ('spar');
            INSERT INTO stores(chain_id, code) SELECT id, 'DJAKOVO' FROM chains;
            INSERT INTO cjena.store_town
                (store_key, chain_code, store_code, town_slug, method, confidence)
            VALUES ('spar:DJAKOVO', 'spar', 'DJAKOVO', 'djakovo', 'manual', 1);
            INSERT INTO products(ean)
            SELECT lpad(g::text, 13, '8') FROM generate_series(1, 14) g;
            INSERT INTO chain_products(chain_id, product_id, code, name)
            SELECT c.id, p.id, g::text, n.name
            FROM (VALUES {listings}) AS n(g, name)
            JOIN products p ON p.ean = lpad(n.g::text, 13, '8')
            CROSS JOIN chains c;
            INSERT INTO prices(chain_product_id, store_id, price_date, regular_price)
            SELECT cp.id, s.id, DATE '2026-12-06', 1.99
            FROM chain_products cp CROSS JOIN stores s;
            GRANT USAGE ON SCHEMA public, cjena TO {provision.role};
            GRANT SELECT ON ALL TABLES IN SCHEMA public, cjena TO {provision.role};
            """,
            database=provision.database,
        )
        lemma_mod.reset()
        db = ReadOnlyDatabase(provision.dsn, min_size=1, max_size=1)
        monkeypatch.setattr(v2, "_v2db", lambda: db)
        monkeypatch.setattr(v2, "_limiter", SlidingWindowRateLimiter(1000))

        @asynccontextmanager
        async def _lifespan(_app):
            await db.connect()
            try:
                yield
            finally:
                await db.close()

        app = FastAPI(lifespan=_lifespan)
        app.include_router(v2.router)
        with TestClient(app) as client:
            for query in ("jogurta", "piva", "pelene", "sira", "keksa"):
                body = _search(client, query, limit=20, fuzzy=False)
                assert body["products"] == [], (
                    f"without lemma tables {query!r} should return nothing "
                    f"(pre-#314 behaviour), got "
                    f"{[p['name'] for p in body['products']]}"
                )
    finally:
        deprovision(provision)
        lemma_mod.reset()


@pytest.mark.parametrize(
    "query,expected",
    [
        ("paprikaa", "paprika"),  # typo: zero results -> suggestions
        ("jogurtt", "jogurt"),
        ("mlijekooo", "mlijeko"),
    ],
)
def test_314_zero_result_query_gets_suggestions(api, query, expected):
    """#314: 'Jeste li mislili' candidates ONLY on the zero-result path."""
    body = _search(api, query, fuzzy=False, limit=20)
    assert body["products"] == [], f"{query!r} unexpectedly matched"
    assert expected in body.get("suggestions", []), body


def test_314_nonzero_result_has_no_suggestions(api):
    """A query WITH results never carries the additive suggestions key."""
    body = _search(api, "mlijeko", fuzzy=False, limit=20)
    assert body["products"], "fixture must match 'mlijeko'"
    assert "suggestions" not in body


def test_314_unit_word_patterns_byte_identical_without_lookup():
    """No lookup => byte-identical pre-#314 patterns."""
    assert word_patterns("jogurta") == word_patterns("jogurta", lemma_lookup=None)
    assert word_patterns("jogurta") == [r"(?:\mjogurta\M)"]


def test_314_unit_word_patterns_expand_with_lookup():
    """Lookup resolves the inflected form to its base alternative."""
    lookup = {"jogurta": ["jogurt"], "piva": ["pivo"]}
    patterns = word_patterns("jogurta", lemma_lookup=lookup)
    assert patterns == [r"(?:\mjogurta\M|\mjogurt\M)"]
    # A word the lookup does not know keeps its single-form pattern.
    assert word_patterns("xyzzy", lemma_lookup=lookup) == [r"(?:\mxyzzy\M)"]
    # A base form the lookup does not carry stays unchanged too.
    assert word_patterns("jogurt", lemma_lookup=lookup) == [r"(?:\mjogurt\M)"]


def test_314_unit_word_patterns_expand_every_lemma_of_a_surface():
    """Luna review FIX round 8 (PR #396): one surface may carry multiple
    lemmas; EVERY lemma becomes an alternative, so a query for the second
    lemma is not lost."""
    lookup = {"paze": ["pag", "paziti"]}
    assert word_patterns("paze", lemma_lookup=lookup) == [
        r"(?:\mpaze\M|\mpag\M|\mpaziti\M)"
    ]
    # A lemma already covered by the word's own forms (e.g. the identity
    # entry) is not duplicated; the other lemma is still added.
    assert word_patterns("xyzzy", lemma_lookup={"xyzzy": ["xyzzy", "abc"]}) == [
        r"(?:\mxyzzy\M|\mabc\M)"
    ]


def test_314_unit_suggestions_never_for_correct_query():
    """Correct words produce no candidates (never a silent rewrite)."""
    assert suggestions("mlijeko") == []
    assert suggestions("") == []


def test_314_unit_suggestions_degrade_without_binding(monkeypatch):
    """Missing binding/dictionary => [] (additive key omitted)."""
    monkeypatch.setattr("service.spelling_suggestions._spell", lambda: None)
    assert suggestions("paprikaa") == []


def test_314_unit_static_pairs_cover_reviewed_inflections():
    """The repo-shipped pairs resolve inflected forms to their base."""
    pairs = lemma_mod._static_pairs()
    assert pairs["mlijeka"] == ["mlijeko"]
    assert pairs["jajeta"] == ["jaje"]
    assert pairs["kruha"] == ["kruh"]
    assert pairs["secera"] == ["secer"]
    # Base forms map to themselves (identity), so expansion is a no-op.
    assert pairs["mlijeko"] == ["mlijeko"]
