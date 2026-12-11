"""Falsifiable tests for cjena-hr#607 — storeless towns dead-end on three
GET endpoints and the distance module.

Server-side defect (this repo, service/routers/v2.py):
- GET /v2/basket/ returned ``stores: [], ranking: [], cheapest: null`` for a
  town with no cjena.store_town mapping rows, even when stores exist within
  a reasonable radius (POST /v2/basket/plan/ already widened for exactly
  this case — cjena-hr#130/#147).
- ``_build_products_response`` scoped prices with ``_town_store_ids()`` and
  no fallback, so GET /v2/search/?town=... and GET /v2/products/{ean}/?town=...
  priced nothing in a storeless town.

Fix semantics (mirrored minimally from the plan endpoint, NOT refactored
into it — #130/#181/#188-tested behaviour stays untouched):
- the fallback fires ONLY when the town genuinely has no store_town mapping
  rows (the flag rides on the town row, the #181 pattern: a chains= filter
  emptying a mapped town stays empty, no separate EXISTS probe) AND the
  town has coordinates;
- 15 km first (PLAN_WIDEN_RADIUS_KM), then 30 km (PLAN_WIDEN_RADIUS_MAX_KM)
  with ``radius_widened: true`` — the same earth_box/earth_distance GiST form;
- GET /v2/basket/ carries the additive keys ``store_source`` / ``radius_km``
  / ``radius_widened`` (same conventions as POST /basket/plan/).

distance.ts (web repo, cjena-hr#607 evidence line 242) queries
``/towns/{slug}/stores/`` which is mapping-only by design (#146 truncation
logic keys off it); the server-side ``/v2/stores/?town=...`` endpoint ALREADY
has the #130 fallback, so the client fix is a follow-up in the cjena-hr repo
— see storeless-607-report.md.

All tests run against an in-memory FakePool (the pattern of
tests/test_nullprice609.py): deterministic, no live DB, no network.
Falsification: without the fix, tests 1-2 and 5-6 fail on the empty
stores/ranking (or unpriced chains); tests 3-4 and 7 pin the guard rails
(#181 mapping-existence, coordinates required, mapped towns untouched).
"""

from __future__ import annotations

import datetime as dt
from decimal import Decimal
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

BASKET_URL = "/v2/basket/"
SEARCH_URL = "/v2/search/"

# A storeless town WITH coordinates (the issue's example: Gornji Bogićevci
# has 0 store_town rows and ~10 stores within 15 km in the live DB).
STORELESS_TOWN = {
    "id": 9,
    "slug": "gornji-bogicevci",
    "name": "Gornji Bogičevci",
    "municipality": None,
    "county": None,
    "lat": 45.25944,
    "lon": 17.23611,
}
# Same town without coordinates: cannot widen (plan semantics).
COORDLESS_TOWN = dict(STORELESS_TOWN, lat=None, lon=None)
MAPPED_TOWN = dict(STORELESS_TOWN, slug="zagreb", name="Zagreb")


class FakePool:
    """In-memory stand-in for the read-only v2 pool. Dispatches on SQL text;
    unknown SQL raises so a test cannot pass by accident. ``eff_price`` is
    computed with the same COALESCE/LEAST rule as ``_EFF``."""

    def __init__(
        self,
        *,
        town: dict[str, Any] | None,
        mapped_stores: list[dict[str, Any]] | None = None,
        has_mapping: bool = False,
        radius_stores: dict[float, list[dict[str, Any]]] | None = None,
        store_ids: list[int] | None = None,
        products: dict[str, int] | None = None,
        chain_products: list[dict[str, Any]] | None = None,
        prices: list[dict[str, Any]] | None = None,
        chains_rows: list[dict[str, Any]] | None = None,
        matched_ids: list[int] | None = None,
    ) -> None:
        self.town = town
        self.mapped_stores = mapped_stores or []
        self.has_mapping = has_mapping
        self.radius_stores = radius_stores or {}
        self.store_ids = store_ids or []
        self.products = products or {}
        self.chain_products = chain_products or []
        self.prices = prices or []
        self.chains_rows = chains_rows or []
        self.matched_ids = matched_ids or []
        self.seen_sql: list[str] = []
        # chains argument passed to each earth_box ring SQL, in call order —
        # lets a regression pin that the fallback honours chains= (round-2
        # critic defect: the product path must pass chain_codes into the
        # rings, else a 15 km ring of EXCLUDED-chain stores stops the
        # widening and misses the requested chain's store beyond it).
        self.ring_chains: list[Any] = []

    @staticmethod
    def _eff(reg: Any, spec: Any) -> Any:
        a = reg if reg is not None else spec
        b = spec if spec is not None else reg
        if a is None or b is None:
            return None
        return min(a, b)

    async def fetchrow(self, sql: str, *args: Any):
        self.seen_sql.append(sql)
        if "town_has_mapping" in sql:
            # #181 pattern: the mapping-existence flag rides on the town row.
            return (
                dict(self.town, town_has_mapping=self.has_mapping)
                if self.town
                else None
            )
        if "FROM cjena.towns" in sql:
            return dict(self.town) if self.town else None
        if "public.products WHERE ean = $1" in sql:
            pid = self.products.get(args[0])
            return (
                {
                    "id": pid,
                    "ean": args[0],
                    "brand": None,
                    "name": None,
                    "quantity": "1",
                    "unit": "kom",
                }
                if pid is not None
                else None
            )
        return None

    async def fetch(self, sql: str, *args: Any, set_config=()):
        self.seen_sql.append(sql)
        # --- #607 geospatial fallback (earth_box ring) ---
        if "earth_box" in sql and "LIMIT $5" in sql:
            radius_m = args[0]
            rows = [dict(r) for r in self.radius_stores.get(radius_m, [])]
            chains = args[3]
            self.ring_chains.append(chains)
            if chains is not None:
                rows = [r for r in rows if r["chain_code"] in chains]
            return rows
        if "outside_town_scope" in sql:
            return []
        # --- basket mapping join (chains filter applied, like the SQL) ---
        if "FROM cjena.store_town st" in sql:
            rows = [dict(r) for r in self.mapped_stores]
            chains = args[1]
            if chains is not None:
                rows = [r for r in rows if r["chain_code"] in chains]
            return rows
        # --- search trigram match (checked BEFORE chain_products) ---
        if "GROUP BY cp.product_id" in sql:
            return [{"product_id": pid, "score": 1.0} for pid in self.matched_ids]
        # --- product-path town store scope ---
        if "FROM cjena.v_store_town" in sql:
            return [{"store_id": sid} for sid in self.store_ids]
        # --- products ---
        if "FROM public.products WHERE ean = ANY" in sql:
            return [
                {"id": pid, "ean": ean}
                for ean in args[0]
                if (pid := self.products.get(ean)) is not None
            ]
        if "FROM public.products WHERE id = ANY" in sql:
            ids = set(args[0])
            return [
                {
                    "id": pid,
                    "ean": ean,
                    "brand": None,
                    "name": None,
                    "quantity": "1",
                    "unit": "kom",
                }
                for ean, pid in self.products.items()
                if pid in ids
            ]
        if "FROM public.chains WHERE code = ANY" in sql:
            codes = set(args[0])
            return [r for r in self.chains_rows if r["code"] in codes]
        if "SELECT id, code FROM public.chains" in sql:
            return [dict(r) for r in self.chains_rows]
        if "FROM public.chain_products" in sql:
            pids = set(args[0])
            chain_ids = set(args[1]) if len(args) > 1 and args[1] is not None else None
            return [
                dict(r)
                for r in self.chain_products
                if r["product_id"] in pids
                and (chain_ids is None or r["chain_id"] in chain_ids)
            ]
        # --- latest prices ---
        if "FROM public.prices" in sql and "anchor_price_date" in sql:
            return self._price_rows(args, include_unavailable_idx=3)
        # --- own-history prices (with_akcija) ---
        if "price_date >= $2" in sql:
            return self._price_rows(args, include_unavailable_idx=4)
        raise AssertionError(f"FakePool got unexpected SQL: {sql}")

    def _price_rows(self, args: tuple, *, include_unavailable_idx: int):
        cps = set(args[0])
        date = args[1]
        store_ids = args[2] if include_unavailable_idx == 3 else args[3]
        include_unavailable = args[include_unavailable_idx]
        rows = []
        for r in self.prices:
            if r["chain_product_id"] not in cps:
                continue
            if r["price_date"] > date:
                continue
            if store_ids is not None and r["store_id"] not in set(store_ids):
                continue
            if not include_unavailable and r.get("available") is False:
                continue
            row = dict(r)
            row["eff_price"] = self._eff(
                row.get("regular_price"), row.get("special_price")
            )
            rows.append(row)
        return rows


def _store(sid: int, chain: str, code: str, addr: str) -> dict[str, Any]:
    return {"store_id": sid, "chain_code": chain, "store_code": code, "address": addr}


def _price(cp: int, sid: int, reg: str) -> dict[str, Any]:
    p = Decimal(reg)
    return {
        "chain_product_id": cp,
        "store_id": sid,
        "price_date": dt.date.today(),
        "available": True,
        "regular_price": p,
        "special_price": None,
        "unit_price": p,
    }


@pytest.fixture
def api(monkeypatch):
    """Callable building a TestClient backed by a FakePool (the fixture
    pattern of tests/test_nullprice609.py)."""
    import service.routers.v2 as v2mod
    from service.config import settings
    from service.ratelimit import SlidingWindowRateLimiter

    monkeypatch.setattr(v2mod, "_limiter", SlidingWindowRateLimiter(1_000_000))

    def _client(pool: FakePool) -> TestClient:
        monkeypatch.setattr(settings, "get_v2_db", lambda: pool)
        app = FastAPI()
        app.include_router(v2mod.router, prefix="/v2")
        return TestClient(app)

    return _client


def _saw_widen_sql(pool: FakePool) -> bool:
    return any("earth_box" in s and "LIMIT $5" in s for s in pool.seen_sql)


# ---------------------------------------------------------------------------
# GET /v2/basket/ — the demo-blocking defect
# ---------------------------------------------------------------------------


def test_basket_storeless_town_returns_radius_stores(api):
    # Without the fix: stores == [] and the "No stores mapped" note — the
    # town dead-ends even though stores exist within 15 km.
    pool = FakePool(
        town=STORELESS_TOWN,
        mapped_stores=[],
        has_mapping=False,
        radius_stores={15000.0: [_store(7, "krk", "126330", "Trg 1")]},
        products={"A1": 101},
        chain_products=[{"id": 1001, "chain_id": 1, "product_id": 101}],
        prices=[_price(1001, 7, "2.50")],
    )
    r = api(pool).get(BASKET_URL, params={"town": "gornji-bogicevci", "eans": "A1"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert "note" not in body
    assert body["stores"] != []
    assert body["ranking"] != []
    assert body["cheapest"] is not None
    assert body["cheapest"]["total"] == 2.50
    # Additive fallback keys, plan conventions.
    assert body["store_source"] == "town_radius"
    assert body["radius_km"] == 15.0
    assert body["radius_widened"] is False


def test_basket_storeless_town_widens_to_30km_when_15km_empty(api):
    # #130 widening loop: 15 km ring empty → 30 km ring with radius_widened.
    pool = FakePool(
        town=STORELESS_TOWN,
        mapped_stores=[],
        has_mapping=False,
        radius_stores={
            15000.0: [],
            30000.0: [_store(8, "boso", "OKUCANI", "Ulica 2")],
        },
        products={"A1": 101},
        chain_products=[{"id": 1001, "chain_id": 1, "product_id": 101}],
        prices=[_price(1001, 8, "3.10")],
    )
    r = api(pool).get(BASKET_URL, params={"town": "gornji-bogicevci", "eans": "A1"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["stores"] != []
    assert body["store_source"] == "town_radius"
    assert body["radius_km"] == 30.0
    assert body["radius_widened"] is True


def test_basket_mapped_town_with_chains_filter_empty_does_not_widen(api):
    # #181 rule: the town HAS mapping rows; the chains= filter empties the
    # result. Far-away fallback stores must NOT leak in — the empty result
    # stays empty (documented note path).
    pool = FakePool(
        town=MAPPED_TOWN,
        mapped_stores=[_store(7, "krk", "126330", "Trg 1")],
        has_mapping=True,
        radius_stores={15000.0: [_store(8, "boso", "OKUCANI", "Ulica 2")]},
        products={"A1": 101},
        chain_products=[{"id": 1001, "chain_id": 1, "product_id": 101}],
        prices=[],
    )
    r = api(pool).get(
        BASKET_URL, params={"town": "zagreb", "eans": "A1", "chains": "boso"}
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["stores"] == []
    assert body["cheapest"] is None
    assert body["store_source"] == "store_town"
    assert not _saw_widen_sql(pool)


def test_basket_town_without_coordinates_does_not_widen(api):
    # Plan semantics: towns without coordinates cannot widen; the note path
    # stays and no geospatial SQL is issued.
    pool = FakePool(
        town=COORDLESS_TOWN,
        mapped_stores=[],
        has_mapping=False,
        radius_stores={15000.0: [_store(7, "krk", "126330", "Trg 1")]},
        products={"A1": 101},
        chain_products=[{"id": 1001, "chain_id": 1, "product_id": 101}],
        prices=[],
    )
    r = api(pool).get(BASKET_URL, params={"town": "gornji-bogicevci", "eans": "A1"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["stores"] == []
    assert "note" in body
    assert body["store_source"] == "store_town"
    assert not _saw_widen_sql(pool)


def test_basket_fallback_respects_chains_filter(api):
    # The fallback honours the endpoint's chains contract: only stores of
    # the requested chains enter the widened set.
    pool = FakePool(
        town=STORELESS_TOWN,
        mapped_stores=[],
        has_mapping=False,
        radius_stores={
            15000.0: [
                _store(7, "krk", "126330", "Trg 1"),
                _store(8, "boso", "OKUCANI", "Ulica 2"),
            ]
        },
        products={"A1": 101},
        chain_products=[{"id": 1001, "chain_id": 1, "product_id": 101}],
        prices=[_price(1001, 8, "3.10")],
    )
    r = api(pool).get(
        BASKET_URL, params={"town": "gornji-bogicevci", "eans": "A1", "chains": "boso"}
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert [s["chain"] for s in body["stores"]] == ["boso"]
    assert body["store_source"] == "town_radius"


def test_basket_mapped_town_unchanged(api):
    # Regression guard: a town WITH mapped stores never widens and never
    # issues geospatial SQL; the mapping-existence flag rides on the town
    # row (#181 pattern), so no separate EXISTS probe is issued either.
    pool = FakePool(
        town=MAPPED_TOWN,
        mapped_stores=[_store(7, "krk", "126330", "Trg 1")],
        has_mapping=True,
        radius_stores={15000.0: [_store(8, "boso", "OKUCANI", "Ulica 2")]},
        products={"A1": 101},
        chain_products=[{"id": 1001, "chain_id": 1, "product_id": 101}],
        prices=[_price(1001, 7, "2.50")],
    )
    r = api(pool).get(BASKET_URL, params={"town": "zagreb", "eans": "A1"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["store_source"] == "store_town"
    assert body["radius_km"] is None
    assert body["radius_widened"] is False
    assert body["cheapest"]["store_code"] == "126330"
    assert not _saw_widen_sql(pool)
    assert not any("SELECT EXISTS" in s for s in pool.seen_sql)


# ---------------------------------------------------------------------------
# GET /v2/search/ and GET /v2/products/{ean}/ — _build_products_response
# ---------------------------------------------------------------------------

_PRODUCT = {
    "id": 101,
    "ean": "A1",
    "brand": None,
    "name": None,
    "quantity": "1",
    "unit": "kom",
}
_CP = {
    "id": 1001,
    "chain_id": 1,
    "product_id": 101,
    "code": "C1",
    "name": "ARTIKL A1",
    "brand": None,
    "category": None,
    "unit": "kom",
    "quantity": "1",
}
_CHAINS = [{"id": 1, "code": "krk"}, {"id": 2, "code": "boso"}]


def _product_pool(town, store_ids, radius_stores=None, **kw):
    return FakePool(
        town=town,
        store_ids=store_ids,
        radius_stores=radius_stores or {},
        products={"A1": 101},
        chain_products=[dict(_CP)],
        chains_rows=[dict(r) for r in _CHAINS],
        prices=[
            # store 7 (in the radius fallback set) prices the product;
            # store 8 does NOT — its price must stay out of scope.
            _price(1001, 7, "2.50"),
        ],
        **kw,
    )


def test_search_storeless_town_prices_radius_stores(api):
    # Without the fix: store_ids == [] → no price rows → the payload's
    # chains carry min_price None everywhere (search looks unpriced).
    pool = _product_pool(
        STORELESS_TOWN,
        store_ids=[],  # v_store_town: no mappings
        has_mapping=False,
        radius_stores={15000.0: [_store(7, "krk", "126330", "Trg 1")]},
        matched_ids=[101],
    )
    # cp chain_id must match chains_rows for aggregation.
    r = api(pool).get(SEARCH_URL, params={"q": "artikl", "town": "gornji-bogicevci"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["products"] != []
    payload = body["products"][0]
    chains = {c["chain"]: c for c in payload["chains"]}
    # The radius store's price is in scope; only the krk chain row exists
    # (the single chain_product maps to chain_id 1 = krk).
    assert chains["krk"]["min_price"] == 2.50
    assert "boso" not in chains
    assert _saw_widen_sql(pool)
    # Round-3 critic blocker: the envelope must carry the provenance keys.
    assert body["store_source"] == "town_radius"
    assert body["radius_km"] == 15.0
    assert body["radius_widened"] is False


def test_product_detail_storeless_town_prices_radius_stores(api):
    pool = _product_pool(
        STORELESS_TOWN,
        store_ids=[],
        has_mapping=False,
        radius_stores={15000.0: [_store(7, "krk", "126330", "Trg 1")]},
    )
    r = api(pool).get("/v2/products/A1/", params={"town": "gornji-bogicevci"})
    assert r.status_code == 200, r.text
    payload = r.json()
    chains = {c["chain"]: c for c in payload["chains"]}
    assert chains["krk"]["min_price"] == 2.50
    assert "boso" not in chains
    assert _saw_widen_sql(pool)
    # Round-3 critic blocker: the payload must carry the provenance keys.
    assert payload["store_source"] == "town_radius"
    assert payload["radius_km"] == 15.0
    assert payload["radius_widened"] is False


def test_product_detail_fallback_chains_filter_widens_past_excluded_ring(api):
    # Round-2 critic defect: _build_products_response must pass chain_codes
    # into _radius_widen_stores. The 15 km ring holds ONLY the excluded
    # chain's store; with the filter honoured that ring is empty, so the
    # widening continues to 30 km and prices the requested chain's store.
    # Without the fix the unfiltered 15 km ring "succeeds" with the boso
    # store and the krk price at 20 km is never seen.
    pool = _product_pool(
        STORELESS_TOWN,
        store_ids=[],
        has_mapping=False,
        radius_stores={
            15000.0: [_store(8, "boso", "OKUCANI", "Ulica 2")],
            30000.0: [_store(7, "krk", "126330", "Trg 1")],
        },
    )
    r = api(pool).get(
        "/v2/products/A1/",
        params={"town": "gornji-bogicevci", "chains": "krk"},
    )
    assert r.status_code == 200, r.text
    payload = r.json()
    chains = {c["chain"]: c for c in payload["chains"]}
    assert chains["krk"]["min_price"] == 2.50
    # both rings carried the chains filter
    assert pool.ring_chains == [["krk"], ["krk"]]


def test_product_detail_fallback_chains_filter_stops_at_15km(api):
    # The chains filter must also honour the STOP condition: when the 15 km
    # ring already holds a requested-chain store, widening must not run on
    # to 30 km (and exactly one ring query is issued).
    pool = _product_pool(
        STORELESS_TOWN,
        store_ids=[],
        has_mapping=False,
        radius_stores={15000.0: [_store(7, "krk", "126330", "Trg 1")]},
    )
    r = api(pool).get(
        "/v2/products/A1/",
        params={"town": "gornji-bogicevci", "chains": "krk"},
    )
    assert r.status_code == 200, r.text
    payload = r.json()
    chains = {c["chain"]: c for c in payload["chains"]}
    assert chains["krk"]["min_price"] == 2.50
    assert pool.ring_chains == [["krk"]]


def test_search_fallback_chains_filter_widens_past_excluded_ring(api):
    # Round-3 critic defect: the search path must get the same regression
    # as the product path. The 15 km ring holds ONLY the excluded chain's
    # store; with the filter honoured that ring is empty, the widening
    # continues to 30 km and prices the requested chain's store.
    pool = _product_pool(
        STORELESS_TOWN,
        store_ids=[],
        has_mapping=False,
        radius_stores={
            15000.0: [_store(8, "boso", "OKUCANI", "Ulica 2")],
            30000.0: [_store(7, "krk", "126330", "Trg 1")],
        },
        matched_ids=[101],
    )
    r = api(pool).get(
        SEARCH_URL,
        params={"q": "artikl", "town": "gornji-bogicevci", "chains": "krk"},
    )
    assert r.status_code == 200, r.text
    body = r.json()
    payload = body["products"][0]
    chains = {c["chain"]: c for c in payload["chains"]}
    assert chains["krk"]["min_price"] == 2.50
    # both rings carried the requested chain filter
    assert pool.ring_chains == [["krk"], ["krk"]]
    # provenance: widened to the 30 km ring
    assert body["store_source"] == "town_radius"
    assert body["radius_km"] == 30.0
    assert body["radius_widened"] is True


def test_search_mapped_town_unchanged(api):
    # Regression guard: mapped town keeps its prices and skips legacy widening.
    pool = _product_pool(
        MAPPED_TOWN,
        store_ids=[7],
        has_mapping=True,
        radius_stores={15000.0: [_store(8, "boso", "OKUCANI", "Ulica 2")]},
        matched_ids=[101],
    )
    r = api(pool).get(SEARCH_URL, params={"q": "artikl", "town": "zagreb"})
    assert r.status_code == 200, r.text
    payload = r.json()["products"][0]
    chains = {c["chain"]: c for c in payload["chains"]}
    assert chains["krk"]["min_price"] == 2.50
    assert not _saw_widen_sql(pool)
    # Mapped town keeps the default legacy provenance.
    body = r.json()
    assert body["store_source"] == "store_town"
    assert body["radius_km"] is None
    assert body["radius_widened"] is False


# ---------------------------------------------------------------------------
# Round-4 critic defect: the provenance keys must be present on EVERY
# town-scoped response, including the empty-fallback paths.
# ---------------------------------------------------------------------------


def test_search_zero_match_still_carries_provenance(api):
    # Zero matched products: _build_products_response returns before town
    # resolution ever matters — the keys must still be emitted.
    pool = _product_pool(
        STORELESS_TOWN,
        store_ids=[],
        has_mapping=False,
        matched_ids=[],  # no product matches the query
    )
    r = api(pool).get(SEARCH_URL, params={"q": "artikl", "town": "gornji-bogicevci"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["products"] == []
    assert body["store_source"] == "store_town"
    assert body["radius_km"] is None
    assert body["radius_widened"] is False


def test_search_no_coordinates_still_carries_provenance(api):
    # Storeless town WITHOUT coordinates cannot widen; the empty scope is
    # still explained by the contract keys.
    pool = _product_pool(
        COORDLESS_TOWN,
        store_ids=[],
        has_mapping=False,
        radius_stores={15000.0: [_store(7, "krk", "126330", "Trg 1")]},
        matched_ids=[101],
    )
    r = api(pool).get(SEARCH_URL, params={"q": "artikl", "town": "gornji-bogicevci"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["store_source"] == "store_town"
    assert body["radius_km"] is None
    assert body["radius_widened"] is False
    assert not _saw_widen_sql(pool)


def test_search_empty_rings_still_carry_provenance(api):
    # Both rings find nothing (e.g. the chains filter excludes every store):
    # the defaults survive, no crash, keys present.
    pool = _product_pool(
        STORELESS_TOWN,
        store_ids=[],
        has_mapping=False,
        radius_stores={},  # nothing in 15 km or 30 km
        matched_ids=[101],
    )
    r = api(pool).get(SEARCH_URL, params={"q": "artikl", "town": "gornji-bogicevci"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["store_source"] == "store_town"
    assert body["radius_km"] is None
    assert body["radius_widened"] is False
    # product detail takes the same path (payload, not envelope)
    r2 = api(pool).get("/v2/products/A1/", params={"town": "gornji-bogicevci"})
    assert r2.status_code == 200, r2.text
    payload = r2.json()
    assert payload["store_source"] == "store_town"
    assert payload["radius_km"] is None
    assert payload["radius_widened"] is False
