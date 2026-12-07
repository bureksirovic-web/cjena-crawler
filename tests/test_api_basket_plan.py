"""Falsifiable tests for ``POST /v2/basket/plan/`` (issue #89, owner ask:
"offer a two store visit for more savings").

Falsification standard: every test in this file FAILS without the endpoint
(FastAPI answers 404 for an unknown path) and PASSES with it. Both outputs
are quoted in ``basket-endpoint-report.md``.

The tests run against an in-memory ``FakePool`` standing in for the read-only
v2 pool: SQL dispatch, price extraction (``eff_price`` via the ``_EFF``
COALESCE path shared with ``GET /v2/basket/``), server-side duplicate-EAN
summing, and the ValueError/TypeError → 400 mapping are exercised
deterministically, without ``cjena_api_test``. The live-DB path is proven
separately by the E2E probe on :8199 recorded in the report.

Contract under test (agreed seam, web/lib/api.ts ``getTwoStorePlan``):
- request: ``{"town": <slug>, "items": [{"ean": ..., "qty": ...}, ...]}``;
- duplicate EANs are summed SERVER-SIDE (documented behaviour);
- malformed qty (non-int, <1, bool, missing) → 400 (optimiser raises
  ValueError/TypeError, the endpoint maps it);
- a two-store SAVING claim is made ONLY when the pair saves at least
  max(€2.00, 5 % of the best single-store total) over the best single
  store (issue #147: the live Virovitica case recommended a pair saving
  €0.15); ties, losses and sub-threshold savings fall back to
  ``recommendation: "single"`` — the pair is still computed and reported;
- a three-store visit is recommended only when it beats the best pair by
  the same threshold (additive ``three_store`` field);
- price extraction is COALESCE(special_price, regular_price) — the same
  ``_EFF`` expression the existing ``/v2/basket/`` endpoint uses.
"""

from __future__ import annotations

import datetime as dt
from decimal import Decimal
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

PLAN_URL = "/v2/basket/plan/"


class FakePool:
    """In-memory stand-in for the read-only v2 pool.

    Dispatches on SQL text and filters rows by query arguments, so the
    endpoint's EAN → product → chain_product → price chain behaves like the
    real DB (an unknown EAN yields no product, hence no price rows, hence
    "not carried" everywhere). Records every SQL string for assertions.
    """

    def __init__(
        self,
        *,
        town: dict[str, Any] | None = None,
        stores: list[dict[str, Any]] | None = None,
        radius_stores: list[dict[str, Any]] | None = None,
        products: dict[str, int] | None = None,
        chain_products: list[dict[str, Any]] | None = None,
        prices: list[dict[str, Any]] | None = None,
    ) -> None:
        self.town = town
        self.stores = stores or []
        # Issue #130 fallback rows: returned for the geospatial query that
        # runs when the store_town mapping query yields nothing.
        self.radius_stores = radius_stores or []
        self.products = products or {}
        self.chain_products = chain_products or []
        self.prices = prices or []
        self.queries: list[str] = []

    async def fetchrow(self, sql: str, *args: Any):
        self.queries.append(sql)
        if "FROM cjena.towns" in sql:
            return dict(self.town) if self.town else None
        return None

    async def fetch(self, sql: str, *args: Any):
        self.queries.append(sql)
        if "FROM cjena.store_town" in sql:
            return [dict(r) for r in self.stores]
        if "FROM public.stores" in sql:
            # Issue #130 geospatial fallback (checked AFTER store_town: the
            # mapping query JOINs public.stores too).
            return [dict(r) for r in self.radius_stores]
        if "FROM public.products" in sql:
            eans = args[0]
            return [
                {"id": pid, "ean": ean}
                for ean in eans
                if (pid := self.products.get(ean)) is not None
            ]
        if "FROM public.chain_products" in sql:
            pids = set(args[0])
            return [dict(r) for r in self.chain_products if r["product_id"] in pids]
        if "FROM public.prices" in sql:
            cps = set(args[0])
            return [dict(r) for r in self.prices if r["chain_product_id"] in cps]
        return []


TOWN = {"id": 1, "slug": "zagreb", "name": "Zagreb"}


def _store(sid: int, chain: str, code: str, addr: str) -> dict[str, Any]:
    return {"store_id": sid, "chain_code": chain, "store_code": code, "address": addr}


def _price(cp: int, sid: int, eff: float, **kw: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "chain_product_id": cp,
        "store_id": sid,
        "price_date": dt.date(2026, 12, 5),
        "eff_price": Decimal(str(eff)),
        "regular_price": Decimal(str(eff)),
        "special_price": Decimal(str(eff)) if kw.get("special") else None,
        "unit_price": Decimal(str(eff)),
    }
    if "special" in kw:
        row["special_price"] = (
            Decimal(str(kw["special"])) if kw["special"] is not None else None
        )
    if "regular" in kw and kw["regular"] is not None:
        row["regular_price"] = Decimal(str(kw["regular"]))
    return row


@pytest.fixture
def api(monkeypatch):
    """Return a callable building a TestClient backed by a FakePool."""
    import service.routers.v2 as v2mod
    from service.config import settings
    from service.ratelimit import SlidingWindowRateLimiter

    # The router-level limiter is built at import time; give tests headroom.
    monkeypatch.setattr(v2mod, "_limiter", SlidingWindowRateLimiter(1_000_000))

    def _client(pool: FakePool) -> TestClient:
        # _v2db() resolves settings.get_v2_db() per request — patch the getter.
        monkeypatch.setattr(settings, "get_v2_db", lambda: pool)
        app = FastAPI()
        # Mount exactly as service/main.py does (prefix="/v2").
        app.include_router(v2mod.router, prefix="/v2")
        return TestClient(app)

    return _client


# ---------------------------------------------------------------------------
# 1. Two-store plan with a positive (but sub-threshold) saving → "single"
#    (issue #147); the pair is still computed and reported in the body.
# ---------------------------------------------------------------------------


def test_two_store_plan_with_positive_saving(api):
    # X: s1=1.00 s2=2.00 s3=1.50 | Y: s1=5.00 s2=3.00 s3=4.00
    # best single = s2 (5.00); best pair = X@s1 + Y@s2 = 4.00 → saves 1.00.
    pool = FakePool(
        town=TOWN,
        stores=[
            _store(1, "plodine", "P1", "Ilica 1"),
            _store(2, "konzum", "K2", "Trg 2"),
            _store(3, "spar", "S3", "Ulica 3"),
        ],
        products={"X": 101, "Y": 102},
        chain_products=[
            {"id": 1001, "chain_id": 1, "product_id": 101},
            {"id": 1002, "chain_id": 1, "product_id": 102},
        ],
        prices=[
            _price(1001, 1, 1.00),
            _price(1001, 2, 2.00),
            _price(1001, 3, 1.50),
            _price(1002, 1, 5.00),
            _price(1002, 2, 3.00),
            _price(1002, 3, 4.00),
        ],
    )
    r = api(pool).post(
        PLAN_URL,
        json={
            "town": "zagreb",
            "items": [{"ean": "X", "qty": 1}, {"ean": "Y", "qty": 1}],
        },
    )
    assert r.status_code == 200, r.text
    body = r.json()
    # Issue #147: the €1.00 saving is below the €2.00 floor, so the
    # recommendation is "single" — but the pair is still reported in full.
    assert body["recommendation"] == "single"
    assert body["degraded"] is False
    assert body["min_saving_required_eur"] == 2.0
    assert "below the" in body["note"]
    assert body["pair"]["total"] == 4.00
    assert body["pair"]["saving_vs_single"] == 1.00
    assert body["pair"]["trustworthy"] is True
    assert body["pair"]["store_a"]["store_id"] == "1"
    assert body["pair"]["store_b"]["store_id"] == "2"
    # split: each item goes to the cheaper store of the pair
    split = {line["ean"]: line for line in body["pair"]["split"]}
    assert split["X"]["store_id"] == "1"
    assert split["X"]["unit_price"] == 1.00
    assert split["Y"]["store_id"] == "2"
    assert split["Y"]["line_total"] == 3.00
    assert body["single"]["store_id"] == "2"
    assert body["single"]["total"] == 5.00
    assert body["coverage"]["comparable_items"] == 2
    assert body["coverage"]["thin"] is False
    assert body["unknown_eans"] == []


# ---------------------------------------------------------------------------
# 2. Single-store result — a tie is NEVER a two-store claim (saving ≤ 0 rule)
# ---------------------------------------------------------------------------


def test_single_store_when_pair_saves_nothing(api):
    # X: s1=1.00 s2=2.00 | Y: s1=2.00 s2=3.00
    # best single = s1 (3.00); best pair total = 3.00 → saving 0 → "single".
    pool = FakePool(
        town=TOWN,
        stores=[
            _store(1, "plodine", "P1", "Ilica 1"),
            _store(2, "konzum", "K2", "Trg 2"),
        ],
        products={"X": 101, "Y": 102},
        chain_products=[
            {"id": 1001, "chain_id": 1, "product_id": 101},
            {"id": 1002, "chain_id": 1, "product_id": 102},
        ],
        prices=[
            _price(1001, 1, 1.00),
            _price(1001, 2, 2.00),
            _price(1002, 1, 2.00),
            _price(1002, 2, 3.00),
        ],
    )
    r = api(pool).post(
        PLAN_URL,
        json={
            "town": "zagreb",
            "items": [{"ean": "X", "qty": 1}, {"ean": "Y", "qty": 1}],
        },
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["recommendation"] == "single"
    assert body["single"]["store_id"] == "1"
    assert body["single"]["total"] == 3.00
    # the pair exists but saves nothing — the endpoint must not claim it
    assert body["pair"]["saving_vs_single"] == 0
    assert body["pair"]["total"] == 3.00


def test_equal_prices_tie_goes_single(api):
    # All four prices equal (1.00): best single = 2.00, best pair total =
    # 2.00 → saving 0 → "single". The optimiser's strict-cheaper rule: a
    # pair is recommended ONLY when pair.total < single.total.
    pool = FakePool(
        town=TOWN,
        stores=[
            _store(1, "plodine", "P1", "Ilica 1"),
            _store(2, "konzum", "K2", "Trg 2"),
        ],
        products={"X": 101, "Y": 102},
        chain_products=[
            {"id": 1001, "chain_id": 1, "product_id": 101},
            {"id": 1002, "chain_id": 1, "product_id": 102},
        ],
        prices=[
            _price(1001, 1, 1.00),
            _price(1001, 2, 1.00),
            _price(1002, 1, 1.00),
            _price(1002, 2, 1.00),
        ],
    )
    r = api(pool).post(
        PLAN_URL,
        json={
            "town": "zagreb",
            "items": [{"ean": "X", "qty": 1}, {"ean": "Y", "qty": 1}],
        },
    )
    assert r.status_code == 200, r.text
    body = r.json()
    # all totals equal → saving 0 → single, never pair
    assert body["recommendation"] == "single"
    assert body["single"]["total"] == 2.00


# ---------------------------------------------------------------------------
# 3. Empty and one-item baskets
# ---------------------------------------------------------------------------


def test_empty_basket_is_valid_none(api):
    pool = FakePool(
        town=TOWN,
        stores=[_store(1, "plodine", "P1", "Ilica 1")],
        products={"X": 101},
        chain_products=[{"id": 1001, "chain_id": 1, "product_id": 101}],
        prices=[_price(1001, 1, 1.00)],
    )
    r = api(pool).post(PLAN_URL, json={"town": "zagreb", "items": []})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["recommendation"] == "none"
    assert body["degraded"] is True
    assert body["basket_size"] == 0
    assert body["single"] is None
    assert body["pair"] is None


def test_one_item_basket_never_claims_two_stores(api):
    # One item: a pair can never beat the single store (saving ≤ 0), and
    # there is nothing to split → not degraded (issue #131 part 1).
    pool = FakePool(
        town=TOWN,
        stores=[
            _store(1, "plodine", "P1", "Ilica 1"),
            _store(2, "konzum", "K2", "Trg 2"),
        ],
        products={"X": 101},
        chain_products=[{"id": 1001, "chain_id": 1, "product_id": 101}],
        prices=[_price(1001, 1, 1.00), _price(1001, 2, 2.00)],
    )
    r = api(pool).post(
        PLAN_URL, json={"town": "zagreb", "items": [{"ean": "X", "qty": 1}]}
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["recommendation"] == "single"
    assert body["single"]["total"] == 1.00
    assert body["degraded"] is False  # 1-item cart: no split possible (#131 part 1)


# ---------------------------------------------------------------------------
# 4. No option at all → "none" + unknown EANs reported, not fatal
# ---------------------------------------------------------------------------


def test_no_store_option_is_none(api):
    # X only at s1; Y is in the catalogue but carried nowhere → no single,
    # no pair covers Y → "none". Z is not in the catalogue → unknown_eans,
    # still not fatal.
    pool = FakePool(
        town=TOWN,
        stores=[
            _store(1, "plodine", "P1", "Ilica 1"),
            _store(2, "konzum", "K2", "Trg 2"),
        ],
        products={"X": 101, "Y": 102},
        chain_products=[{"id": 1001, "chain_id": 1, "product_id": 101}],
        prices=[_price(1001, 1, 1.00)],
    )
    r = api(pool).post(
        PLAN_URL,
        json={
            "town": "zagreb",
            "items": [
                {"ean": "X", "qty": 1},
                {"ean": "Y", "qty": 1},
                {"ean": "Z", "qty": 1},
            ],
        },
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["recommendation"] == "none"
    assert body["degraded"] is True
    assert body["unknown_eans"] == ["Z"]
    assert body["basket_size"] == 3


def test_no_stores_in_town_is_none(api):
    pool = FakePool(town=TOWN, stores=[], products={"X": 101})
    r = api(pool).post(
        PLAN_URL, json={"town": "zagreb", "items": [{"ean": "X", "qty": 1}]}
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["recommendation"] == "none"
    assert body["stores_considered"] == 0
    assert body["degraded"] is True


# ---------------------------------------------------------------------------
# 5. Duplicate EANs are summed SERVER-SIDE (documented behaviour)
# ---------------------------------------------------------------------------


def test_duplicate_eans_are_summed_server_side(api):
    # [{X,1},{X,2}] must become qty 3: single total = 3 × 1.00 = 3.00.
    # Without server-side summing (last-wins → 2.00, first-wins → 1.00, or a
    # 400) this assertion fails.
    pool = FakePool(
        town=TOWN,
        stores=[
            _store(1, "plodine", "P1", "Ilica 1"),
            _store(2, "konzum", "K2", "Trg 2"),
        ],
        products={"X": 101},
        chain_products=[{"id": 1001, "chain_id": 1, "product_id": 101}],
        prices=[_price(1001, 1, 1.00), _price(1001, 2, 2.00)],
    )
    r = api(pool).post(
        PLAN_URL,
        json={
            "town": "zagreb",
            "items": [{"ean": "X", "qty": 1}, {"ean": "X", "qty": 2}],
        },
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["basket_size"] == 1
    assert body["items_requested"] == 2
    assert body["single"]["total"] == 3.00


def test_duplicate_eans_normalise_before_summing(api):
    # "0012345678905" and "12345678905" are the same GTIN (leading zeros
    # stripped) → one basket item, qty 1+2 = 3.
    pool = FakePool(
        town=TOWN,
        stores=[_store(1, "plodine", "P1", "Ilica 1")],
        products={"12345678905": 101},
        chain_products=[{"id": 1001, "chain_id": 1, "product_id": 101}],
        prices=[_price(1001, 1, 2.00)],
    )
    r = api(pool).post(
        PLAN_URL,
        json={
            "town": "zagreb",
            "items": [
                {"ean": "0012345678905", "qty": 1},
                {"ean": "12345678905", "qty": 2},
            ],
        },
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["basket_size"] == 1
    assert body["single"]["total"] == 6.00  # 3 × 2.00


# ---------------------------------------------------------------------------
# 6. Malformed qty → 400 (optimiser ValueError/TypeError mapped by endpoint)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "item",
    [
        {"ean": "X", "qty": 0},  # ValueError: must be >= 1
        {"ean": "X", "qty": -1},  # ValueError: must be >= 1
        {"ean": "X", "qty": 1.5},  # TypeError: not an int
        {"ean": "X", "qty": "3"},  # TypeError: not an int (string never coerced)
        {"ean": "X", "qty": True},  # TypeError: bool is not a quantity
        {"ean": "X"},  # TypeError: missing qty (None)
        {"ean": "", "qty": 1},  # ValueError: empty ean
        {"qty": 1},  # ValueError: missing ean (None)
    ],
)
def test_malformed_qty_is_400(api, item):
    pool = FakePool(
        town=TOWN,
        stores=[_store(1, "plodine", "P1", "Ilica 1")],
        products={"X": 101},
        chain_products=[{"id": 1001, "chain_id": 1, "product_id": 101}],
        prices=[_price(1001, 1, 1.00)],
    )
    r = api(pool).post(PLAN_URL, json={"town": "zagreb", "items": [item]})
    assert r.status_code == 400, r.text
    assert "detail" in r.json()


def test_malformed_qty_among_duplicates_is_400(api):
    # A malformed duplicate must NOT be silently dropped by summing: the
    # first malformed qty is kept and the optimiser rejects it.
    pool = FakePool(
        town=TOWN,
        stores=[_store(1, "plodine", "P1", "Ilica 1")],
        products={"X": 101},
        chain_products=[{"id": 1001, "chain_id": 1, "product_id": 101}],
        prices=[_price(1001, 1, 1.00)],
    )
    r = api(pool).post(
        PLAN_URL,
        json={
            "town": "zagreb",
            "items": [{"ean": "X", "qty": 1}, {"ean": "X", "qty": "3"}],
        },
    )
    assert r.status_code == 400, r.text


def test_structural_body_errors_are_422(api):
    # Structural problems (bad JSON shape) are FastAPI/pydantic 422s; only
    # optimiser-level qty problems are 400 (documented split).
    pool = FakePool(town=TOWN)
    client = api(pool)
    assert client.post(PLAN_URL, json={"items": []}).status_code == 422  # no town
    assert (
        client.post(PLAN_URL, json={"town": "zagreb", "items": "X"}).status_code == 422
    )


# ---------------------------------------------------------------------------
# 7. Price extraction: COALESCE(special_price, regular_price) — same _EFF
#    path as GET /v2/basket/
# ---------------------------------------------------------------------------


def test_price_extraction_is_coalesce_path(api):
    # s1: special 2.50 < regular 3.00 → eff 2.50 (special wins)
    # s2: special NULL, regular 3.00 → eff 3.00 (COALESCE falls back)
    # s3: special 4.00 > regular 3.00 → eff 3.00 (_EFF LEAST guards bad data)
    # single must be s1 at 2.50 — proving the endpoint consumes eff_price,
    # and the executed SQL must contain the shared _EFF COALESCE expression.
    pool = FakePool(
        town=TOWN,
        stores=[
            _store(1, "plodine", "P1", "Ilica 1"),
            _store(2, "konzum", "K2", "Trg 2"),
            _store(3, "spar", "S3", "Ulica 3"),
        ],
        products={"X": 101},
        chain_products=[{"id": 1001, "chain_id": 1, "product_id": 101}],
        prices=[
            _price(1001, 1, 2.50, special=2.50, regular=3.00),
            _price(1001, 2, 3.00, special=None, regular=3.00),
            _price(1001, 3, 3.00, special=4.00, regular=3.00),
        ],
    )
    r = api(pool).post(
        PLAN_URL, json={"town": "zagreb", "items": [{"ean": "X", "qty": 1}]}
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["recommendation"] == "single"
    assert body["single"]["store_id"] == "1"
    assert body["single"]["total"] == 2.50
    price_sql = [q for q in pool.queries if "FROM public.prices" in q]
    assert price_sql, "endpoint must look prices up via the shared _latest_prices path"
    assert "COALESCE(p.special_price, p.regular_price)" in price_sql[0]
    assert "LEAST(" in price_sql[0]


# ---------------------------------------------------------------------------
# 8. Bounds and town handling
# ---------------------------------------------------------------------------


def test_unknown_town_is_404(api):
    pool = FakePool(town=None, stores=[])
    r = api(pool).post(
        PLAN_URL, json={"town": "nowhere", "items": [{"ean": "X", "qty": 1}]}
    )
    # Tightened on purpose: an unknown PATH also answers 404 ("Not Found"),
    # so assert the endpoint's own town-not-found detail — this test fails
    # without the implementation, not just by coincidence.
    assert r.status_code == 404
    assert "Town" in r.json()["detail"]


def test_too_many_distinct_items_is_400(api):
    items = [{"ean": f"E{i:04d}", "qty": 1} for i in range(51)]
    pool = FakePool(town=TOWN)
    r = api(pool).post(PLAN_URL, json={"town": "zagreb", "items": items})
    assert r.status_code == 400
    assert "50" in r.json()["detail"]


def test_too_many_raw_items_is_400(api):
    # Raw body cap (seam: ~1,000 at the API layer), even if they dedupe.
    items = [{"ean": "X", "qty": 1}] * 1001
    pool = FakePool(town=TOWN)
    r = api(pool).post(PLAN_URL, json={"town": "zagreb", "items": items})
    assert r.status_code == 400


def test_duplicate_store_rows_are_deduped(api):
    # cjena-crawler#10: store_town can map the same physical store twice
    # (Zagreb has rows "tommy:10142" and "tommy:10142#2", both resolving to
    # public.stores.id 701). The store query then yields two rows with the
    # same store_id; the optimiser rejects duplicate store_ids, so the
    # endpoint must dedupe by store_id (first row wins) instead of answering
    # 400. Falsification: without the dedupe line this test fails with
    # 400 {"detail":"duplicate store_id '1'"}.
    pool = FakePool(
        town=TOWN,
        stores=[
            _store(1, "plodine", "P1", "Ilica 1"),
            _store(1, "plodine", "P1", "Ilica 1"),  # duplicate mapping row
            _store(2, "konzum", "K2", "Trg 2"),
        ],
        products={"X": 101},
        chain_products=[{"id": 1001, "chain_id": 1, "product_id": 101}],
        prices=[
            _price(1001, 1, 2.00),
            _price(1001, 2, 3.00),
        ],
    )
    r = api(pool).post(
        PLAN_URL, json={"town": "zagreb", "items": [{"ean": "X", "qty": 1}]}
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["stores_considered"] == 2
    assert body["recommendation"] == "single"
    assert body["single"]["store_id"] == "1"
    assert body["single"]["total"] == 2.00


# ---------------------------------------------------------------------------
# 9. Issue #130: GET /v2/stores/ for towns WITHOUT store_town mapping rows.
#    Pre-#130 the mapping-first SQL joined cjena.store_town before any
#    radius filter, so such towns returned 0 stores even with radius_km=40
#    (live case: Gornji Bogićevci). The endpoint must fall back to a purely
#    geospatial earth_box/earth_distance query around the town centre when
#    — and only when — the mapping query is empty and the town has coords.
#    Offline fixture tests via FakePool (the geospatial filtering itself is
#    PostGIS; the live-DB e2e lives in tests/test_town_filter.py).
# ---------------------------------------------------------------------------

TOWN_NO_MAPPING = {
    "id": 7,
    "slug": "gornji-bogicevci",
    "name": "Gornji Bogićevci",
    "lat": 45.60,
    "lon": 17.90,
}


def _radius_store(sid: int, chain: str, code: str, dist_m: float) -> dict[str, Any]:
    return {
        "store_id": sid,
        "chain_code": chain,
        "store_code": code,
        "store_type": None,
        "address": "Some street 1",
        "city": "Gornji Bogićevci",
        "zipcode": "34000",
        "lat": 45.61,
        "lon": 17.91,
        "distance_m": dist_m,
    }


def test_stores_unmapped_town_falls_back_to_radius(api):
    # No mapping rows at all -> the geospatial fallback must run and return
    # the stores around the town centre. Falsification: without the #130
    # fallback this test fails with count 0 and source "store_town".
    pool = FakePool(
        town=TOWN_NO_MAPPING,
        stores=[],  # no store_town rows for this town
        radius_stores=[
            _radius_store(101, "plodine", "P1", 3_200.0),
            _radius_store(102, "konzum", "K2", 8_700.0),
        ],
    )
    r = api(pool).get("/v2/stores/?town=gornji-bogicevci&radius_km=40")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["count"] == 2
    assert body["source"] == "town_radius"
    assert body["radius_applied_km"] == 40
    assert body["radius_km"] == 40
    assert [s["store_id"] for s in body["stores"]] == [101, 102]
    assert body["stores"][0]["distance_m"] == 3200.0
    # Three queries: town resolution, the mapping query (empty), the fallback.
    assert len(pool.queries) == 3
    assert "FROM cjena.store_town" in pool.queries[1]
    assert "FROM public.stores" in pool.queries[2]
    assert "earth_box" in pool.queries[2]


def test_stores_unmapped_town_without_radius_uses_max_radius(api):
    # No radius requested and no mapping rows: the fallback still runs,
    # bounded by MAX_RADIUS_KM; the response reports the applied radius.
    pool = FakePool(
        town=TOWN_NO_MAPPING,
        stores=[],
        radius_stores=[_radius_store(101, "plodine", "P1", 1_000.0)],
    )
    r = api(pool).get("/v2/stores/?town=gornji-bogicevci")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["source"] == "town_radius"
    assert body["radius_km"] is None  # as requested
    assert body["radius_applied_km"] == 50.0  # MAX_RADIUS_KM
    assert body["count"] == 1


def test_stores_mapped_town_does_not_fall_back(api):
    # Mapping rows exist -> the mapping query is authoritative; the
    # geospatial fallback must NOT run even if radius is given.
    pool = FakePool(
        town=TOWN_NO_MAPPING,
        stores=[
            {
                "store_id": 1,
                "chain_code": "plodine",
                "store_code": "P1",
                "store_type": None,
                "address": "Mapped street 2",
                "city": "Gornji Bogićevci",
                "zipcode": "34000",
                "lat": 45.60,
                "lon": 17.90,
                "distance_m": 100.0,
            }
        ],
        radius_stores=[_radius_store(999, "spar", "S9", 500.0)],
    )
    r = api(pool).get("/v2/stores/?town=gornji-bogicevci&radius_km=40")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["source"] == "store_town"
    assert body["count"] == 1
    assert body["stores"][0]["store_id"] == 1  # not the radius row
    # Town resolution + mapping query only; no fallback query.
    assert len(pool.queries) == 2


def test_stores_unmapped_town_without_coords_stays_empty(api):
    # No mapping rows AND no town coordinates -> no fallback is possible;
    # the endpoint answers empty (pre-#130 behaviour) rather than guessing.
    pool = FakePool(
        town={**TOWN_NO_MAPPING, "lat": None, "lon": None},
        stores=[],
        radius_stores=[_radius_store(101, "plodine", "P1", 100.0)],
    )
    r = api(pool).get("/v2/stores/?town=gornji-bogicevci")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["count"] == 0
    assert body["source"] == "store_town"
    # Town resolution + mapping query only; no fallback query.
    assert len(pool.queries) == 2
