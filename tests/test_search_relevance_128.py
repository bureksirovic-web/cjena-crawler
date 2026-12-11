"""Town-scoped search relevance tiering — cjena-hr #128 (GOAL F3).

Issue: GET /v2/search/?q=mlijeko&town=virovitica put unpriced results at
the top — measured live 2026-12-07: the first 5 of 10 results had chains=0
(no price in the queried town), including "VRČ ZA MLIJEKO" (a milk JUG)
above actual milk; the first priced result was 6th.

Fix (service/routers/v2.py): a deterministic tier key applied as a STABLE
POST-SORT when `town` is given — products with >=1 priced chain row in that
town first, accessory-marker names ("za", "vrc", "pokrov", "filter") demoted
within their tier, similarity order preserved inside each tier. Town-absent
searches are untouched (byte-identical ordering, regression criterion 2),
and the SQL shape / LIMIT semantics / statement_timeout budget are unchanged
(criterion 4: post-sort adds no DB round-trips; the live timing test below
exercises the whole endpoint under the production 2000 ms budget).

Test layers:
1. Unit: the tier key is a pure sort over payload dicts — no DB.
2. Router wiring: a fake DB layer answers the search queries with canned
   rows; the real router serves over fastapi.testclient. Proves tiering
   on (town given), passthrough (town absent), and the 404-on-unknown-town
   behaviour.
3. Live-DB acceptance (skipped when the live cjena DB is unreachable):
   the REAL router code path runs the issue queries with town=virovitica
   against the live read-only DB (977K rows) under the production
   statement_timeout of 2000 ms, and checks the ordering invariants from
   the acceptance criteria (priced above unpriced; no priced below
   unpriced for kruh/jaja/ulje/sol).

Falsification notes: test_town_given_tiers_priced_first fails if the tier
key is dropped; test_town_absent_passthrough fails if tiering leaks into
town-absent searches; test_demoted_marker_words fail if the marker regex
loses whole-word boundaries or diacritic folding.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import os
import time
from decimal import Decimal

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

SEARCH_DATE = dt.date(2026, 12, 7)  # pinned so tests never depend on the clock


# --------------------------------------------------------------------------
# 1. Unit: the tier key (pure functions)
# --------------------------------------------------------------------------


def _payload(name: str, min_price: float | None) -> dict:
    chains = [] if min_price is None else [{"n_stores": 1, "min_price": min_price}]
    return {"name": name, "chains": chains}


def test_priced_results_sort_above_unpriced():
    from service.routers.v2 import _apply_town_relevance_tiering

    rows = [
        _payload("MLIJEKO 0,1", None),  # unpriced, best similarity
        _payload("MLIJE VINDI 2 l", 1.68),  # priced
        _payload("SNIŽENO MLIJEKO", None),  # unpriced
        _payload("MLIJEKO 3,2 %", 2.04),  # priced
    ]
    out = _apply_town_relevance_tiering(rows)
    assert [p["name"] for p in out] == [
        "MLIJE VINDI 2 l",
        "MLIJEKO 3,2 %",
        "MLIJEKO 0,1",
        "SNIŽENO MLIJEKO",
    ]


def test_similarity_order_preserved_within_tier():
    from service.routers.v2 import _apply_town_relevance_tiering

    # Input order is the SQL order (score DESC, product_id): the sort must
    # be stable inside each tier — similarity ranking is NOT rewritten.
    rows = [
        _payload("A priced first", 1.0),
        _payload("B unpriced first", None),
        _payload("C priced second", 2.0),
        _payload("D unpriced second", None),
    ]
    out = _apply_town_relevance_tiering(rows)
    assert [p["name"] for p in out] == [
        "A priced first",
        "C priced second",
        "B unpriced first",
        "D unpriced second",
    ]


def test_accessory_markers_demoted_within_tier():
    from service.routers.v2 import _apply_town_relevance_tiering

    rows = [
        _payload("VRČ ZA MLIJEKO", None),  # accessory: jug, not milk
        _payload("MLIJEKO 0,1", None),  # plain unpriced milk
        _payload("VRĆ ZA MLIJEKO", None),  # diacritic variant of the same
    ]
    out = _apply_town_relevance_tiering(rows)
    assert [p["name"] for p in out] == [
        "MLIJEKO 0,1",
        "VRČ ZA MLIJEKO",
        "VRĆ ZA MLIJEKO",
    ]


def test_demoted_priced_sinks_below_unpriced_real_product():
    """#803 (S2) inverted the old #128 tradeoff ("tier beats demotion"):
    a DEMOTED name with a town price now sinks BELOW an unpriced non-demoted
    name. Measured 2026-12-08 (:3210 demo): q=jaja&town=pazin — the only
    priced "jaja" items were egg decorations/dyes, so under the old key
    (priced first) they filled the top 3 while the real table eggs, unpriced
    in Pazin, sat at #5-13. GOAL F3's proof case is "'jaja' -> eggs, not egg
    dye", so name intent now gates the price tier: demotion first, priced-
    above-unpriced WITHIN each demotion group."""
    from service.routers.v2 import _apply_town_relevance_tiering

    rows = [
        _payload("Jaja", None),  # real table eggs, unpriced, no marker
        _payload("BOJA ZA JAJA", 0.25),  # egg dye, priced, markers "boja"/"za"
    ]
    out = _apply_town_relevance_tiering(rows, "jaja")
    assert [p["name"] for p in out] == [
        "Jaja",  # real product first even unpriced
        "BOJA ZA JAJA",  # demoted accessory below it despite being priced
    ]


def test_1150_priced_egg_decoration_sinks_below_unpriced_real_eggs():
    """#1150 (S1): the season-decoration vocabulary the #803 whole-word
    markers miss ("JAJA U KUTIJI PLAVA", "JAJA U JAJU", "JAJA NA ŠTAPIĆU
    KARO") is now demoted for egg queries by the query-scoped prefix stems
    in _payload_accessory_demoted. The tiering sort key reaches that branch,
    so the offender family — priced, as in the issue evidence — sinks below
    unpriced real table eggs for q="jaja" (the #803 F3 proof case applied
    to the measured decoration family, corpus 2026-12-06)."""
    from service.routers.v2 import _apply_town_relevance_tiering

    rows = [
        # real table eggs, unpriced (as in the Pazin evidence)
        _payload("JAJA A 10/1 NADALINA", None),
        _payload("JAJA BIO 6/1 VITA-E", None),
        # the offender family, priced (0,01 €/pack in the evidence)
        _payload("JAJA U KUTIJI PLAVA 12/1", 0.01),
        _payload("JAJA U JAJU MINT 12/1", 0.01),
        _payload("JAJA NA ŠTAPIĆU KARO 6/1", 0.01),
        _payload("JAJA STAKLENA 6/1", 0.01),
    ]
    out = _apply_town_relevance_tiering(rows, "jaja")
    assert [p["name"] for p in out] == [
        "JAJA A 10/1 NADALINA",
        "JAJA BIO 6/1 VITA-E",
        "JAJA U KUTIJI PLAVA 12/1",
        "JAJA U JAJU MINT 12/1",
        "JAJA NA ŠTAPIĆU KARO 6/1",
        "JAJA STAKLENA 6/1",
    ]


def test_1150_decoration_seeking_query_keeps_decorations_undemoted():
    """A query that names the decoration class itself (q="boja za jaja",
    q="uskrsnja jaja") stays undemoted — the guard is query-scoped so a
    deliberate decoration search is not emptied."""
    from service.routers.v2 import _apply_town_relevance_tiering

    rows = [
        _payload("BOJA ZA JAJA", 0.25),
        _payload("USKRŠNJA JAJA MIX 140 G ROVELLI", 1.5),
    ]
    out = _apply_town_relevance_tiering(rows, "boja za jaja")
    # both rows are priced in the same tier -> both stay ranked, neither
    # sinks to the bottom by the egg-decoration demotion.
    assert [p["name"] for p in out] == [
        "BOJA ZA JAJA",
        "USKRŠNJA JAJA MIX 140 G ROVELLI",
    ]


def test_1150_egg_query_with_trailing_decoration_word_still_demotes():
    """PR #254 round-2 regression (Luna finding 1/2): the decoration-class
    exemption only fires when the decoration word HEADS the query
    (q="boja za jaja"). A stray decoration word appended to an egg query
    (q="jaja boja") must NOT disable the demotion — the offender carton
    still sinks below real table eggs, exactly as for plain q="jaja"."""
    from service.routers.v2 import _apply_town_relevance_tiering

    rows = [
        # real table eggs, unpriced (as in the Pazin evidence)
        _payload("JAJA A 10/1 NADALINA", None),
        _payload("JAJA BIO 6/1 VITA-E", None),
        # the offender family, priced (0,01 €/pack in the evidence)
        _payload("JAJA U KUTIJI PLAVA 12/1", 0.01),
        _payload("JAJA U JAJU MINT 12/1", 0.01),
    ]
    out = _apply_town_relevance_tiering(rows, "jaja boja")
    assert [p["name"] for p in out] == [
        "JAJA A 10/1 NADALINA",
        "JAJA BIO 6/1 VITA-E",
        "JAJA U KUTIJI PLAVA 12/1",
        "JAJA U JAJU MINT 12/1",
    ]


def test_diacritic_folding_and_word_boundaries():
    from service.routers.v2 import _payload_accessory_demoted

    # Markers match on the DB-style fold (lower + unaccent) as WHOLE WORDS.
    assert _payload_accessory_demoted({"name": "VRČ ZA MLIJEKO"})
    assert _payload_accessory_demoted({"name": "VRĆ ZA MLIJEKO"})
    assert _payload_accessory_demoted({"name": "POKROV ZA ŠERET"})
    assert _payload_accessory_demoted({"name": "FILTER ZA VODU"})
    # Not demoted: marker letters inside a longer word, or no marker at all.
    assert not _payload_accessory_demoted({"name": "ZAGREB TVRDI SIR"})
    assert not _payload_accessory_demoted({"name": "MLIJEKO 0,1"})
    assert not _payload_accessory_demoted({"name": None})


# --------------------------------------------------------------------------
# 2. Router wiring: fake DB, real router
# --------------------------------------------------------------------------


class FakeDB:
    """Answers the v2 search path's queries by SQL marker."""

    def __init__(self, *, matched_ids, products, cp_rows, latest_rows, town_row):
        self.matched_ids = matched_ids
        self.products = products
        self.cp_rows = cp_rows
        self.latest_rows = latest_rows
        self.town_row = town_row
        self.seen_sql: list[str] = []

    async def fetch(self, sql, *args, **kwargs):
        self.seen_sql.append(sql)
        if "GROUP BY cp.product_id" in sql:  # the search trigram query
            return [
                {"product_id": pid, "score": 1.0 - 0.01 * i}
                for i, pid in enumerate(self.matched_ids)
            ]
        if "FROM cjena.v_store_town" in sql:
            return [{"store_id": 10}, {"store_id": 11}]
        if "SELECT id, code FROM public.chains" in sql:
            return [{"id": 1, "code": "lidl"}]
        if "WHERE id = ANY" in sql:  # products by id
            return self.products
        if "WHERE product_id = ANY" in sql:  # chain_products by product
            return self.cp_rows
        if "FROM public.prices" in sql and "anchor_price_date" in sql:  # latest prices
            return self.latest_rows
        raise AssertionError(f"FakeDB got unexpected SQL: {sql}")

    async def fetchrow(self, sql, *args, **kwargs):
        self.seen_sql.append(sql)
        if "FROM cjena.towns WHERE slug" in sql:
            return self.town_row
        return None

    async def fetchval(self, sql, *args, **kwargs):
        self.seen_sql.append(sql)
        return None


TOWN_ROW = {"id": 5980, "slug": "virovitica", "name": "Virovitica"}

# Three matched products in SQL (similarity) order: p1 unpriced, p2 priced,
# p3 unpriced accessory ("VRČ ZA MLIJEKO" — the exact issue example).
PRODUCTS = [
    {
        "id": 1,
        "ean": "0000000000001",
        "brand": None,
        "name": None,
        "quantity": "1",
        "unit": "l",
    },
    {
        "id": 2,
        "ean": "0000000000002",
        "brand": None,
        "name": None,
        "quantity": "1",
        "unit": "l",
    },
    {
        "id": 3,
        "ean": "0000000000003",
        "brand": None,
        "name": None,
        "quantity": "1",
        "unit": "kom",
    },
]
CP_ROWS = [
    {
        "id": 101,
        "chain_id": 1,
        "product_id": 1,
        "code": "C1",
        "name": "MLIJEKO 0,1",
        "brand": None,
        "category": None,
        "unit": "l",
        "quantity": "1",
    },
    {
        "id": 102,
        "chain_id": 1,
        "product_id": 2,
        "code": "C2",
        "name": "MLIJE VINDI 2 l",
        "brand": None,
        "category": None,
        "unit": "l",
        "quantity": "2",
    },
    {
        "id": 103,
        "chain_id": 1,
        "product_id": 3,
        "code": "C3",
        "name": "VRČ ZA MLIJEKO",
        "brand": None,
        "category": None,
        "unit": "kom",
        "quantity": "1",
    },
]


def _latest(chain_product_id: int, price: str | None):
    p = Decimal(price) if price is not None else None
    return {
        "chain_product_id": chain_product_id,
        "store_id": 10,
        "price_date": SEARCH_DATE,
        "eff_price": p,
        "regular_price": p,
        "special_price": None,
        "unit_price": None,
        "anchor_price": None,
        "anchor_price_date": None,
        "special_sale_type": None,
        "best_price_30": None,
    }


LATEST_ROWS = [
    # p1 (MLIJEKO 0,1) has NO price row in the town -> unpriced payload.
    # p2 is priced; p3 (VRČ) has none.
    _latest(102, "1.68"),
]


@pytest.fixture()
def client_factory(monkeypatch):
    from fastapi import FastAPI

    import service.routers.v2 as v2

    def _make(db: FakeDB) -> TestClient:
        monkeypatch.setattr(v2, "_v2db", lambda: db)
        app = FastAPI()
        app.include_router(v2.router, prefix="/v2")
        return TestClient(app)

    return _make


def _search(client: TestClient, **params):
    r = client.get(
        "/v2/search/",
        params={"q": "mlijeko", "date": SEARCH_DATE.isoformat(), **params},
    )
    assert r.status_code == 200, r.text
    return r.json()


def test_town_given_tiers_priced_first(client_factory):
    """Issue reproduction: with town=virovitica the priced product (p2,
    similarity rank 2) must outrank the unpriced p1 and the accessory p3 —
    the pre-fix order was p1, p2, p3 with unpriced rows on top."""
    db = FakeDB(
        matched_ids=[1, 2, 3],
        products=PRODUCTS,
        cp_rows=CP_ROWS,
        latest_rows=LATEST_ROWS,
        town_row=TOWN_ROW,
    )
    body = _search(client_factory(db), town="virovitica")
    names = [p["name"] for p in body["products"]]
    assert names == ["MLIJE VINDI 2 l", "MLIJEKO 0,1", "VRČ ZA MLIJEKO"]


def test_town_absent_passthrough(client_factory):
    """Regression criterion 2: without `town` the ordering is exactly the
    SQL order — no tier key, no demotion (p3 stays rank 3, p1 stays first)."""
    db = FakeDB(
        matched_ids=[1, 2, 3],
        products=PRODUCTS,
        cp_rows=CP_ROWS,
        latest_rows=LATEST_ROWS,
        town_row=TOWN_ROW,
    )
    body = _search(client_factory(db))
    names = [p["name"] for p in body["products"]]
    assert names == ["MLIJEKO 0,1", "MLIJE VINDI 2 l", "VRČ ZA MLIJEKO"]
    # No town-resolution queries at all: town-absent path is byte-identical.
    assert not any("cjena.towns" in s for s in db.seen_sql)


def test_town_candidate_sql_has_a_price_scope_before_limiting(client_factory):
    """Town availability gates candidates before SQL grouping and limiting."""

    def sqls(town):
        db = FakeDB(
            matched_ids=[1, 2, 3],
            products=PRODUCTS,
            cp_rows=CP_ROWS,
            latest_rows=LATEST_ROWS,
            town_row=TOWN_ROW,
        )
        _search(client_factory(db), **({"town": town} if town else {}))
        return [s for s in db.seen_sql if "GROUP BY cp.product_id" in s]

    [town_sql] = sqls("virovitica")
    [national_sql] = sqls(None)
    assert "FROM cjena.current_store_prices" not in national_sql
    assert town_sql.index("FROM cjena.current_store_prices") < town_sql.index(
        "GROUP BY cp.product_id"
    )


def test_unknown_town_still_404(client_factory):
    db = FakeDB(
        matched_ids=[1],
        products=PRODUCTS[:1],
        cp_rows=CP_ROWS[:1],
        latest_rows=[],
        town_row=None,
    )
    r = client_factory(db).get(
        "/v2/search/", params={"q": "mlijeko", "town": "atalanta"}
    )
    assert r.status_code == 404


# --------------------------------------------------------------------------
# 3. Live-DB acceptance (skipped when the live cjena DB is unreachable)
# --------------------------------------------------------------------------


@pytest.fixture(scope="session")
def live_dsn(v2_dsn):
    """DSN for the LIVE cjena DB (977K rows), same cjena_ro credential.

    Override with CJENA_V2_LIVE_DSN. Skipped (not failed) when unreachable:
    CI has no live DB, and the wiring tests above carry the synthetic proof
    there. Read-only for these tests (cjena_ro, SELECT-only).
    """
    dsn = os.environ.get("CJENA_V2_LIVE_DSN")
    if not dsn:
        base, sep, db = v2_dsn.rpartition("/")
        if not sep or db != os.environ.get("TEST_DB", "cjena_api_test"):
            pytest.skip("cannot derive a live-DB DSN from the test DSN")
        dsn = f"{base}/cjena"

    import asyncpg

    async def probe():
        conn = await asyncio.wait_for(asyncpg.connect(dsn), timeout=5)
        await conn.close()

    try:
        asyncio.run(probe())
    except Exception as exc:  # noqa: BLE001 - any connect failure => skip
        pytest.skip(f"live cjena DB unreachable: {exc}")
    return dsn


def test_live_town_search_priced_first_and_within_timeout(live_dsn, monkeypatch):
    """Acceptance criteria 1, 3 and 4 against the live DB through the REAL
    router code path, under the production statement_timeout of 2000 ms:

    - q=mlijeko&town=virovitica: the first result is priced (criterion 1 —
      pre-fix the first 5 of 10 were unpriced, first priced was 6th).
    - kruh/jaja/ulje/sol with town=virovitica: no NON-DEMOTED priced result
      appears below an unpriced one (criterion 3, #803 amendment: a demoted
      priced accessory — bread knife, egg dye — may sink below unpriced real
      products; that is the point of the fix).
    - every endpoint call completes well inside the 2.0 s budget (the
      tiering adds no SQL; each statement keeps the pre-#128 cost profile).
    """
    import service.routers.v2 as v2mod
    from service.db.ro import ReadOnlyDatabase

    async def run():
        db = ReadOnlyDatabase(live_dsn, statement_timeout_ms=2000)
        await db.connect()
        try:
            # monkeypatch.setattr keeps ty happy: direct module-attribute
            # assignment of a lambda fails the callable-type check.
            monkeypatch.setattr(v2mod, "_v2db", lambda: db)
            out = {}
            for q in ("mlijeko", "kruh", "jaja", "ulje", "sol"):
                t0 = time.perf_counter()
                ids = await v2mod._search_matched_product_ids(q, 20, None, True)
                products = await v2mod._build_products_response(
                    [pid for pid, _ in ids], SEARCH_DATE, "virovitica", None, False
                )
                # The endpoint passes the query (#218 marker guard); mirror it.
                tiered = v2mod._apply_town_relevance_tiering(products, q)
                out[q] = (time.perf_counter() - t0, tiered, q)
            return out
        finally:
            await db.close()

    results = asyncio.run(run())
    lines = []
    for q, (elapsed, tiered, query) in results.items():
        priced_flags = [
            any(ch.get("min_price") is not None for ch in p.get("chains", []))
            for p in tiered
        ]
        demoted_flags = [v2mod._payload_accessory_demoted(p, query) for p in tiered]
        # Criterion 3 invariant (#803 amendment): once an unpriced row
        # appears, no NON-DEMOTED priced row may follow it. Demoted priced
        # accessories (e.g. "NOŽ ZA KRUH") sink below unpriced real products
        # by design — measured live 2026-12-08, :3210 demo.
        seen_unpriced = False
        for i, (priced, demoted) in enumerate(zip(priced_flags, demoted_flags)):
            if not priced:
                seen_unpriced = True
            elif seen_unpriced and not demoted:
                pytest.fail(
                    f"{q}: non-demoted priced result #{i + 1} below an unpriced one"
                )
        lines.append(
            f"  {q}: {elapsed:.3f} s, {len(tiered)} results, "
            f"first_priced={priced_flags.index(True) + 1 if True in priced_flags else '-'}"
        )
        # Criterion 4 bound: the whole town-scoped call (match SQL + town
        # resolution + price SQLs + tier sort) stays inside 2.0 s.
        assert elapsed < 2.0, f"{q}: {elapsed:.3f} s exceeds the 2.0 s budget"
    # Criterion 1: the issue query's first result is priced.
    assert any(
        ch.get("min_price") is not None
        for ch in results["mlijeko"][1][0].get("chains", [])
    ), "q=mlijeko&town=virovitica: first result is unpriced"
    print("\n".join(lines))


# --------------------------------------------------------------------------
# 4. cjena-hr #218 — search-ranking follow-ups from review-17 on PR #17.
#    New tests only; the #128 tests above are untouched.
# --------------------------------------------------------------------------


def test_query_marker_guard_exact_match_not_demoted():
    """Finding 1: a marker word contained in the QUERY is part of the
    searched phrase, not an accessory signal. q='ulje za kosu' must not
    demote the exact match 'ULJE ZA KOSU ...' on its own 'za'."""
    from service.routers.v2 import _payload_accessory_demoted

    # The issue case: name carries the query's own "za" -> NOT demoted.
    assert not _payload_accessory_demoted(
        {"name": "ULJE ZA KOSU 60 ml AVOKADOVO"}, query="ulje za kosu"
    )
    # The query is diacritic/lower folded too: an upper-case query still
    # exempts its own markers.
    assert not _payload_accessory_demoted(
        {"name": "ULJE ZA KOSU"}, query="ULJE ZA KOSU"
    )
    # query=None keeps the pre-#218 behaviour (full marker list).
    assert _payload_accessory_demoted({"name": "ULJE ZA KOSU 60 ml AVOKADOVO"})


def test_query_marker_guard_exempts_only_query_markers():
    """The guard exempts ONLY the markers the query itself contains; the
    other markers still demote (a jug is still a jug)."""
    from service.routers.v2 import _payload_accessory_demoted

    # Query carries "za"; "vrc" is not in the query -> still demotes.
    assert _payload_accessory_demoted({"name": "VRČ ZA MLIJEKO"}, query="ulje za kosu")
    # A use of the staple is different from an accessory for the staple.
    assert not _payload_accessory_demoted({"name": "MLIJEKO ZA DJECU"}, query="mlijeko")
    assert _payload_accessory_demoted({"name": "FILTER ZA VODU"}, query="mlijeko")


def test_tier0_cheapest_price_ranks_first():
    """Finding 3: inside tier 0 (priced in town) the cheapest town price
    ranks first — the issue query's €0.44 result no longer sits at rank 8
    behind pricier rows."""
    from service.routers.v2 import _apply_town_relevance_tiering

    rows = [
        _payload("EXPENSIVE BUT SIMILAR", 9.99),  # best similarity
        _payload("CHEAP EXACT", 0.44),  # the issue's cheapest
        _payload("MID PRICED", 2.5),
    ]
    out = _apply_town_relevance_tiering(rows, "nesto")
    assert [p["name"] for p in out] == [
        "CHEAP EXACT",
        "MID PRICED",
        "EXPENSIVE BUT SIMILAR",
    ]


def test_price_tiebreak_keeps_tier_and_demotion_order():
    """The price tiebreak is the THIRD key: demotion (accessories sink below
    every non-demoted row) still wins over price, and priced-above-unpriced
    applies WITHIN each demotion group (#803 key order)."""
    from service.routers.v2 import _apply_town_relevance_tiering

    rows = [
        _payload("CHEAP UNPRICED", None),  # non-demoted, unpriced
        _payload("VRČ ZA MLIJEKO", 3.5),  # demoted, priced
        _payload("MLIJEKO VINDI", 1.68),  # non-demoted, priced
    ]
    out = _apply_town_relevance_tiering(rows, "mlijeko")
    assert [p["name"] for p in out] == [
        "MLIJEKO VINDI",  # non-demoted, priced
        "CHEAP UNPRICED",  # non-demoted, unpriced
        "VRČ ZA MLIJEKO",  # demoted sinks below every non-demoted row
    ]


def test_post_sort_is_a_pure_permutation():
    """Finding 3 LIMIT-membership analysis (unit level): the secondary price
    sort reorders the already-LIMITed list — the output is a permutation of
    the input (same rows, no additions, no drops), so LIMIT membership is
    identical to the untiered query at the same limit."""
    from service.routers.v2 import _apply_town_relevance_tiering

    rows = [
        _payload("A", 5.0),
        _payload("B", None),
        _payload("C", 0.44),
        _payload("D", None),
        _payload("E", 1.0),
    ]
    out = _apply_town_relevance_tiering(rows, "q")
    assert sorted(id(p) for p in out) == sorted(id(p) for p in rows)
    assert len(out) == len(rows)


def test_town_search_preserves_national_membership(client_factory):
    """Finding 3 LIMIT-membership analysis (endpoint level): the town-scoped
    page carries exactly the same EANs as the national page at the same
    limit — the tier/price post-sort never changes WHICH rows the SQL LIMIT
    selected (the property PR #17's test_search_town_scope protects)."""
    db = FakeDB(
        matched_ids=[1, 2, 3],
        products=PRODUCTS,
        cp_rows=CP_ROWS,
        latest_rows=LATEST_ROWS,
        town_row=TOWN_ROW,
    )
    town_eans = sorted(
        p["ean"] for p in _search(client_factory(db), town="virovitica")["products"]
    )
    nat_eans = sorted(p["ean"] for p in _search(client_factory(db))["products"])
    assert town_eans == nat_eans


# Two chain_products rows for the SAME product with DIFFERENT names — the
# mixed-name situation measured for the 92 mlijeko products (#218 finding 2).
MIXED_NAME_PRODUCTS = [
    {
        "id": 1,
        "ean": "0000000000001",
        "brand": None,
        "name": None,
        "quantity": "1",
        "unit": "l",
    },
]
MIXED_NAME_CP_ROWS_A = [
    {
        "id": 101,
        "chain_id": 1,
        "product_id": 1,
        "code": "C1",
        "name": "ZEBICA MLIJEKO",
        "brand": None,
        "category": None,
        "unit": "l",
        "quantity": "1",
    },
    {
        "id": 102,
        "chain_id": 1,
        "product_id": 1,
        "code": "C2",
        "name": "ABECEDA MLIJEKO",
        "brand": None,
        "category": None,
        "unit": "l",
        "quantity": "1",
    },
]
MIXED_NAME_CP_ROWS_B = list(reversed(MIXED_NAME_CP_ROWS_A))


def test_display_name_deterministic_regardless_of_row_order(client_factory):
    """Finding 2: the cp_rows SQL has no ORDER BY, so row order between
    requests is not guaranteed. The display-name fallback must be
    order-independent (MIN over names), otherwise the demotion verdict —
    which keys off the name — flips the ranking between identical requests."""
    for cp_rows in (MIXED_NAME_CP_ROWS_A, MIXED_NAME_CP_ROWS_B):
        db = FakeDB(
            matched_ids=[1],
            products=MIXED_NAME_PRODUCTS,
            cp_rows=cp_rows,
            latest_rows=[],
            town_row=TOWN_ROW,
        )
        body = _search(client_factory(db), town="virovitica")
        assert [p["name"] for p in body["products"]] == ["ABECEDA MLIJEKO"]


def test_repeated_identical_requests_same_ranking(client_factory):
    """Acceptance criterion 2: three repeated identical requests produce
    byte-identical responses (deterministic name source + deterministic
    tier key)."""
    db = FakeDB(
        matched_ids=[1, 2, 3],
        products=PRODUCTS,
        cp_rows=CP_ROWS,
        latest_rows=LATEST_ROWS,
        town_row=TOWN_ROW,
    )
    client = client_factory(db)
    bodies = [_search(client, town="virovitica") for _ in range(3)]
    assert bodies[0] == bodies[1] == bodies[2]


# --------------------------------------------------------------------------
# 5. cjena-hr #803 — decoration/accessory markers + key order (S2).
#    Measured 2026-12-08 on the :3210 demo, q=jaja&town=pazin: the top 3
#    were egg-decoration stickers / coloured-egg set / egg dye (the only
#    PRICED "jaja" items in Pazin) while real table eggs ranked #5-13, all
#    unpriced. q=kruh in Umag (#802, same class): "NOŽ ZA KRUH" above real
#    bread. New tests only; the sections above are untouched apart from the
#    two tests that pinned the OLD #128 tradeoff this fix inverts (marked
#    #803 in their docstrings).
# --------------------------------------------------------------------------


def test_803_markers_demote_decorations_and_accessories():
    """The #803 marker additions demote the exact names measured on the
    demo: egg decorations/dyes/coloured-egg sets and bread accessories."""
    from service.routers.v2 import _payload_accessory_demoted

    assert _payload_accessory_demoted({"name": "DEKOR. NALJEPNICE EM OJI JAJA"})
    assert _payload_accessory_demoted({"name": "BOJA ZA JAJA"})
    assert _payload_accessory_demoted({"name": "JAJA SET U BOJI 6 KOM"})
    assert _payload_accessory_demoted({"name": "DEKOR. SET JAJA NATUR"})
    assert _payload_accessory_demoted({"name": "NOŽ ZA KRUH"})
    assert _payload_accessory_demoted({"name": "KOŠARA ZA KRUH"})
    assert _payload_accessory_demoted({"name": "KUTIJA ZA KRUH"})
    # Real staples are NOT demoted by the new markers.
    assert not _payload_accessory_demoted({"name": "Jaja"})
    assert not _payload_accessory_demoted({"name": "JAJA 12/1"})
    assert not _payload_accessory_demoted({"name": "FIT KRUH 420g"})
    # Word boundaries hold: marker letters inside a longer word do not match.
    assert not _payload_accessory_demoted({"name": "KOSARICA SIR"})


def test_803_query_guard_exempts_new_markers():
    """The #218 query-aware guard also covers the new markers: a search FOR
    the marker word itself (q="boja", q="set", q="noz") must not demote on
    that marker. (Other markers still apply per the documented #218
    tradeoff — e.g. a leftover "za" — so the names here carry no others.)"""
    from service.routers.v2 import _payload_accessory_demoted

    # q="boja": "boja" is part of the query -> exempt; no other marker hits.
    assert not _payload_accessory_demoted({"name": "BOJA 1 KOM"}, "boja")
    # q="set": "set" exempt; "BOJI" is not the marker "boja" (word match).
    assert not _payload_accessory_demoted({"name": "JAJA SET U BOJI 6 KOM"}, "set")
    # q="noz": "noz" exempt, no other marker in the name.
    assert not _payload_accessory_demoted({"name": "NOŽ 1/1"}, "noz")
    # Control: without the query guard the same names demote.
    assert _payload_accessory_demoted({"name": "BOJA 1 KOM"})
    assert _payload_accessory_demoted({"name": "NOŽ 1/1"})


def test_803_pazin_reproduction_real_eggs_above_decorations():
    """Unit-level reproduction of the issue case: with town=pazin the only
    PRICED "jaja" items are decorations/dyes; the real table eggs are
    unpriced. After the fix the real eggs rank first (names in SQL
    similarity order preserved within each group)."""
    from service.routers.v2 import _apply_town_relevance_tiering

    def p(name, price, price_date=None):
        chain = (
            []
            if price is None
            else [{"n_stores": 1, "min_price": price, "price_date": price_date}]
        )
        return {"name": name, "chains": chain}

    d = "2026-12-08"
    rows = [
        # SQL similarity order as returned by the endpoint:
        p("DEKOR. NALJEPNICE EM OJI JAJA", 1.99, d),  # priced decoration
        p("JAJA SET U BOJI 6 KOM", 4.99, d),  # priced coloured-egg set
        p("BOJA ZA JAJA", 0.25, d),  # priced egg dye
        p("Jaja", None),  # real table eggs, UNPRICED in Pazin
        p("JAJA 12/1", None),
        p('JAJA "M" 10/1', None),
    ]
    out = _apply_town_relevance_tiering(rows, "jaja")
    names = [p["name"] for p in out]
    assert names[:3] == ["Jaja", "JAJA 12/1", 'JAJA "M" 10/1'], names
    # The decorations sink below, cheapest accessory first among them.
    assert names[3:] == [
        "BOJA ZA JAJA",
        "DEKOR. NALJEPNICE EM OJI JAJA",
        "JAJA SET U BOJI 6 KOM",
    ]


def test_803_kruh_accessories_sink_below_unpriced_bread():
    """#802/#803 kruh case: bread accessories (knife, basket, box) sink
    below real bread even when priced; real bread keeps similarity order."""
    from service.routers.v2 import _apply_town_relevance_tiering

    d = "2026-12-08"
    rows = [
        {"name": "FIT KRUH 420g", "chains": [{"min_price": 1.60, "price_date": d}]},
        {"name": "NOŽ ZA KRUH", "chains": [{"min_price": 3.85, "price_date": d}]},
        {"name": "KOŠARA ZA KRUH", "chains": []},
        {"name": "PEKA KRUH", "chains": []},
        {"name": "KRUH STARI", "chains": []},
    ]
    out = _apply_town_relevance_tiering(rows, "kruh")
    assert [p["name"] for p in out] == [
        "FIT KRUH 420g",  # real bread, priced
        "PEKA KRUH",  # real bread, unpriced (similarity order)
        "KRUH STARI",
        "NOŽ ZA KRUH",  # accessories sink below every non-demoted row
        "KOŠARA ZA KRUH",
    ]


def test_803_live_pazin_jaja_real_eggs_in_top3(live_dsn, monkeypatch):
    """#803 acceptance against the LIVE cjena DB: q=jaja&town=pazin — the
    top 3 results are real table eggs (no decoration/dye name), and no
    non-demoted priced row appears below an unpriced one. Skipped when the
    live DB is unreachable OR the live DB has no Pazin mapping (the CI
    seed carries Zagreb/Virovitica/Varaždin only — same gating pattern as
    the live_dsn fixture: the synthetic proof carries CI)."""
    import service.routers.v2 as v2mod
    from service.db.ro import ReadOnlyDatabase

    async def run():
        db = ReadOnlyDatabase(live_dsn, statement_timeout_ms=2000)
        await db.connect()
        try:
            monkeypatch.setattr(v2mod, "_v2db", lambda: db)
            ids = await v2mod._search_matched_product_ids("jaja", 20, None, True)
            products = await v2mod._build_products_response(
                [pid for pid, _ in ids], SEARCH_DATE, "pazin", None, False
            )
            return v2mod._apply_town_relevance_tiering(products, "jaja")
        finally:
            await db.close()

    try:
        tiered = asyncio.run(run())
    except HTTPException as exc:  # noqa: PERF203 - skip on missing town
        if exc.status_code == 404:
            pytest.skip("live cjena DB has no 'pazin' town mapping (CI seed)")
        raise
    top3 = [p["name"].upper() for p in tiered[:3]]
    banned = ("DEKOR", "BOJA", "NALJEPNICE", "SET U BOJI")
    for name in top3:
        assert not any(b in name for b in banned), (
            f"q=jaja&town=pazin: decoration/dye in top 3: {top3}"
        )
    # At least one real table egg must be in the top 3.
    assert any("JAJA" in n for n in top3), f"no eggs in top 3: {top3}"
    # Criterion-3 invariant (#803 amendment): no non-demoted priced row
    # below an unpriced one.
    seen_unpriced = False
    for i, p in enumerate(tiered):
        priced = any(ch.get("min_price") is not None for ch in p.get("chains", []))
        if not priced:
            seen_unpriced = True
        elif seen_unpriced and not v2mod._payload_accessory_demoted(p, "jaja"):
            pytest.fail(
                f"q=jaja&town=pazin: non-demoted priced #{i + 1} below unpriced"
            )


def test_equal_relevance_and_price_use_ean_as_final_tiebreak():
    from service.routers.v2 import _apply_town_relevance_tiering

    a = {**_payload("KAVA MLJEVENA", 2.0), "ean": "3850000000001", "_search_tier": 4}
    b = {**_payload("KAVA U ZRNU", 2.0), "ean": "3850000000002", "_search_tier": 4}
    assert _apply_town_relevance_tiering([b, a], "kava") == [a, b]
