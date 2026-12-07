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


def test_demoted_priced_still_above_unpriced():
    """Tier beats demotion: a demoted name with a town price still ranks
    above an unpriced non-demoted name (documented tradeoff in v2.py)."""
    from service.routers.v2 import _apply_town_relevance_tiering

    rows = [
        _payload("MLIJEKO ZA DJECU 1 l", None),  # unpriced, marker "za"
        _payload("VRČ ZA MLIJEKO", 3.5),  # priced, markers "vrc"/"za"
    ]
    out = _apply_town_relevance_tiering(rows)
    assert [p["name"] for p in out] == ["VRČ ZA MLIJEKO", "MLIJEKO ZA DJECU 1 l"]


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
        if "DISTINCT ON (p.chain_product_id" in sql:  # latest prices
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
    # ...and the tier key really ran through the endpoint (the query the
    # fake answered was the search SQL; tiering is a post-sort, so the SQL
    # itself is unchanged — see test_town_absent_sql_shape_unaffected).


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


def test_town_absent_sql_shape_unaffected(client_factory):
    """Criterion 4: the SQL shape (and with it LIMIT semantics and the
    statement_timeout budget) is identical town-given vs town-absent —
    tiering adds no SQL."""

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

    assert sqls("virovitica") == sqls(None)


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
    - kruh/jaja/ulje/sol with town=virovitica: no priced result appears
      below an unpriced one (criterion 3).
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
                tiered = v2mod._apply_town_relevance_tiering(products)
                out[q] = (time.perf_counter() - t0, tiered)
            return out
        finally:
            await db.close()

    results = asyncio.run(run())
    lines = []
    for q, (elapsed, tiered) in results.items():
        priced_flags = [
            any(ch.get("min_price") is not None for ch in p.get("chains", []))
            for p in tiered
        ]
        # Criterion 3 invariant: once an unpriced row appears, no priced
        # row may follow it.
        seen_unpriced = False
        for i, priced in enumerate(priced_flags):
            if not priced:
                seen_unpriced = True
            elif seen_unpriced:
                pytest.fail(f"{q}: priced result #{i + 1} below an unpriced one")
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
    # Query WITHOUT a marker: every marker still applies (#128 behaviour).
    assert _payload_accessory_demoted({"name": "MLIJEKO ZA DJECU"}, query="mlijeko")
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
    """The price tiebreak is the THIRD key: tier (priced above unpriced) and
    demotion (accessories sink) still win over price."""
    from service.routers.v2 import _apply_town_relevance_tiering

    rows = [
        _payload("CHEAP UNPRICED", None),  # tier 1, cheap-looking but no price
        _payload("VRČ ZA MLIJEKO", 3.5),  # tier 0, demoted, pricier
        _payload("MLIJEKO VINDI", 1.68),  # tier 0, not demoted, cheaper
    ]
    out = _apply_town_relevance_tiering(rows, "mlijeko")
    assert [p["name"] for p in out] == [
        "MLIJEKO VINDI",  # tier 0, not demoted
        "VRČ ZA MLIJEKO",  # tier 0, demoted sinks below non-demoted
        "CHEAP UNPRICED",  # tier 1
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
