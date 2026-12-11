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

Issue #278 (RC2-T2b): the SQL took MAX(tier) across retailer listings, so
one ambiguous listing name could lift a product another chain names as
yoghurt/chocolate; the web demotes on ANY alternative name
(web/lib/search-relevance.ts:~960). The product's tier must be computed
over ALL its listing names — any derived/composite name demotes the
product below the plain staple — BEFORE candidate truncation. Demote only,
never filter.
Issue #279 (RC2-T3a): abbreviated multiword recall. The actual sweep miss
names ("SLATKAMLJ.", "MLJEV.SLAT", "MLJ.25") must lexically match
"paprika mljevena"; "ČIPI ČIPS PAPRIKA 120 G" and "MLJEKARA ZDENKA SIR"
must not match.
Issue #280 (RC2-T3b): fuzzy guard for staple intents. The Bizovac sweep
(20261210) returned match: fuzzy with ground coffees for "paprika
mljevena" — the trigram fallback matches on similarity alone. A fuzzy
candidate must match the FULL intent (paprika AND a ground qualifier:
mljev/mlj./prah), so coffee and paprika crisps never appear as fuzzy
results. The paracetamol guard stays byte-identical and separate.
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
            for idx, (name, category, price) in enumerate(
                _FIXTURES + _SKYR_FIXTURES + _PAPRIKA_FIXTURES, 1
            )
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


# --- Issue #278 (RC2-T2b): product-level tier across chains ----------------
#
# One EAN, two chains, divergent names (the ticket fixture): the same EAN
# reads "KAVA JOGURT 150 g" in konzum and "KAVA 150g" in spar. The SQL took
# MAX(tier) across retailer listings, so the plain spar name lifted the
# product to the plain tier and its lower price ranked it above a plain
# coffee. The web demotes on ANY alternative name for the same product
# (web/lib/search-relevance.ts relevanceTier altNames, #1128): the product's
# tier must be computed over ALL its listing names — any derived/composite
# name demotes the product below the plain staple — BEFORE candidate
# truncation. Demote only, never filter.

_T2B_PLAIN_EAN = "8888888880101"
_T2B_DERIVED_EAN = "8888888880102"


@pytest.fixture(scope="module")
def t2b_db():
    provision = provision_scratch(with_schema=True)
    try:
        from pathlib import Path

        schema_sql = Path(__file__).parents[1] / "service/db/cjena_schema.sql"
        _pg(schema_sql.read_text(), database=provision.database)
        _pg(
            f"""
            INSERT INTO cjena.towns(slug, name) VALUES ('djakovo', 'Đakovo');
            INSERT INTO chains(code) VALUES ('spar'), ('konzum');
            INSERT INTO stores(chain_id, code) SELECT id, 'DJAKOVO' FROM chains;
            INSERT INTO cjena.store_town
                (store_key, chain_code, store_code, town_slug, method, confidence)
            VALUES ('spar:DJAKOVO', 'spar', 'DJAKOVO', 'djakovo', 'manual', 1),
                   ('konzum:DJAKOVO', 'konzum', 'DJAKOVO', 'djakovo', 'manual', 1);
            INSERT INTO products(ean) VALUES ('{_T2B_PLAIN_EAN}'), ('{_T2B_DERIVED_EAN}');
            -- Plain coffee: every chain names it plainly.
            INSERT INTO chain_products(chain_id, product_id, code, name, category)
            SELECT c.id, p.id, 'KF-150', 'KAVA 150g', 'Namirnice'
            FROM chains c JOIN products p ON p.ean = '{_T2B_PLAIN_EAN}';
            -- The ticket fixture: ONE EAN, two chains, divergent names. The
            -- derived class marker ("JOGURT") lives on the konzum name only.
            INSERT INTO chain_products(chain_id, product_id, code, name, category)
            SELECT c.id, p.id, 'KJ-150', v.name, 'Namirnice'
            FROM (VALUES ('spar', 'KAVA 150g'), ('konzum', 'KAVA JOGURT 150 g'))
                 AS v(chain_code, name)
            JOIN chains c ON c.code = v.chain_code
            JOIN products p ON p.ean = '{_T2B_DERIVED_EAN}';
            -- The derived product is deliberately CHEAPER, so a plain price
            -- ordering promotes it above the plain coffee.
            INSERT INTO prices(chain_product_id, store_id, price_date, regular_price)
            SELECT cp.id, s.id, DATE '2026-12-06',
                   CASE WHEN p.ean = '{_T2B_DERIVED_EAN}' THEN 0.99 ELSE 2.50 END
            FROM chain_products cp
            JOIN products p ON p.id = cp.product_id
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
def t2b_api(t2b_db, monkeypatch):
    db = ReadOnlyDatabase(t2b_db, min_size=1, max_size=1)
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


def test_278_any_derived_listing_name_demotes_the_product(t2b_api):
    eans = [row["ean"] for row in _search(t2b_api, "kava", limit=20)["products"]]
    # Demote, never filter: the multi-chain product survives at limit=20.
    assert _T2B_PLAIN_EAN in eans, eans
    assert _T2B_DERIVED_EAN in eans, eans
    # ANY alternative name demotes: the konzum listing "KAVA JOGURT 150 g"
    # puts the product in the derived tier even though the spar listing of
    # the same EAN reads "KAVA 150g", so it ranks below the plain coffee.
    assert eans.index(_T2B_PLAIN_EAN) < eans.index(_T2B_DERIVED_EAN), eans


def test_278_product_tier_applies_before_candidate_truncation(t2b_api):
    # The demotion happens in the candidate query itself, before LIMIT: at
    # limit=1 the single slot goes to the plain coffee, not to the cheaper
    # derived product the pre-fix MAX(tier) lift would return.
    rows = _search(t2b_api, "kava", limit=1)["products"]
    assert [row["ean"] for row in rows] == [_T2B_PLAIN_EAN], rows


# --- Issue #279 (RC2-T3a): abbreviated multiword recall -------------------

# The ACTUAL miss names from the 20261210 sweep: 23 "paprika mljevena"
# rows went unjudged because `\mmlj\.` cannot match inside "SLATKAMLJ.".
# The first three must lexically match the query "paprika mljevena"; the
# last two must NOT match: the chips carry no mlj stem at all, and the
# qualifier-joined "slatk\w*mlj\." stem keeps the dot requirement, so
# MLJEKARA stays negative (design §6: "mlj\. must not match MLJEKARA;
# test the negative"; Luna review on 409ebc0).
_PAPRIKA_FIXTURES = [
    # sweep miss names: lexical match required
    ("ZAČIN PAPRIKA SLATKAMLJ. 50g", "Začini", 1.29),
    ("500G ŠAFRAM PAPRIKA MLJEV.SLAT", None, 2.49),
    ("PAPRIKA MLJ.25 g ČILI ŠAFRAM", None, 1.99),
    # negatives: paprika chips, dairy brand sharing the mlj prefix
    ("ČIPI ČIPS PAPRIKA 120 G", None, 1.20),
    ("MLJEKARA ZDENKA SIR", "Mliječni proizvodi", 2.00),
]
_PAPRIKA_MISS = {
    "ZAČIN PAPRIKA SLATKAMLJ. 50g",
    "500G ŠAFRAM PAPRIKA MLJEV.SLAT",
    "PAPRIKA MLJ.25 g ČILI ŠAFRAM",
}
_PAPRIKA_NEGATIVE = {
    "ČIPI ČIPS PAPRIKA 120 G",
    "MLJEKARA ZDENKA SIR",
}


@pytest.mark.parametrize("name", sorted(_PAPRIKA_MISS))
def test_279_paprika_miss_names_lexically_match(api, name):
    body = _search(api, "paprika mljevena", limit=20)
    names = {row["name"] for row in body["products"]}
    assert name in names, sorted(names)
    # Lexical recall, not a trigram suggestion: the fuzzy fallback runs
    # only on an empty lexical pass (v2.py match_modes).
    assert "match" not in body, body


@pytest.mark.parametrize("name", sorted(_PAPRIKA_NEGATIVE))
def test_279_paprika_negative_names_do_not_match(api, name):
    body = _search(api, "paprika mljevena", limit=20)
    names = {row["name"] for row in body["products"]}
    assert name not in names, sorted(names)


def test_279_paprika_mljevena_word_patterns_carry_the_stems():
    from service.search_relevance import word_patterns

    patterns = word_patterns("paprika mljevena")
    assert len(patterns) == 2
    mljevena = patterns[1]
    # The ticket's stems for "mljevena".
    assert r"\mmljev\w*" in mljevena
    assert r"\mmlj\." in mljevena
    # Joined abbreviations need the qualifier-joined stem as well, because
    # \mmlj\. cannot match inside SLATKAMLJ. Luna review on 409ebc0: it
    # stays word-start anchored to the qualifier (slatk\w*) so unrelated
    # "mlj" labels (DIMLJ., ŽEMLJ., JUBILARNAMLJ.) stay negative.
    assert r"\mslatk\w*mlj\." in mljevena
    # Counting "mlj\." occurrences pins the variant: \mmlj\. already
    # contains one, so exactly one further "mlj\." may appear.
    assert mljevena.count(r"mlj\.") == 2


def test_279_paprika_patterns_match_the_sweep_miss_names():
    """Every word pattern must match the folded name (the AND that
    _search_match_sql applies), and the negatives must fail at least one.
    PostgreSQL word anchors translate to Python \\b exactly as the v2.py
    marker rules do."""
    import re

    from service.listing_queries import fold_name
    from service.search_relevance import word_patterns

    patterns = [
        pattern.replace(r"\m", r"\b").replace(r"\M", r"\b")
        for pattern in word_patterns("paprika mljevena")
    ]

    def lexical_match(name: str) -> bool:
        folded = fold_name(name)
        return all(re.search(pattern, folded) for pattern in patterns)

    for name in sorted(_PAPRIKA_MISS):
        assert lexical_match(name), name
    for name in sorted(_PAPRIKA_NEGATIVE):
        assert not lexical_match(name), name


def test_279_mljevena_pattern_alone_keeps_the_dot_requirement():
    """Isolate the mljevena pattern (drop the paprika confound): the full
    AND negatives above can fail merely for lacking 'paprika', so they never
    exercise the dot. Here ONLY the mljevena pattern is applied, proving the
    qualifier-joined 'slatk...mlj\\.' stem matches the joined abbreviation
    but NOT unrelated 'mlj' labels without a known qualifier stem.

    Luna review on 409ebc0: the sweep data contains DIMLJ. (dimljena),
    ŽEMLJ. (žemljen) and JUBILARNAMLJ. (jubilaran) — an unanchored 'mlj\\.'
    would recall those unrelated products. The dot requirement also keeps
    MLJEKARA / MLJEKO / MLJEK negative on this pattern alone."""
    import re

    from service.listing_queries import fold_name
    from service.search_relevance import word_patterns

    # patterns[1] is the mljevena pattern; patterns[0] is paprika.
    mljevena = (
        word_patterns("paprika mljevena")[1].replace(r"\m", r"\b").replace(r"\M", r"\b")
    )

    def matches(word: str) -> bool:
        return bool(re.search(mljevena, fold_name(word)))

    # Recall: qualifier-joined abbreviation and dotted abbreviations match.
    for word in ("SLATKAMLJ.", "MLJ.", "MLJEV.SLAT"):
        assert matches(word), word
    # Dot requirement: an 'mlj' prefix WITHOUT a trailing dot must not match.
    for word in ("MLJEKARA", "MLJEKO", "MLJEK", "MLJEKARA ZDENKA"):
        assert not matches(word), word
    # Luna FIX: 'mlj.' labels that are NOT preceded by a known qualifier
    # stem must not match — dimljena/žemljena/jubilaran abbreviations.
    for word in ("DIMLJ.", "ŽEMLJ.", "JUBILARNAMLJ.", "DIMLJENA", "ŽEMLJEN"):
        assert not matches(word), word


# Issue #280 (RC2-T3b): the Bizovac leak names. Each row below passes the
# trigram pass for "paprika mljevena" (strict_word_similarity >= 0.45,
# measured on pg_trgm) but FAILS the lexical pass, so the fuzzy fallback
# is the only path that can return them. The fixture DB seeds ONLY these
# rows: with a lexical paprika hit present the fuzzy pass never runs
# (v2.py match_modes), which would make the guard untestable.
#   KAVA MLJEVENA BARCAFFE 175 g / KAVA GLORIA MLJEVENA 400g: ground
#   coffee, similarity 0.529 — the sweep's "four coffees".
#   ČIPI ČIPS PAPRIKA 120 G: paprika crisps, similarity 0.471.
#   PAPRIKA U PRAHU 50 G: the one candidate carrying the FULL intent via
#   the "prah" alternative (powdered paprika IS ground paprika).
_T3B_FIXTURES = [
    ("KAVA MLJEVENA BARCAFFE 175 g", "Namirnice", 3.69),
    ("KAVA GLORIA MLJEVENA 400g", None, 6.29),
    ("ČIPI ČIPS PAPRIKA 120 G", None, 1.20),
    ("PAPRIKA U PRAHU 50 G", "Začini", 0.99),
]
_T3B_COFFEE = {"KAVA MLJEVENA BARCAFFE 175 g", "KAVA GLORIA MLJEVENA 400g"}
_T3B_CRISPS = "ČIPI ČIPS PAPRIKA 120 G"
_T3B_PRAHU = "PAPRIKA U PRAHU 50 G"


@pytest.fixture(scope="module")
def t3b_db():
    provision = provision_scratch(with_schema=True)
    try:
        from pathlib import Path

        schema_sql = Path(__file__).parents[1] / "service/db/cjena_schema.sql"
        _pg(schema_sql.read_text(), database=provision.database)
        values = ", ".join(
            f"({idx}, '{name}', "
            + (f"'{category}'" if category else "NULL")
            + f", {price})"
            for idx, (name, category, price) in enumerate(_T3B_FIXTURES, 1)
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
def t3b_api(t3b_db, monkeypatch):
    db = ReadOnlyDatabase(t3b_db, min_size=1, max_size=1)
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


def test_280_fuzzy_candidate_must_match_the_full_intent(t3b_api):
    """No lexical hit exists in this fixture, so the trigram fallback is
    the only path. Pre-fix it returned the coffees (similarity 0.529) and
    the crisps (0.471): match: fuzzy with four coffees, the Bizovac
    defect. Post-fix a fuzzy candidate must carry the FULL intent —
    paprika AND a ground qualifier — so the coffees and the crisps are
    rejected while "PAPRIKA U PRAHU" (prah alternative) survives."""
    body = _search(t3b_api, "paprika mljevena", limit=20)
    names = {row["name"] for row in body["products"]}
    # The fuzzy pass ran and still reported its valid candidate: the
    # honest fallback, not an empty result.
    assert body.get("match") == "fuzzy", body
    # No coffee: similarity-only names lack the paprika head noun.
    assert not names & _T3B_COFFEE, sorted(names)
    # No paprika crisps: they lack the ground qualifier.
    assert _T3B_CRISPS not in names, sorted(names)
    # The "prah" alternative admits ground paprika written "u prahu".
    assert _T3B_PRAHU in names, sorted(names)


def test_280_fuzzy_required_pattern_encodes_the_full_intent():
    import re

    from service.listing_queries import fold_name

    pattern = v2.fuzzy_required_pattern("paprika mljevena")
    assert pattern is not None
    # PostgreSQL word anchors translate to Python \\b exactly as the v2.py
    # marker rules and the #279 tests do.
    rx = re.compile(pattern.replace(r"\m", r"\b").replace(r"\M", r"\b"))

    def matches(name: str) -> bool:
        return bool(rx.search(fold_name(name)))

    # The full intent: paprika AND a ground qualifier (whole word, stem,
    # dotted abbreviation, joined abbreviation, or the prah alternative).
    for name in (
        "PAPRIKA MLJEV SLATKA 100 g SPICE CHEF",
        "PAPRIKA MLJ.25 g ČILI ŠAFRAM",
        "ZAČIN PAPRIKA SLATKAMLJ. 50g",
        "PAPRIKA U PRAHU 50 G",
    ):
        assert matches(name), name
    # Negatives: one intent word alone must not satisfy the guard — the
    # sweep's coffees (mljevena without paprika) and the crisps (paprika
    # without a ground qualifier) are exactly these two shapes.
    for name in (
        "KAVA MLJEVENA BARCAFFE 175 g",
        "KAVA MLJ PRŽENA BARCAFFE 400g",
        "KAVA GLORI 400 g MLJEV.VREĆ.",
        "ČIPI ČIPS PAPRIKA 120 G",
        "MLJEKARA ZDENKA SIR",
    ):
        assert not matches(name), name


def test_280_fuzzy_required_pattern_is_scoped_to_staple_intents():
    # Single-word staples keep the ungated fallback: the home grid
    # (/v2/staples) and every one-word search stay byte-identical.
    for query in ("kava", "ulje", "mlijeko", "šećer"):
        assert v2.fuzzy_required_pattern(query) is None, query
    # Multi-word queries without a stem qualifier are untouched (the
    # paracetamol guard remains the only other fuzzy restriction).
    for query in ("mlijeko 1 l", "skyr borovnica", "kikiriki maslac"):
        assert v2.fuzzy_required_pattern(query) is None, query
    # The paracetamol guard stays separate: deletion-typo queries route
    # through needs_medicine_fuzzy_filter, not through this pattern.
    for query in ("paracetamol", "paracetamol 500", "paracetamo"):
        assert v2.fuzzy_required_pattern(query) is None, query
