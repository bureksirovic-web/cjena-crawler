"""POST /v2/basket/lines tests — cjena-hr #278 (generic-line compare).

Offline by construction: every test fakes the v2 pool
(``service.routers.v2._v2db``) and the two price/match helpers
(``_search_matched_product_ids``, ``_latest_prices``), so the whole contract
is provable WITHOUT a database — the same pattern as
tests/test_api_basket.py::test_basket_boundary_offline_fake_db.

Covered (contract comment 7493017093, FROZEN):
- line validation: 422 field-level errors (amount, unit, qty, both/neither
  of query/ean, > 50 lines);
- the F3 relevance whitelist: "mlijeko" matches "MLIJEKO 2,4 L" but NOT
  "ČOKOLADA S MLIJEKOM" / "MLIJEČNI NAPITAK" / "VRČ ZA MLIJEKO";
- unit pricing: retail pack price × purchasable pack count;
- missing lines are never dropped (missing: true, price: null);
- EAN lines bypass the guard; unknown EANs reported, not fatal;
- ambiguous: <= 3 suggestions per unpinned line with >= 2 eligible
  candidates; single-candidate lines are not ambiguous;
- ranking: complete stores only, total asc (F7);
- split: F8 threshold — offered only when saving >= max(€2.00, 5 % of the
  best single total), else null; completion claims exempt.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from decimal import Decimal
from urllib.parse import urlsplit

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import service.basket_lines as bl
import service.routers.v2 as v2mod
from service.config import settings
from service.db.ro import ReadOnlyDatabase
from service.ratelimit import SlidingWindowRateLimiter
from tests._db_provision import _pg
from tests.crawler.store import test_pivac
from tests.test_town_offers_264 import (
    FAR_ONLY,
    LOCAL_OIL,
    OIL,
    PAPRIKA,
    offers_db,  # noqa: F401  (fixture reuse, cjena-crawler#275)
)

pivac_products = test_pivac.products


# ---------------------------------------------------------------------------
# Pure validation tests (no DB, no HTTP)
# ---------------------------------------------------------------------------


def test_validate_lines_defaults_and_ean():
    parsed = bl._validate_lines(
        [
            {"query": "mlijeko"},  # amount defaults to 1, no unit
            {"query": "ulje", "amount": 1, "unit": "l"},
            {"ean": "3858881320017", "qty": 2},
            {"ean": "3858881320017"},  # qty defaults to 1
        ]
    )
    assert isinstance(parsed[0], bl.QueryLine)
    assert parsed[0].amount == Decimal(1)
    assert parsed[0].unit is None
    assert parsed[0].family is None
    assert isinstance(parsed[1], bl.QueryLine)
    assert parsed[1].unit == "l"
    assert parsed[1].family is v2mod.QuantityFamily.VOLUME
    assert isinstance(parsed[2], bl.EanLine)
    assert parsed[2].ean == "3858881320017"
    assert parsed[2].qty == 2
    assert isinstance(parsed[3], bl.EanLine)
    assert parsed[3].qty == 1


@pytest.mark.parametrize(
    "lines",
    [
        [{"query": "mlijeko", "amount": "two"}],  # amount not a number
        [{"query": "mlijeko", "amount": 0}],  # amount <= 0
        [{"query": "mlijeko", "unit": "par"}],  # unknown unit token
        [{"query": "mlijeko", "unit": 5}],  # unit not a string
        [{"query": ""}],  # empty query
        [{"query": "mlijeko", "ean": "123"}],  # both query and ean
        [{}],  # neither query nor ean
        ["mlijeko"],  # line not an object
        [{"ean": "123", "qty": 1.5}],  # qty not an integer
        [{"ean": "123", "qty": 0}],  # qty below range
        [{"ean": "123", "qty": 1000}],  # qty above MAX_LINE_QTY
        [{"ean": ""}],  # empty ean
    ],
)
def test_validate_lines_field_errors(lines):
    with pytest.raises(bl.LineValidationError) as exc:
        bl._validate_lines(lines)
    errors = exc.value.errors
    assert errors, "expected at least one field-level error"
    for err in errors:
        assert "loc" in err and "msg" in err
        assert err["loc"][0] == "lines"


def test_validate_lines_over_bound():
    with pytest.raises(bl.LineValidationError) as exc:
        bl._validate_lines([{"query": f"q{i}"} for i in range(bl.MAX_LINES + 1)])
    assert exc.value.errors[0]["loc"] == ["lines"]


# ---------------------------------------------------------------------------
# Relevance whitelist — the contract's worked example
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "name,expected",
    [
        ("MLIJEKO 2,4 L", True),  # whole word "mlijeko" present
        ("DAVA MLIJEKO 2,4 L", True),  # brand prefix does not matter
        ("ČOKOLADA S MLIJEKOM", False),  # "mlijekom" != "mlijeko"
        ("MLIJEČNI NAPITAK", False),  # "mlijecni" != "mlijeko"
        ("Mlijeko cijelo", True),  # case folded; whole word present
        # Boso abbreviates milk to "mlije" (cjena-hr#1142, regression #1235)
        ("MLIJE DUKAT 1 l TRAJ.2,8% PET", True),  # whole word "mlije" present
        ("MLIJEVENA KAVA 500 G", False),  # "mljevena" != "mlije" (word boundary)
    ],
)
def test_word_whitelist(name, expected):
    assert bl._passes_word_whitelist(name, "mlijeko") is expected


# A1-BUCKETS#3 (crawler#309): bucket synonyms — strict whitelist tokens
# through _QUERY_NAMES only (requiredTokens wiring is deferred).
@pytest.mark.parametrize(
    "query,name,expected",
    [
        # "mlijeko 2,8" — the fat percentage is a protected token
        ("mlijeko 2,8", "MILBONA TRAJNO MLIJEKO 2,8% 1L", True),
        ("mlijeko 2,8", "MLIJEKO 2.8% 1L", True),  # dot-decimal spelling
        ("mlijeko 2,8", "MLIJEKO 3,2% 1L", False),
        ("mlijeko 2,8", "MLIJEKO 8,2% 1L", False),  # digits reordered
        # Fix round (refuter): a bare "28%" must NOT satisfy "2,8" — the
        # separator is normalised (comma -> dot), not stripped, so "28" != "2.8".
        ("mlijeko 2,8", "MILBO 28% MLIJEKO", False),
        # "jaja m" — the size letter is a protected token
        ("jaja m", "JAJA L 10/1", False),
        ("jaja m", "JAJA VELIČINA M", True),
        # "brasno t-550" — the type number is a protected token
        ("brasno t-550", "BRAŠNO GLATKO 550", True),
        # Protected-token rule through the existing fallback mechanism: no
        # "mlijeko bez laktoze" entry exists in _QUERY_NAMES yet (adding one
        # is out of the verbatim-three scope), so the query's own words are
        # required in the name — a plain 2,8% milk must not pass.
        ("mlijeko bez laktoze 2,8", "MLIJEKO 2,8% 1L", False),
        ("mlijeko bez laktoze 2,8", "MLIJEKO BEZ LAKTOZE 2,8%", True),
    ],
)
def test_word_whitelist_bucket_synonyms(query, name, expected):
    assert bl._passes_word_whitelist(name, query) is expected


def test_accessory_guard():
    # "VRČ ZA MLIJEKO" carries the accessory marker "za" -> demoted for the
    # query "mlijeko" (the marker is not part of the query itself)
    assert bl._passes_accessory_guard("VRČ ZA MLIJEKO", "mlijeko") is False
    # #218: markers contained in the query itself are exempt — with the whole
    # phrase as query, both "vrc" and "za" are exempt -> not demoted
    assert bl._passes_accessory_guard("VRČ ZA MLIJEKO", "vrc za mlijeko") is True
    assert bl._passes_accessory_guard("MLIJEKO 2,4 L", "mlijeko") is True


# ---------------------------------------------------------------------------
# Split threshold (F8 / #147) — pure function
# ---------------------------------------------------------------------------


def test_split_offered_when_saving_beats_threshold():
    # best single = store 1 at 10.00; pair (1,2) = 5.00 -> saving 5.00
    # >= max(2.00, 0.50) -> offered
    prices = {1: {0: 5.00}, 2: {0: 6.00}}
    out = bl._compute_split(prices, 1, 10.00)
    assert out == {"store_a": 1, "store_b": 2, "total": 5.00, "saving": 5.00}


def test_split_null_when_saving_below_threshold():
    # best single = 10.00; pair saves 0.15 (the #147 live case) < max(2.00, 0.50)
    prices = {1: {0: 9.85}, 2: {0: 10.00}}
    out = bl._compute_split(prices, 1, 10.00)
    assert out is None


def test_split_null_when_no_pair_covers_every_line():
    prices = {1: {0: 5.00}, 2: {1: 6.00}}  # each covers one line only
    out = bl._compute_split(prices, 2, 10.00)
    assert out is None


def test_split_completion_claim_exempt():
    # no single store completes the list -> best single total is None ->
    # the covering pair is returned with saving: null (exempt, #147)
    prices = {1: {0: 5.00}, 2: {1: 6.00}}
    out = bl._compute_split(prices, 2, None)
    assert out == {"store_a": 1, "store_b": 2, "total": 11.00, "saving": None}


# ---------------------------------------------------------------------------
# End-to-end through the route (fake DB)
# ---------------------------------------------------------------------------


def _make_client(
    monkeypatch, town_row, stores, products, chain_products, prices, matches
):
    """Wire a FakeV2Db + helper stubs onto the v2 router and return a client.

    ``prices`` maps chain_product_id -> {store_id: eff_price or price-row fields};
    ``matches`` maps query -> [(product_id, score), ...] (search order).
    """

    class FakeV2Db:
        async def fetchrow(self, sql, *args):
            if "cjena.towns" in sql:
                return town_row if args[0] == town_row["slug"] else None
            return None

        async def fetch(self, sql, *args):
            if "cjena.store_town" in sql:
                return stores
            if "earth_box" in sql:
                radius, lat, lon = args
                assert (lat, lon) == (town_row["lat"], town_row["lon"])
                return [
                    store for store in stores if store.get("distance_m", 0) <= radius
                ]
            if "public.products" in sql and "ean = ANY" in sql:
                ean = args[0][0]
                return [p for p in products if p["ean"] == ean]
            if "public.products" in sql:
                ids = set(args[0])
                return [p for p in products if p["id"] in ids]
            if "public.chain_products" in sql:
                pids = set(args[0])
                return [cp for cp in chain_products if cp["product_id"] in pids]
            return []

    async def fake_matched(q, limit, chain_ids, fuzzy, **kwargs):
        return matches.get((q, fuzzy), matches.get(q, []))[:limit]

    async def fake_latest(cp_ids, date, store_ids, include_unavailable=False):
        rows = []
        for cp_id in cp_ids:
            for sid, price in prices.get(cp_id, {}).items():
                if store_ids is None or sid in store_ids:
                    fields = price if isinstance(price, dict) else {"eff_price": price}
                    rows.append({"chain_product_id": cp_id, "store_id": sid, **fields})
        return rows

    monkeypatch.setattr(v2mod, "_v2db", lambda: FakeV2Db())
    monkeypatch.setattr(v2mod, "_search_matched_product_ids", fake_matched)
    monkeypatch.setattr(v2mod, "_latest_prices", fake_latest)
    app = FastAPI()
    app.include_router(v2mod.router, prefix="/v2")
    return TestClient(app)


def test_endpoint_happy_path_whitelist_and_missing(monkeypatch):
    """The contract's worked example end to end.

    Town with two stores. Line 0 "mlijeko" requests two packs: store 1 prices
    "MLIJEKO 2,4 L" (2,40 € per pack, 4,80 € total) while store 2
    only carries the guard-rejected "ČOKOLADA S MLIJEKOM" and the accessory
    "VRČ ZA MLIJEKO" -> store 2's line 0 is missing, never dropped. Line 1
    "kruh" is missing everywhere. The EAN line bypasses the guard.
    """
    town = {"id": 1, "slug": "fakestown", "name": "Fakestown", "lat": 45.0, "lon": 18.0}
    stores = [
        {
            "store_id": 1,
            "chain_code": "lidl",
            "store_code": "S1",
            "address": "Ulica 1",
            "lat": 45.0,
            "lon": 18.0,
        },
        {
            "store_id": 2,
            "chain_code": "spar",
            "store_code": "S2",
            "address": "Ulica 2",
            "lat": 45.1,
            "lon": 18.1,
        },
    ]
    products = [
        {"id": 10, "ean": "111", "name": None},  # MLIJEKO 2,4 L (name on cp)
        {"id": 20, "ean": "222", "name": None},  # ČOKOLADA S MLIJEKOM
        {"id": 30, "ean": "333", "name": None},  # VRČ ZA MLIJEKO
        {"id": 40, "ean": "444", "name": None},  # KRUH
    ]
    chain_products = [
        {
            "id": 100,
            "product_id": 10,
            "code": "c10",
            "name": "MLIJEKO 2,4 L",
            "unit": "L",
            "quantity": "2,4",
        },
        {
            "id": 200,
            "product_id": 20,
            "code": "c20",
            "name": "ČOKOLADA S MLIJEKOM",
            "unit": "kg",
            "quantity": "0,2",
        },
        {
            "id": 300,
            "product_id": 30,
            "code": "c30",
            "name": "VRČ ZA MLIJEKO",
            "unit": "ml",
            "quantity": "250",
        },
        {
            "id": 400,
            "product_id": 40,
            "code": "c40",
            "name": "KRUH",
            "unit": "kg",
            "quantity": "0,5",
        },
    ]
    prices = {
        100: {1: Decimal("2.40")},  # store 1: milk 2,40 € / 2,4 l -> 1,00 €/l
        200: {2: Decimal("3.00")},  # store 2: chocolate (guard-rejected)
        300: {2: Decimal("1.50")},  # store 2: pitcher (accessory-demoted)
        # bread (cp 400) has NO price row anywhere -> missing in every store
    }
    matches = {"mlijeko": [(10, 0.9), (20, 0.5), (30, 0.4)], "kruh": [(40, 0.8)]}
    client = _make_client(
        monkeypatch, town, stores, products, chain_products, prices, matches
    )

    r = client.post(
        "/v2/basket/lines",
        json={
            "town": "fakestown",
            "lines": [
                {"query": "mlijeko", "amount": 2},
                {"query": "kruh"},
            ],
        },
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["town"] == "fakestown"
    assert body["town_name"] == "Fakestown"

    by_id = {s["store_id"]: s for s in body["stores"]}
    s1, s2 = by_id[1], by_id[2]

    # store 1: milk priced 2,40 €/pack × 2 = 4,80 €; bread missing (no price row)
    line0 = s1["lines"][0]
    assert line0["line"] == 0
    assert line0["query"] == "mlijeko"
    assert line0["missing"] is False
    assert line0["chosen"]["name"] == "MLIJEKO 2,4 L"
    assert line0["chosen"]["unit_price"] == "1,00 €/l"
    assert line0["chosen"]["pack"] == "2,4 l"
    assert line0["price"] == 4.8
    assert line0["pack_count"] == 2
    assert s1["lines"][1]["missing"] is True
    assert s1["lines"][1]["chosen"] is None
    assert s1["lines"][1]["price"] is None
    assert s1["complete"] is False
    assert s1["missing_count"] == 1
    assert s1["total"] is None

    # store 2: milk line MISSING (only guard-rejected candidates priced)
    assert s2["lines"][0]["missing"] is True
    assert s2["missing_count"] == 2
    assert s2["total"] is None

    # ranking: complete stores only -> none complete here
    assert body["ranking"] == []
    # split: no pair covers both lines (store 1 lacks nothing? bread is
    # missing everywhere) -> null
    assert body["split"] is None
    assert s1["missing"] == [1]
    assert body["ambiguous"] == [{"line": 1, "query": "kruh", "suggestions": []}]
    assert body["unknown_eans"] == []


def test_endpoint_1235_drenje_abbreviated_milk_resolves(monkeypatch):
    """Regression #1235: Boso's abbreviated milk answers a "mlijeko" line.

    The live Drenje case: POST /v2/basket-lines/?town=drenje-2 with
    mlijeko×2, kruh×1 and a nonsense line must select Boso's
    "MLIJE DUKAT 1 l TRAJ.2,8% PET" (EAN 3850354006053, €0.90) and mark
    ONLY the nonsense line missing. Before the "mlije" name alias the milk
    line came back missing with zero suggestions (missing == [0, 2]).
    """
    town = {"id": 1, "slug": "drenje-2", "name": "Drenje", "lat": 45.6, "lon": 17.65}
    stores = [
        {
            "store_id": 1,
            "chain_code": "boso",
            "store_code": "DRENJE",
            "address": "LJ. GAJA 23",
            "lat": 45.6,
            "lon": 17.65,
        },
    ]
    products = [
        {"id": 10, "ean": "3850354006053", "name": None},  # MLIJE DUKAT PET
        {"id": 40, "ean": "444", "name": None},  # KRUH
    ]
    chain_products = [
        {
            "id": 100,
            "product_id": 10,
            "code": "c10",
            "name": "MLIJE DUKAT 1 l TRAJ.2,8% PET",
            "unit": "L",
            "quantity": "1",
        },
        {
            "id": 400,
            "product_id": 40,
            "code": "c40",
            "name": "KRUH",
            "unit": "kg",
            "quantity": "0,5",
        },
    ]
    prices = {
        100: {1: Decimal("0.90")},  # Boso Drenje: 0,90 € per 1 l PET
        400: {1: Decimal("0.60")},  # Boso Drenje: 0,60 € loaf
    }
    matches = {"mlijeko": [(10, 0.9)], "kruh": [(40, 0.8)]}
    client = _make_client(
        monkeypatch, town, stores, products, chain_products, prices, matches
    )

    r = client.post(
        "/v2/basket-lines/?town=drenje-2",
        json={
            "lines": [
                {"query": "mlijeko", "amount": 2},
                {"query": "kruh", "amount": 1},
                {"query": "zzznepostojeciartikl", "amount": 1},
            ]
        },
    )
    assert r.status_code == 200, r.text
    body = r.json()

    (store,) = body["stores"]
    # Only the deliberately unfindable line is missing (was [0, 2]).
    assert store["missing"] == [2]
    assert store["missing_count"] == 1

    milk = store["lines"][0]
    assert milk["missing"] is False
    assert milk["chosen"]["ean"] == "3850354006053"
    assert milk["chosen"]["name"] == "MLIJE DUKAT 1 l TRAJ.2,8% PET"
    assert milk["price"] == 1.8  # 0,90 € × 2 packs
    assert milk["pack_count"] == 2

    kruh = store["lines"][1]
    assert kruh["missing"] is False
    assert kruh["price"] == 0.6

    zzz = store["lines"][2]
    assert zzz["missing"] is True
    assert zzz["chosen"] is None
    assert zzz["price"] is None

    # The milk and bread lines each had exactly one candidate -> not
    # ambiguous; the nonsense line is listed with empty suggestions.
    assert body["ambiguous"] == [
        {"line": 2, "query": "zzznepostojeciartikl", "suggestions": []}
    ]
    assert body["unknown_eans"] == []


def test_endpoint_ambiguous_and_ean_lines(monkeypatch):
    """Ambiguity: a query line with >= 2 eligible candidates priced in town
    carries <= 3 suggestions. EAN lines bypass the guard (the product is
    priced even when its name would fail the whitelist) and unknown EANs are
    reported, not fatal."""
    town = {"id": 1, "slug": "fakestown", "name": "Fakestown", "lat": 45.0, "lon": 18.0}
    stores = [
        {
            "store_id": 1,
            "chain_code": "lidl",
            "store_code": "S1",
            "address": "Ulica 1",
            "lat": 45.0,
            "lon": 18.0,
        },
    ]
    products = [
        {"id": 10, "ean": "111", "name": None},
        {"id": 11, "ean": "112", "name": None},
        {"id": 12, "ean": "113", "name": None},
        {"id": 13, "ean": "114", "name": None},
        {"id": 99, "ean": "999", "name": None},  # pinned by EAN; name fails whitelist
    ]
    chain_products = [
        {
            "id": 100,
            "product_id": 10,
            "code": "c10",
            "name": "MLIJEKO 2,4 L",
            "unit": "L",
            "quantity": "2,4",
        },
        {
            "id": 110,
            "product_id": 11,
            "code": "c11",
            "name": "MLIJEKO 1 L",
            "unit": "L",
            "quantity": "1",
        },
        {
            "id": 120,
            "product_id": 12,
            "code": "c12",
            "name": "MLIJEKO 0,5 L",
            "unit": "L",
            "quantity": "0,5",
        },
        {
            "id": 130,
            "product_id": 13,
            "code": "c13",
            "name": "ČOKOLADA S MLIJEKOM",
            "unit": "kg",
            "quantity": "0,2",
        },
        {
            "id": 990,
            "product_id": 99,
            "code": "c99",
            "name": "ČOKOLADA S MLIJEKOM",
            "unit": "kg",
            "quantity": "0,1",
        },
    ]
    prices = {
        100: {1: Decimal("2.40")},
        110: {1: Decimal("1.10")},
        120: {1: Decimal("0.60")},
        130: {1: Decimal("3.00")},  # guard-rejected for "mlijeko"
        990: {1: Decimal("1.00")},  # EAN line: priced despite the name
    }
    matches = {
        "mlijeko": [(10, 0.9), (11, 0.8), (12, 0.7), (13, 0.5)],
    }
    client = _make_client(
        monkeypatch, town, stores, products, chain_products, prices, matches
    )

    r = client.post(
        "/v2/basket/lines",
        json={
            "town": "fakestown",
            "lines": [
                {"query": "mlijeko"},
                {"ean": "999", "qty": 2},
                {"ean": "0000000000000"},  # unknown
            ],
        },
    )
    assert r.status_code == 200, r.text
    body = r.json()

    # ambiguous: 3 eligible candidates priced (<= 3 suggestions), in
    # relevance order; the chocolate is excluded.
    assert len(body["ambiguous"]) == 1
    amb = body["ambiguous"][0]
    assert amb["line"] == 0
    assert amb["query"] == "mlijeko"
    assert [s["name"] for s in amb["suggestions"]] == [
        "MLIJEKO 2,4 L",
        "MLIJEKO 1 L",
        "MLIJEKO 0,5 L",
    ]

    # EAN line: bypasses the guard — chosen even though the name would fail
    # the whitelist; price = eff × qty = 1,00 × 2 = 2,00
    ean_line = body["stores"][0]["lines"][1]
    assert ean_line["missing"] is False
    assert ean_line["chosen"]["ean"] == "999"
    assert ean_line["price"] == 2.0

    # unknown EAN reported, line missing, not fatal
    assert body["unknown_eans"] == ["0000000000000"]
    assert body["stores"][0]["lines"][2]["missing"] is True


def test_endpoint_ranking_and_split(monkeypatch):
    """Ranking: complete stores only, total asc. Split: offered only when the
    saving beats max(€2.00, 5 % of the best single total)."""
    town = {"id": 1, "slug": "fakestown", "name": "Fakestown", "lat": 45.0, "lon": 18.0}
    stores = [
        {
            "store_id": 1,
            "chain_code": "lidl",
            "store_code": "S1",
            "address": "Ulica 1",
            "lat": 45.0,
            "lon": 18.0,
        },
        {
            "store_id": 2,
            "chain_code": "spar",
            "store_code": "S2",
            "address": "Ulica 2",
            "lat": 45.0,
            "lon": 18.0,
        },
        {
            "store_id": 3,
            "chain_code": "konza",
            "store_code": "S3",
            "address": "Ulica 3",
            "lat": 45.0,
            "lon": 18.0,
        },
    ]
    products = [
        {"id": 10, "ean": "111", "name": None},
        {"id": 20, "ean": "222", "name": None},
    ]
    chain_products = [
        {
            "id": 100,
            "product_id": 10,
            "code": "c10",
            "name": "MLIJEKO 1 L",
            "unit": "L",
            "quantity": "1",
        },
        {
            "id": 200,
            "product_id": 20,
            "code": "c20",
            "name": "KRUH 1 kg",
            "unit": "kg",
            "quantity": "1",
        },
    ]
    # store 1: milk 2.00 + bread 1.00 = 3.00 (complete)
    # store 2: milk 1.00 + bread 2.50 = 3.50 (complete)
    # store 3: milk 3.00 only (incomplete -> never ranked)
    prices = {
        100: {1: Decimal("2.00"), 2: Decimal("1.00"), 3: Decimal("3.00")},
        200: {1: Decimal("1.00"), 2: Decimal("2.50")},
    }
    matches = {"mlijeko": [(10, 0.9)], "kruh": [(20, 0.9)]}
    client = _make_client(
        monkeypatch, town, stores, products, chain_products, prices, matches
    )

    r = client.post(
        "/v2/basket/lines",
        json={
            "town": "fakestown",
            "lines": [{"query": "mlijeko"}, {"query": "kruh"}],
        },
    )
    assert r.status_code == 200, r.text
    body = r.json()

    # ranking: complete stores only, total asc
    assert body["ranking"] == [
        {"store_id": 1, "total": 3.0},
        {"store_id": 2, "total": 3.5},
    ]
    # best single = 3.00; best pair = store2 milk 1.00 + store1 bread 1.00
    # = 2.00 -> saving 1.00 < max(2.00, 0.15) -> null (F8 threshold)
    assert body["split"] is None


def test_endpoint_split_offered_when_saving_big(monkeypatch):
    """Split IS offered when the saving beats the threshold."""
    town = {"id": 1, "slug": "fakestown", "name": "Fakestown", "lat": 45.0, "lon": 18.0}
    stores = [
        {
            "store_id": 1,
            "chain_code": "lidl",
            "store_code": "S1",
            "address": "Ulica 1",
            "lat": 45.0,
            "lon": 18.0,
        },
        {
            "store_id": 2,
            "chain_code": "spar",
            "store_code": "S2",
            "address": "Ulica 2",
            "lat": 45.0,
            "lon": 18.0,
        },
    ]
    products = [
        {"id": 10, "ean": "111", "name": None},
        {"id": 20, "ean": "222", "name": None},
    ]
    chain_products = [
        {
            "id": 100,
            "product_id": 10,
            "code": "c10",
            "name": "MLIJEKO 1 L",
            "unit": "L",
            "quantity": "1",
        },
        {
            "id": 200,
            "product_id": 20,
            "code": "c20",
            "name": "KRUH 1 kg",
            "unit": "kg",
            "quantity": "1",
        },
    ]
    # store 1: milk 8.00 + bread 1.00 = 9.00; store 2: milk 1.00 + bread 6.00
    # = 7.00. Best single 7.00; pair = 1.00 + 1.00 = 2.00 -> saving 5.00
    # >= max(2.00, 0.35) -> offered.
    prices = {
        100: {1: Decimal("8.00"), 2: Decimal("1.00")},
        200: {1: Decimal("1.00"), 2: Decimal("6.00")},
    }
    matches = {"mlijeko": [(10, 0.9)], "kruh": [(20, 0.9)]}
    client = _make_client(
        monkeypatch, town, stores, products, chain_products, prices, matches
    )

    r = client.post(
        "/v2/basket/lines",
        json={
            "town": "fakestown",
            "lines": [{"query": "mlijeko"}, {"query": "kruh"}],
        },
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["split"] == {"store_a": 1, "store_b": 2, "total": 2.0, "saving": 5.0}


def test_endpoint_422_and_404(monkeypatch):
    town = {"id": 1, "slug": "fakestown", "name": "Fakestown", "lat": 45.0, "lon": 18.0}
    stores = [
        {
            "store_id": 1,
            "chain_code": "lidl",
            "store_code": "S1",
            "address": "Ulica 1",
            "lat": 45.0,
            "lon": 18.0,
        },
    ]
    client = _make_client(monkeypatch, town, stores, [], [], {}, {})

    # malformed line -> 422 with field-level errors
    r = client.post(
        "/v2/basket/lines",
        json={"town": "fakestown", "lines": [{"query": "mlijeko", "amount": "abc"}]},
    )
    assert r.status_code == 422
    detail = r.json()["detail"]
    assert any(e["loc"] == ["lines", 0, "amount"] for e in detail)

    # unknown town -> 404
    r = client.post(
        "/v2/basket/lines", json={"town": "nowhere", "lines": [{"query": "x"}]}
    )
    assert r.status_code == 404

    # empty lines -> 422 from pydantic (min_length=1)
    r = client.post("/v2/basket/lines", json={"town": "fakestown", "lines": []})
    assert r.status_code == 422

    # missing town -> 422 from pydantic
    r = client.post("/v2/basket/lines", json={"lines": [{"query": "x"}]})
    assert r.status_code == 422


def test_alias_radius_uses_canonical_pack_and_converts_grams(monkeypatch):
    town = {"id": 1, "slug": "fakestown", "name": "Fakestown", "lat": 45.0, "lon": 18.0}
    stores = [
        {"store_id": 1, "chain_code": "lidl", "distance_m": 800},
        {"store_id": 2, "chain_code": "spar", "distance_m": 1300},
    ]
    products = [{"id": 10, "ean": "111"}]
    chain_products = [
        {
            "id": 100,
            "product_id": 10,
            "name": "BRAŠNO 500 g",
            "quantity": "500",
            "unit": "kg",
        },
        {
            "id": 200,
            "product_id": 10,
            "name": "BRAŠNO 25 kg",
            "quantity": "25",
            "unit": "kg",
        },
    ]
    prices = {100: {1: Decimal("1.40"), 2: Decimal("0.90")}, 200: {1: Decimal("2.50")}}
    client = _make_client(
        monkeypatch,
        town,
        stores,
        products,
        chain_products,
        prices,
        {"brašno": [(10, 0.9)]},
    )
    response = client.post(
        "/v2/basket-lines/?town=fakestown&radius_km=1",
        json={"lines": [{"query": "brašno", "amount": 500, "unit": "g"}]},
    )
    assert response.status_code == 200
    data = response.json()
    assert data["radius_km"] == 1
    assert data["ranking"] == [{"store_id": 1, "total": 1.40}]
    assert data["stores"][0]["lines"][0]["chosen"]["pack"] == "0,5 kg"
    assert (
        client.post(
            "/v2/basket-lines/?town=fakestown&radius_km=51",
            json={"lines": [{"query": "brašno"}]},
        ).status_code
        == 422
    )


@pytest.mark.parametrize(
    ("query", "name"),
    [
        ("jaja", "JAJA U VREĆI 12/1 4B"),
        ("ulje", "MOTORNO ULJE STIHL 1 L"),
        ("toaletni papir", "VLAŽNI TOALET.PAPIR 40 KOM"),
    ],
)
def test_generic_staples_exclude_accessories_and_other_products(query, name):
    assert not bl._passes_accessory_guard(name, query)


# ---------------------------------------------------------------------------
# cjena-hr #1150 (S1): seasonal egg decorations are not edible-grocery
# candidates. Measured 2026-12-10 on e2e-rerun-20261210/shard2 S27-B: the
# Popis compare line "jaja 10 kom" was filled with "JAJA U KUTIJI PLAVA
# 12/1" (Kenty decorative egg carton, product_id 90705760, EAN
# 3850334036728, 0,01 €/pack) and the ranking declared that store cheapest.
# The #803 whole-word markers missed the inflected/abbreviated decoration
# vocabulary ("kutiji" != "kutija"); the query-scoped prefix stems in
# v2.py::_EGG_DECORATION_RE close the gap.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "name",
    [
        # the exact offender from the issue evidence
        "JAJA U KUTIJI PLAVA 12/1",
        # the measured Kenty / other-brand decoration family (2026-12-06
        # dedupe corpus) that shares the offender's vocabulary
        "JAJA U KUTIJI MINT 12/1",
        "JAJA U JAJU MINT 12/1",
        "JAJA U JAJU PRUG 3B 12/1",
        "JAJA NA ŠTAPIĆU KARO 6/1",
        "JAJA STAKLENA 6/1",
        "JAJA USKRŠNJA U KUTIJI 6CM",
        "JAJA U TUBI 6/1 6CM",
        "DRŽAČ ZA JAJA ZEKo",
        "TANJUR ZA JAJA",
        "DEKORACIJA ZA JAJA",
        "UKRAS JAJA",
        "JAJA DEKO SET 6CM",
        "LED SVJETLA USKRŠNA JAJA",
    ],
)
def test_1150_egg_decorations_fail_the_accessory_guard(name):
    assert not bl._passes_accessory_guard(name, "jaja")


@pytest.mark.parametrize(
    "name",
    [
        # real table-egg names from the same corpus — none may be demoted
        "JAJA 10/1 NADALINA",
        "JAJA A 10/1 VRANA",
        "JAJA A BIO MOJE JUTRO 6/1",
        "JAJA A KL.RAZRED L 10/1 GALA",
        "JAJA BIO 6/1 VITA-E",
        "JAJA KONZ. 10/1 PETRIČEVIĆ",
        "JAJA SVJEŽA M 10/1 PODNI UZGOJ GALOV",
        "DERIFAJ JAJA A KLASA L 10/1",
        "JAJA 12/1",
        'JAJA "M" 10/1',
        "JAJA M 10/1 SL.UZGOJ PEŽELJ",
    ],
)
def test_1150_real_table_eggs_pass_the_accessory_guard(name):
    assert bl._passes_accessory_guard(name, "jaja")


def test_1150_egg_guard_is_query_scoped():
    """The decoration stems only fire for egg queries — a non-egg query is
    untouched by them (the offender name is not demoted for q="kruh")."""
    assert bl._passes_accessory_guard("JAJA U KUTIJI PLAVA 12/1", "kruh")


def test_1150_decoration_seeking_queries_stay_undemoted():
    """A user who deliberately searches for the decoration / dye / Easter
    class is not shown an empty result: the query-scoped exemption keeps
    those queries undemoted."""
    assert bl._passes_accessory_guard("BOJA ZA JAJA", "boja za jaja")
    assert bl._passes_accessory_guard(
        "USKRŠNJA JAJA MIX 140 G ROVELLI", "uskrsnja jaja"
    )


def test_1150_ten_egg_request_excludes_the_decoy_and_ranks_real_eggs(monkeypatch):
    """End-to-end reproduction of the issue: the line "jaja" amount 10 unit
    "kom". Store 1 carries ONLY the seasonal decoration "JAJA U KUTIJI
    PLAVA 12/1" (product_id 90705760, EAN 3850334036728) at 0,01 €/pack;
    store 2 carries real table eggs "JAJA A 10/1 NADALINA". Before the fix
    the decoration was a candidate and store 1 won the ranking at a
    near-zero total; after the fix the decoration is excluded BEFORE the
    solver ranks, store 1's line is missing, and store 2 is the only
    complete store in the ranking.
    """
    town = {
        "id": 1,
        "slug": "fakestown",
        "name": "Fakestown",
        "lat": 45.0,
        "lon": 18.0,
    }
    stores = [
        {
            "store_id": 1,
            "chain_code": "konzum",
            "store_code": "S1",
            "address": "Samoborska Cesta 102",
            "lat": 45.0,
            "lon": 18.0,
        },
        {
            "store_id": 2,
            "chain_code": "lidl",
            "store_code": "S2",
            "address": "Ulica 2",
            "lat": 45.1,
            "lon": 18.1,
        },
    ]
    products = [
        # the offender product, pinned by the issue evidence
        {"id": 90705760, "ean": "3850334036728", "name": None},
        # a real table-egg product
        {"id": 20, "ean": "222", "name": None},
    ]
    chain_products = [
        {
            "id": 100,
            "product_id": 90705760,
            "code": "90705760",
            "name": "JAJA U KUTIJI PLAVA 12/1",
            "brand": "KENTY",
            "category": "",
            "unit": "ko",
            "quantity": "12",
        },
        {
            "id": 200,
            "product_id": 20,
            "code": "c20",
            "name": "JAJA A 10/1 NADALINA",
            "brand": "NADALINA",
            "category": "",
            "unit": "ko",
            "quantity": "10",
        },
    ]
    # store 1 prices the decoration at 0,01 €/pack (the issue's winning
    # total); store 2 prices real eggs at 1,99 €/pack.
    prices = {
        100: {1: Decimal("0.01")},
        200: {2: Decimal("1.99")},
    }
    matches = {"jaja": [(90705760, 0.9), (20, 0.8)]}
    client = _make_client(
        monkeypatch, town, stores, products, chain_products, prices, matches
    )

    r = client.post(
        "/v2/basket-lines/?town=fakestown&radius_km=10",
        json={
            "town": "fakestown",
            "lines": [{"query": "jaja", "amount": 10, "unit": "kom"}],
        },
    )
    assert r.status_code == 200, r.text
    body = r.json()
    by_id = {s["store_id"]: s for s in body["stores"]}

    # store 1: the decoration is excluded from edible-grocery candidates ->
    # the line is missing, the store is incomplete, never ranked.
    line0 = by_id[1]["lines"][0]
    assert line0["missing"] is True
    assert line0["chosen"] is None
    assert by_id[1]["complete"] is False
    assert by_id[1]["total"] is None

    # store 2: real table eggs are chosen (pack 10, one pack covers 10 kom).
    line0 = by_id[2]["lines"][0]
    assert line0["missing"] is False
    assert line0["chosen"]["name"] == "JAJA A 10/1 NADALINA"
    assert line0["chosen"]["ean"] == "222"
    assert line0["pack_count"] == 1
    assert line0["price"] == 1.99

    # ranking: only the real-egg store is complete -> it is the winner.
    assert body["ranking"] == [{"store_id": 2, "total": 1.99}]
    # the decoy is not surfaced as an ambiguity suggestion either.
    assert body["ambiguous"] == []


def test_toilet_paper_abbreviation_matches_retailer_name():
    assert bl._passes_word_whitelist("PALOMA T.P. 3SL 10/1", "toaletni papir")


def test_split_considers_stores_outside_former_nearest_cap():
    prices = {store_id: {0: 1.0, 1: 9.0} for store_id in range(1, 81)}
    prices[81] = {0: 9.0, 1: 1.0}
    assert bl._compute_split(prices, 2, 10.0) == {
        "store_a": 1,
        "store_b": 81,
        "total": 2.0,
        "saving": 8.0,
    }


def test_typo_gets_priced_swap_suggestion_but_stays_missing(monkeypatch):
    town = {"id": 1, "slug": "fakestown", "name": "Fakestown"}
    store = {"store_id": 1, "chain_code": "lidl"}
    products = [{"id": 10, "ean": "111"}]
    chain_products = [{"id": 100, "product_id": 10, "name": "BRAŠNO 500 g"}]
    client = _make_client(
        monkeypatch,
        town,
        [store],
        products,
        chain_products,
        {100: {1: Decimal("1.40")}},
        {("brasnno", True): [(10, 0.9)]},
    )
    response = client.post(
        "/v2/basket-lines/?town=fakestown",
        json={"lines": [{"query": "brasnno"}]},
    )
    assert response.status_code == 200
    data = response.json()
    assert data["stores"][0]["missing"] == [0]
    assert data["ranking"] == []
    assert data["ambiguous"][0]["suggestions"] == [
        {
            "ean": "111",
            "name": "BRAŠNO 500 g",
            "pack": "0,5 kg",
            "pack_quantity": 0.5,
            "pack_count": 1,
            "unit": "kg",
        }
    ]


def test_multiword_basket_query_uses_unaccented_order_free_match(monkeypatch):
    import re

    class MatchDb:
        async def fetch(
            self,
            sql,
            query,
            chains,
            limit,
            anchor,
            all_words,
            stores,
            date,
            unavailable,
            *,
            set_config=(),
        ):
            assert chains == [1]
            assert stores == [1]
            assert unavailable is False
            assert limit == bl.MAX_LINE_MATCHES
            name = "secer smedi kristal"
            # PostgreSQL uses \m/\M for word starts/ends.
            assert re.search(anchor.replace(r"\m", r"\b").replace(r"\M", r"\b"), name)
            assert re.search(
                all_words.replace(r"\m", r"\b").replace(r"\M", r"\b"), name
            )
            return []

    monkeypatch.setattr(v2mod, "_v2db", lambda: MatchDb())

    async def strict_only(query, limit, chain_ids, fuzzy, **kwargs):
        if kwargs.get("basket_patterns") is None:
            return []
        return await match(query, limit, chain_ids, fuzzy, **kwargs)

    match = v2mod._search_matched_product_ids
    monkeypatch.setattr(v2mod, "_search_matched_product_ids", strict_only)
    import asyncio

    line = bl._validate_lines([{"query": "smeđi šećer"}])[0]
    assert isinstance(line, bl.QueryLine)
    assert asyncio.run(
        bl._query_line_candidates(line, [1], [1], bl.dt.date.today(), {1: "lidl"})
    ) == ({}, [])


def test_pivac_eggs_are_priced_per_piece_in_shopping_lists(monkeypatch, pivac_products):
    item = pivac_products["60071"]
    client = _make_client(
        monkeypatch,
        {"id": 1, "slug": "zagreb", "name": "Zagreb"},
        [{"store_id": 1, "chain_id": 1, "chain_code": "pivac"}],
        [{"id": 10, "ean": item.barcode}],
        [
            {
                "id": 100,
                "product_id": 10,
                "name": item.product,
                "quantity": item.quantity,
                "unit": item.unit,
            }
        ],
        {
            100: {
                1: {
                    "eff_price": item.price,
                    "regular_price": item.price,
                    "unit_price": item.unit_price,
                }
            }
        },
        {"jaja": [(10, 0.9)]},
    )
    response = client.post(
        "/v2/basket/lines",
        json={
            "town": "zagreb",
            "lines": [
                {"query": "jaja", "amount": 10},
                {"ean": item.barcode, "qty": 10},
            ],
        },
    )
    assert response.status_code == 200, response.text
    lines = response.json()["stores"][0]["lines"]
    assert [(line["pack_count"], line["price"]) for line in lines] == [(10, 1.8)] * 2
    assert [line["chosen"]["pack"] for line in lines] == ["1 kom"] * 2
    assert [line["chosen"]["unit_price"] for line in lines] == ["0,18 €/kom"] * 2


def test_larger_basket_quantity_can_use_multiple_retail_packs(monkeypatch):
    town = {"id": 1, "slug": "fakestown", "name": "Fakestown"}
    store = {"store_id": 1, "chain_code": "lidl"}
    products = [{"id": 10, "ean": "111"}]
    chain_products = [{"id": 100, "product_id": 10, "name": "MLIJEKO 1 l"}]
    client = _make_client(
        monkeypatch,
        town,
        [store],
        products,
        chain_products,
        {100: {1: Decimal("1.40")}},
        {"mlijeko": [(10, 0.9)]},
    )
    response = client.post(
        "/v2/basket-lines/?town=fakestown",
        json={"lines": [{"query": "mlijeko", "amount": 6}]},
    )
    assert response.status_code == 200
    assert response.json()["ranking"] == [{"store_id": 1, "total": 8.4}]


@pytest.mark.parametrize(
    "route", ["/v2/basket/lines", "/v2/basket-lines/?town=fakestown"]
)
def test_issue_980_prices_and_ranks_whole_checkout_packs(monkeypatch, route):
    offers = [
        ("kruh", "KRUH 400 g", "0.60"),
        ("šećer", "ŠEĆER 1 kg", "1.20"),
        ("mlijeko", "MLIJEKO 0,2 ZB", "0.45"),
        ("gljive", "GLJIVE MIJEŠANE 450 g", "2.29"),
        ("jaja", "JAJA 6 kom", "1.50"),
        ("šećer", "ŠEĆER 500 g", "0.90"),
    ]
    products = []
    listings = []
    # Values are either a bare Decimal (eff_price shorthand) or a price-row
    # dict (eff_price/regular_price/unit_price) — #980 whole-pack checkout.
    prices: dict[int, dict[int, object]] = {}
    matches = {}
    for product_id, (query, name, price) in enumerate(offers, 100):
        products.append({"id": product_id, "ean": str(product_id)})
        listings.append({"id": product_id, "product_id": product_id, "name": name})
        prices[product_id] = {1: Decimal(price)}
        matches.setdefault(query, []).append((product_id, 0.9))
    prices[101][2] = Decimal("1.20")
    listings[2].update(unit="kom", quantity="1 L")
    prices[102][1] = {
        "eff_price": Decimal("0.45"),
        "regular_price": Decimal("0.45"),
        "unit_price": Decimal("2.25"),
    }
    client = _make_client(
        monkeypatch,
        {"id": 1, "slug": "fakestown", "name": "Fakestown"},
        [{"store_id": 1, "chain_code": "lidl"}, {"store_id": 2, "chain_code": "boso"}],
        products,
        listings,
        prices,
        matches,
    )
    response = client.post(
        route,
        json={
            "town": "fakestown",
            "lines": [
                {"query": "kruh", "amount": 1},
                {"query": "šećer", "amount": 0.5, "unit": "kg"},
                {"query": "mlijeko", "amount": 2},
                {"query": "mlijeko", "amount": 1, "unit": "l"},
                {"query": "gljive", "amount": 500, "unit": "g"},
                {"query": "jaja", "amount": 10},
                {"query": "jaja", "amount": 1, "unit": "pak"},
            ],
        },
    )
    assert response.status_code == 200, response.text
    data = response.json()
    lines = data["stores"][0]["lines"]
    assert [
        (line["unit"], line["chosen"]["pack"], line["pack_count"], line["price"])
        for line in lines
    ] == [
        ("pak", "0,4 kg", 1, 0.60),
        ("kg", "0,5 kg", 1, 0.90),
        ("pak", "0,2 l", 2, 0.90),
        ("l", "0,2 l", 5, 2.25),
        ("g", "0,45 kg", 2, 4.58),
        ("kom", "6 kom", 2, 3.00),
        ("pak", "6 kom", 1, 1.50),
    ]
    sugar = next(entry for entry in data["ambiguous"] if entry["line"] == 1)
    assert [(s["pack"], s["pack_count"]) for s in sugar["suggestions"]] == [
        ("1 kg", 1),
        ("0,5 kg", 1),
    ]
    assert data["ranking"] == [{"store_id": 1, "total": 13.73}]
    assert data["stores"][1]["total"] is None
    assert data["stores"][1]["lines"][1]["pack_count"] == 1
    assert data["stores"][1]["lines"][1]["price"] == 1.20


# ---------------------------------------------------------------------------
# Per-EAN nearby fallback (cjena-crawler#275, RC1-T7; Astra B5)
# ---------------------------------------------------------------------------
# Real-DB regressions on the offers_db fixture imported from
# tests/test_town_offers_264.py (ticket: "reuse offers_db ... via import").
# B5 overrides the Fable text: nearby stores are NOT added to the list's
# store set; each unresolved EAN line instead carries a separate `nearby`
# suggestion object. Store set, totals, ranking and unknown_eans are
# unchanged by the fallback.


@pytest.fixture
def offers_api(offers_db, monkeypatch):  # noqa: F811
    db = ReadOnlyDatabase(offers_db, min_size=1, max_size=2)

    @asynccontextmanager
    async def lifespan(_app):
        await db.connect()
        try:
            yield
        finally:
            await db.close()

    monkeypatch.setattr(settings, "get_v2_db", lambda: db)
    monkeypatch.setattr(v2mod, "_limiter", SlidingWindowRateLimiter(10_000))
    app = FastAPI(lifespan=lifespan)
    app.include_router(v2mod.router, prefix="/v2")
    with TestClient(app) as client:
        yield client


def test_drenje_oil_line_carries_separate_nearby_object(offers_api):
    """Drenje OIL → Punitovci 1.99 nearby (ticket fixture assertion).

    Drenje's own Spar store carries OIL only as an unavailable row, so the
    line is unresolved in scope: before #275 every cell was null. After
    #275 the line carries the separate `nearby` object; the store set,
    totals and ranking stay exactly as before (Astra B5).
    """
    response = offers_api.post(
        "/v2/basket/lines", json={"town": "drenje", "lines": [{"ean": OIL}]}
    )
    assert response.status_code == 200, response.text
    body = response.json()
    # B5: no stores added to the list's store set — Drenje's own store only.
    assert [store["store_code"] for store in body["stores"]] == ["drenje"]
    store = body["stores"][0]
    line = store["lines"][0]
    assert line["missing"] is True
    assert line["chosen"] is None
    assert line["price"] is None
    nearby = line["nearby"]
    assert nearby == {
        "chain": "boso",
        "store_code": "punitovci",
        "town_name": "Punitovci",
        "distance_km": pytest.approx(4.45, abs=0.15),
        "price": 1.99,
        "offer_scope": "nearby",
    }
    # Store set and totals unchanged: incomplete stores never rank (F7).
    assert store["total"] is None
    assert store["missing"] == [0]
    assert body["ranking"] == []
    assert body["split"] is None
    assert body["unknown_eans"] == []


def test_nearby_price_scales_with_the_line_qty(offers_api):
    """The nearby suggestion prices the LINE (pack price × qty), matching
    the `price` semantics of every priced cell in the response."""
    response = offers_api.post(
        "/v2/basket/lines",
        json={"town": "drenje", "lines": [{"ean": OIL, "qty": 2}]},
    )
    assert response.status_code == 200, response.text
    line = response.json()["stores"][0]["lines"][0]
    assert line["nearby"]["price"] == pytest.approx(3.98)


def test_valpovo_paprika_line_is_resolved_in_scope_and_gets_no_nearby(
    offers_api,
):
    """Valpovo list with PAPRIKA → Ladimirevci 7.99 (already asserted in
    tests/test_town_offers_264.py::test_valpovo_shopping_list_uses_same_scope).
    Ladimirevci is a settlement of Grad Valpovo, so the line IS priced in
    scope: a resolved line never carries a `nearby` object."""
    response = offers_api.post(
        "/v2/basket/lines", json={"town": "valpovo", "lines": [{"ean": PAPRIKA}]}
    )
    assert response.status_code == 200, response.text
    body = response.json()
    rows = {store["store_code"]: store for store in body["stores"]}
    assert rows["ladimirevci"]["total"] == 7.99
    assert rows["valpovo"]["total"] is None
    for store in body["stores"]:
        assert "nearby" not in store["lines"][0]
    assert "distant" not in rows


def test_unresolved_ean_without_nearby_offer_stays_null(offers_api):
    """FAR_ONLY is priced only ~38 km away (outside the 20 km ring): the
    line stays missing with no `nearby` object — honest no-offer state."""
    response = offers_api.post(
        "/v2/basket/lines",
        json={"town": "drenje", "lines": [{"ean": FAR_ONLY}]},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    line = body["stores"][0]["lines"][0]
    assert line["missing"] is True
    assert "nearby" not in line


def test_resolved_and_unknown_ean_lines_never_get_nearby(offers_api):
    """LOCAL_OIL is priced in scope (Drenje 2.49) → no nearby. An unknown
    EAN is reported in unknown_eans, not given a nearby suggestion. Query
    lines never carry nearby (the fallback is per-EAN)."""
    response = offers_api.post(
        "/v2/basket/lines",
        json={
            "town": "drenje",
            "lines": [
                {"query": "ulje"},
                {"ean": LOCAL_OIL},
                {"ean": "0000000000000"},
            ],
        },
    )
    assert response.status_code == 200, response.text
    body = response.json()
    lines = body["stores"][0]["lines"]
    assert "nearby" not in lines[0]  # query line
    assert lines[1]["missing"] is False
    assert lines[1]["price"] == 2.49
    assert "nearby" not in lines[1]  # resolved in scope
    assert lines[2]["missing"] is True
    assert "nearby" not in lines[2]
    assert body["unknown_eans"] == ["0000000000000"]


def test_nearby_is_serialized_once_per_line_not_per_store_cell(offers_api):
    """PR #362 finding 2 (Luna): ``nearby`` belongs to the LINE — Astra B5
    gives each unresolved line ONE separate suggestion — so it must not be
    duplicated into every unresolved store cell.

    Valpovo resolves to two stores (Ladimirevci + Valpovo) and OIL has no
    price in either, so both cells start unresolved. Before the fix the same
    nearby object was attached to BOTH cells; after it, the suggestion is
    serialized exactly once — on the first unresolved cell in store order —
    and the store set, totals and ranking stay unchanged."""
    response = offers_api.post(
        "/v2/basket/lines",
        json={"town": "valpovo", "lines": [{"ean": OIL}]},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    codes = [store["store_code"] for store in body["stores"]]
    assert sorted(codes) == ["ladimirevci", "valpovo"]  # two-store town
    cells = [
        (store["store_code"], line)
        for store in body["stores"]
        for line in store["lines"]
    ]
    assert len(cells) == 2
    unresolved = [code for code, line in cells if line["missing"] is True]
    assert len(unresolved) == 2  # OIL is priced in neither store
    with_nearby = [(code, line) for code, line in cells if "nearby" in line]
    assert len(with_nearby) == 1  # once per LINE, not per cell
    assert with_nearby[0][0] == unresolved[0]  # first unresolved cell, in order
    nearby = with_nearby[0][1]["nearby"]
    assert nearby["offer_scope"] == "nearby"
    assert nearby["store_code"] == "gorjani"  # nearest stocked branch (~11 km)
    assert nearby["town_name"] == "Gorjani"
    assert nearby["price"] == pytest.approx(1.29)
    assert nearby["distance_km"] is not None
    # B5 invariants: incomplete stores never rank; totals unchanged.
    assert all(store["total"] is None for store in body["stores"])
    assert body["ranking"] == []
    assert body["unknown_eans"] == []


def test_ean_with_a_catalog_product_but_no_listings_stays_missing_without_nearby(
    offers_api,
    offers_db,  # noqa: F811
):
    """PR #362 finding 1 (Luna), resolved via the verdict's second option:
    a LISTING IS REQUIRED for the nearby lookup.

    The nearby scan keys on chain_product listing ids
    (``v2._nearby_prices_for_missing``: ``listing.id = ANY($1)``) and prices
    hang off listings via ``chain_product_id``, so a catalog product with
    zero chain_products rows has zero offers anywhere — nearby included.
    The EAN still enters the fallback input (as an empty id list) and stays
    missing with no ``nearby``; it is NOT an unknown EAN (the product WAS
    found), and it must not poison the fallback for the listed-but-unpriced
    OIL line in the same request.

    This is a PIN, not a behavior change: green before the fix by design —
    the fix documents the requirement in the code (``_ean_line_prices``)
    and this test keeps it from drifting silently."""
    unlisted_ean = "3859890104999"  # no leading zeros: normalize_barcode no-op
    _pg(
        "INSERT INTO public.products (ean, name) "
        f"VALUES ('{unlisted_ean}', 'Unlisted product') "
        "ON CONFLICT (ean) DO NOTHING;",
        database=urlsplit(offers_db).path.lstrip("/"),
    )
    response = offers_api.post(
        "/v2/basket/lines",
        json={"town": "drenje", "lines": [{"ean": unlisted_ean}, {"ean": OIL}]},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    line = body["stores"][0]["lines"][0]
    assert line["missing"] is True
    assert line["chosen"] is None
    assert line["price"] is None
    # No listings → no offers anywhere, nearby included.
    assert "nearby" not in line
    # The product WAS found: not reported as unknown.
    assert body["unknown_eans"] == []
    # The listed-but-unpriced OIL line still gets its nearby suggestion —
    # the unlisted EAN's empty id list must not poison the fallback.
    oil_line = body["stores"][0]["lines"][1]
    assert oil_line["missing"] is True
    assert oil_line["nearby"]["offer_scope"] == "nearby"
    assert oil_line["nearby"]["store_code"] == "punitovci"


def test_duplicate_ean_lines_each_serialize_the_nearby_offer_independently(
    offers_api,
):
    """PR #362 round-2 finding 1 (Luna): two lines of the SAME EAN with
    different quantities are both unresolved; each must serialize the
    nearby offer independently — the shared per-EAN lookup must not collapse
    them into one suggestion.

    Both lines carry the `nearby` object on their own cell (priced at that
    line's qty), AND the dedicated per-line structure carries one entry per
    line (round-2 finding 2). Red before the fix: `nearby_suggestions` did
    not exist."""
    response = offers_api.post(
        "/v2/basket/lines",
        json={
            "town": "drenje",
            "lines": [{"ean": OIL, "qty": 1}, {"ean": OIL, "qty": 2}],
        },
    )
    assert response.status_code == 200, response.text
    body = response.json()
    lines = body["stores"][0]["lines"]
    # Every unresolved line with this EAN carries the nearby object,
    # each priced at its own qty (1.99 × 1 and 1.99 × 2).
    assert lines[0]["missing"] is True
    assert lines[1]["missing"] is True
    assert lines[0]["nearby"]["price"] == pytest.approx(1.99)
    assert lines[1]["nearby"]["price"] == pytest.approx(3.98)
    assert lines[0]["nearby"]["store_code"] == "punitovci"
    assert lines[1]["nearby"]["store_code"] == "punitovci"
    # Dedicated per-line structure: one independent entry per line.
    suggestions = body["nearby_suggestions"]
    assert [entry["line"] for entry in suggestions] == [0, 1]
    assert [entry["ean"] for entry in suggestions] == [OIL, OIL]
    assert [entry["price"] for entry in suggestions] == [
        pytest.approx(1.99),
        pytest.approx(3.98),
    ]
    assert all(entry["offer_scope"] == "nearby" for entry in suggestions)
    # B5 invariants unchanged: store set, totals, ranking.
    assert [store["store_code"] for store in body["stores"]] == ["drenje"]
    assert body["stores"][0]["total"] is None
    assert body["ranking"] == []


def test_nearby_suggestions_live_in_a_dedicated_per_line_structure(offers_api):
    """PR #362 round-2 finding 2 (Luna): the line-level suggestion must not
    depend on which store cell happens to carry the mirror — a client
    rendering one line per store could miss it. The response therefore
    carries a dedicated per-line structure, `nearby_suggestions`: one
    entry per unresolved line, addressed by its line index.

    Valpovo resolves to two stores and OIL is unresolved in BOTH cells; the
    cell mirror sits on the first unresolved cell (ladimirevci), but a
    client rendering ONLY the valpovo store still finds the suggestion via
    the per-line structure. Pinned behavior: the structure is the canonical
    carrier; the cell mirror is a convenience duplicate."""
    response = offers_api.post(
        "/v2/basket/lines",
        json={"town": "valpovo", "lines": [{"ean": OIL}]},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    # The per-line structure exists and is addressed by line index.
    suggestions = body["nearby_suggestions"]
    assert len(suggestions) == 1
    entry = suggestions[0]
    assert entry["line"] == 0
    assert entry["ean"] == OIL
    assert entry["store_code"] == "gorjani"  # nearest stocked branch (~11 km)
    assert entry["town_name"] == "Gorjani"
    assert entry["price"] == pytest.approx(1.29)
    assert entry["offer_scope"] == "nearby"
    assert entry["distance_km"] is not None
    # B5: the nearby store is NOT added to the list's store set.
    assert {store["store_code"] for store in body["stores"]} == {
        "ladimirevci",
        "valpovo",
    }
    # A client rendering ONLY one store cell (the one WITHOUT the mirror)
    # still finds the suggestion through the per-line structure.
    assert "nearby" not in body["stores"][1]["lines"][0] or (
        body["stores"][0]["store_code"] == "ladimirevci"
    )
    # Resolved lines produce an EMPTY per-line structure (stable contract:
    # the key is always present).
    ok = offers_api.post(
        "/v2/basket/lines",
        json={"town": "valpovo", "lines": [{"ean": PAPRIKA}]},
    )
    assert ok.status_code == 200, ok.text
    assert ok.json()["nearby_suggestions"] == []
