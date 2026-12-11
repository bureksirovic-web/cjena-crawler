"""Endpoint-level fixture tests for ``GET /v2/basket/compare-trip``
(issue bureksirovic-web/cjena-hr#893).

These run against an in-memory ``FakePool`` standing in for the read-only v2
pool, so the endpoint's town resolution, candidate ranking, coordinate
signal, missing-items report and NET SAVING wiring are exercised
deterministically without a database. The real-database path (Drenje →
Đakovo against cjena_893_scratch) is proven separately in
tests/test_api_compare_trip_realdb.py.

Falsification standard: every test here fails without the endpoint (FastAPI
answers 404 for an unknown path) and passes with it.
"""

from __future__ import annotations

import datetime as dt
from decimal import Decimal
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

URL = "/v2/basket/compare-trip"


class FakePool:
    """In-memory stand-in for the read-only v2 pool, shaped for
    compare-trip's query set: town resolution, the candidate-town aggregate,
    per-town store lists, and the EAN → product → chain_product → price
    chain. Dispatches on SQL text and filters by query arguments."""

    def __init__(
        self,
        *,
        town: dict[str, Any] | None = None,
        stores_by_town: dict[str, list[dict[str, Any]]] | None = None,
        candidates: list[dict[str, Any]] | None = None,
        products: dict[str, int] | None = None,
        product_names: dict[str, str] | None = None,
        chain_products: list[dict[str, Any]] | None = None,
        prices: list[dict[str, Any]] | None = None,
    ) -> None:
        self.town = town
        self.stores_by_town = stores_by_town or {}
        self.candidates = candidates or []
        self.products = products or {}
        self.product_names = product_names or {}
        self.chain_products = chain_products or []
        self.prices = prices or []
        self.queries: list[str] = []

    async def fetchrow(self, sql: str, *args: Any):
        self.queries.append(sql)
        if "town_has_mapping" in sql:
            return dict(self.town) if self.town else None
        return None

    async def fetch(self, sql: str, *args: Any):
        self.queries.append(sql)
        if "coord_lat_avg" in sql:
            # The candidate-town aggregate query.
            return [dict(r) for r in self.candidates]
        if "FROM cjena.store_town st" in sql:
            # A per-town store list (local town or a candidate town).
            slug = args[0]
            return [dict(r) for r in self.stores_by_town.get(slug, [])]
        if "FROM public.products" in sql:
            eans = args[0]
            return [
                {"id": pid, "ean": ean, "name": self.product_names.get(ean, "")}
                for ean in eans
                if (pid := self.products.get(ean)) is not None
            ]
        if "FROM public.chain_products" in sql:
            pids = set(args[0])
            return [dict(r) for r in self.chain_products if r["product_id"] in pids]
        if "FROM public.prices" in sql:
            cps = set(args[0])
            store_ids = set(args[2]) if args[2] else None
            return [
                dict(r)
                for r in self.prices
                if r["chain_product_id"] in cps
                and (store_ids is None or r["store_id"] in store_ids)
            ]
        return []


def _price(cp: int, sid: int, eff: float) -> dict[str, Any]:
    return {
        "chain_product_id": cp,
        "store_id": sid,
        "price_date": dt.date(2026, 12, 6),
        "eff_price": Decimal(str(eff)),
        "regular_price": Decimal(str(eff)),
        "special_price": None,
        "unit_price": Decimal(str(eff)),
        "available": True,
    }


def _store(sid: int, chain: str, code: str, lat: float | None, lon: float | None):
    return {
        "store_id": sid,
        "chain_code": chain,
        "store_code": code,
        "address": f"addr-{sid}",
        "store_type": "grocery",
        "lat": lat,
        "lon": lon,
    }


@pytest.fixture
def api(monkeypatch):
    """Return a callable building a TestClient backed by a FakePool."""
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


# ---------------------------------------------------------------------------
# Acceptance criterion 2: a town with no coordinates is SIGNALLED (400), so
# the UI hides the trip card instead of showing a wrong distance.
# ---------------------------------------------------------------------------


def test_local_town_without_coords_signals_400(api):
    # The local town row has no coords AND its store has no coords.
    pool = FakePool(
        town={
            "id": 1,
            "slug": "novoselo",
            "name": "Novo Selo",
            "lat": None,
            "lon": None,
            "town_has_mapping": True,
        },
        stores_by_town={"novoselo": [_store(1, "spar", "S1", None, None)]},
    )
    r = api(pool).get(URL, params={"town": "novoselo", "eans": "X"})
    assert r.status_code == 400, r.text
    assert "coordinate" in r.json()["detail"].lower()


def test_candidate_town_without_coords_is_excluded_and_listed(api):
    # Local town has coords; a candidate town HAS stores but NEITHER store
    # coords NOR town coords → it must be signalled in
    # excluded_towns_without_coords, never given a wrong distance.
    pool = FakePool(
        town={
            "id": 1,
            "slug": "drenje",
            "name": "Drenje",
            "lat": 45.38,
            "lon": 18.28,
            "town_has_mapping": True,
        },
        stores_by_town={
            "drenje": [_store(1, "boso", "B1", 45.38, 18.28)],
            "bezcoords": [_store(2, "spar", "S2", None, None)],
        },
        candidates=[
            {
                "slug": "bezcoords",
                "name": "Bez Koords",
                "town_lat": None,
                "town_lon": None,
                "store_count": 5,
                "stores_with_coords": 0,
                "coord_lat_avg": None,
                "coord_lon_avg": None,
            }
        ],
        products={"X": 101},
        chain_products=[{"id": 1001, "chain_id": 1, "product_id": 101}],
        prices=[_price(1001, 1, 1.0)],
    )
    r = api(pool).get(URL, params={"town": "drenje", "eans": "X", "radius_km": 500})
    assert r.status_code == 200, r.text
    body = r.json()
    excl = {t["slug"] for t in body["excluded_towns_without_coords"]}
    assert "bezcoords" in excl
    # It is NOT offered as an option (no wrong distance).
    assert "bezcoords" not in {o["town"]["slug"] for o in body["options"]}


# ---------------------------------------------------------------------------
# Acceptance criterion 3 at the endpoint level: the NET SAVING wiring,
# including the CITY-LACKS-ITEMS case — the city cannot supply the basket,
# so net_saving is None (never fabricated) and the missing item is reported
# BY NAME.
# ---------------------------------------------------------------------------


def test_city_lacks_items_reports_missing_and_no_saving(api):
    # Local town: one store carries X, Y and Z (total known).
    # Candidate city: store A carries X, store B carries Y, NOBODY carries Z
    #   → no single store and no pair can complete the basket → city_total
    #   is None → net_saving is None, and Z is reported missing by name.
    pool = FakePool(
        town={
            "id": 1,
            "slug": "drenje",
            "name": "Drenje",
            "lat": 45.38,
            "lon": 18.28,
            "town_has_mapping": True,
        },
        stores_by_town={
            "drenje": [_store(1, "boso", "B1", 45.38, 18.28)],
            "grad": [
                _store(2, "spar", "S2", 45.5, 18.4),
                _store(3, "konzum", "K3", 45.5, 18.4),
            ],
        },
        candidates=[
            {
                "slug": "grad",
                "name": "Grad",
                "town_lat": 45.5,
                "town_lon": 18.4,
                "store_count": 2,
                "stores_with_coords": 2,
                "coord_lat_avg": 45.5,
                "coord_lon_avg": 18.4,
            }
        ],
        products={"X": 101, "Y": 102, "Z": 103},
        product_names={"X": "Arbeida"},
        chain_products=[
            {"id": 1001, "chain_id": 1, "product_id": 101},
            {"id": 1002, "chain_id": 1, "product_id": 102},
            {"id": 1003, "chain_id": 1, "product_id": 103},
        ],
        prices=[
            # Local store 1 carries all three.
            _price(1001, 1, 2.0),
            _price(1002, 1, 3.0),
            _price(1003, 1, 4.0),
            # City store 2 carries X only; store 3 carries Y only. Z absent.
            _price(1001, 2, 1.0),
            _price(1002, 3, 1.0),
        ],
    )
    r = api(pool).get(URL, params={"town": "drenje", "eans": "X,Y,Z", "radius_km": 500})
    assert r.status_code == 200, r.text
    body = r.json()
    assert len(body["options"]) == 1
    opt = body["options"][0]
    # The city cannot supply Z: no single, no pair → no best_total, no saving.
    assert opt["single"] is None
    assert opt["pair"] is None
    assert opt["best_total"] is None
    assert opt["net_saving"] is None
    # Z is reported missing BY NAME (its product name), never dropped.
    missing = {m["ean"]: m["name"] for m in opt["missing_items"]}
    assert missing == {"Z": None}  # Z has no product name in this fixture
    # The local option IS complete (store 1 carries all three).
    assert body["local"]["single"]["total"] == 9.0


def test_net_saving_arithmetic_at_endpoint(api):
    # Local total 9.00 (2+3+4). City best single 6.00 (X@1 + Y@2 + Z@3 at
    # store 4). Round trip over a 10.00 km straight line → road 13.00 →
    # driven 26.00 → cost 26.00 * 0.20 = 5.20. net = 9 - 6 - 5.20 = -2.20.
    pool = FakePool(
        town={
            "id": 1,
            "slug": "drenje",
            "name": "Drenje",
            "lat": 45.38,
            "lon": 18.28,
            "town_has_mapping": True,
        },
        stores_by_town={
            "drenje": [_store(1, "boso", "B1", 45.38, 18.28)],
            "grad": [_store(4, "spar", "S4", 45.47, 18.36)],
        },
        candidates=[
            {
                "slug": "grad",
                "name": "Grad",
                "town_lat": 45.47,
                "town_lon": 18.36,
                "store_count": 1,
                "stores_with_coords": 1,
                "coord_lat_avg": 45.47,
                "coord_lon_avg": 18.36,
            }
        ],
        products={"X": 101, "Y": 102, "Z": 103},
        chain_products=[
            {"id": 1001, "chain_id": 1, "product_id": 101},
            {"id": 1002, "chain_id": 1, "product_id": 102},
            {"id": 1003, "chain_id": 1, "product_id": 103},
        ],
        prices=[
            _price(1001, 1, 2.0),
            _price(1002, 1, 3.0),
            _price(1003, 1, 4.0),
            # City store 4 carries all three, cheaper.
            _price(1001, 4, 1.0),
            _price(1002, 4, 2.0),
            _price(1003, 4, 3.0),
        ],
    )
    r = api(pool).get(URL, params={"town": "drenje", "eans": "X,Y,Z", "radius_km": 500})
    assert r.status_code == 200, r.text
    body = r.json()
    opt = body["options"][0]
    assert opt["best_total"] == 6.0
    # straight ≈ haversine(45.38,18.28 → 45.47,18.36) ≈ 10.9 km; road ≈ 14.2;
    # driven ≈ 28.4; cost ≈ 5.68; net ≈ 9 - 6 - 5.68 = -2.68. We assert the
    # invariant net == local - city - cost rather than a fragile float.
    assert opt["net_saving"] == pytest.approx(
        body["local"]["single"]["total"] - opt["best_total"] - opt["travel_cost"],
        abs=0.011,
    )
    assert opt["travel_cost"] == pytest.approx(opt["travel_km"] * 0.20, abs=0.01)
    assert opt["missing_items"] == []


# ---------------------------------------------------------------------------
# Candidate ranking: top MAX_COMPARE_TOWNS by store count; the local town is
# the baseline, never a candidate.
# ---------------------------------------------------------------------------


def test_candidates_ranked_by_store_count_and_local_excluded(api):
    pool = FakePool(
        town={
            "id": 1,
            "slug": "drenje",
            "name": "Drenje",
            "lat": 45.38,
            "lon": 18.28,
            "town_has_mapping": True,
        },
        stores_by_town={
            "drenje": [_store(1, "boso", "B1", 45.38, 18.28)],
            "a": [_store(2, "x", "X2", 45.4, 18.3)],
            "b": [_store(3, "y", "Y3", 45.4, 18.3)],
            "c": [_store(4, "z", "Z4", 45.4, 18.3)],
        },
        candidates=[
            {
                "slug": "drenje",
                "name": "Drenje",
                "town_lat": 45.38,
                "town_lon": 18.28,
                "store_count": 1,
                "stores_with_coords": 1,
                "coord_lat_avg": 45.38,
                "coord_lon_avg": 18.28,
            },
            {
                "slug": "a",
                "name": "A",
                "town_lat": 45.4,
                "town_lon": 18.3,
                "store_count": 30,
                "stores_with_coords": 30,
                "coord_lat_avg": 45.4,
                "coord_lon_avg": 18.3,
            },
            {
                "slug": "b",
                "name": "B",
                "town_lat": 45.4,
                "town_lon": 18.3,
                "store_count": 20,
                "stores_with_coords": 20,
                "coord_lat_avg": 45.4,
                "coord_lon_avg": 18.3,
            },
            {
                "slug": "c",
                "name": "C",
                "town_lat": 45.4,
                "town_lon": 18.3,
                "store_count": 10,
                "stores_with_coords": 10,
                "coord_lat_avg": 45.4,
                "coord_lon_avg": 18.3,
            },
            {
                "slug": "d",
                "name": "D",
                "town_lat": 45.4,
                "town_lon": 18.3,
                "store_count": 5,
                "stores_with_coords": 5,
                "coord_lat_avg": 45.4,
                "coord_lon_avg": 18.3,
            },
        ],
        products={"X": 101},
        chain_products=[{"id": 1001, "chain_id": 1, "product_id": 101}],
        prices=[_price(1001, 1, 1.0)],
    )
    r = api(pool).get(URL, params={"town": "drenje", "eans": "X", "radius_km": 500})
    assert r.status_code == 200, r.text
    body = r.json()
    slugs = [o["town"]["slug"] for o in body["options"]]
    # Top 3 by store count: a(30), b(20), c(10). Local (drenje) excluded;
    # d(5) falls outside the top 3.
    assert slugs == ["a", "b", "c"]
    assert "drenje" not in slugs


# ---------------------------------------------------------------------------
# Input bounds and unknown EANs.
# ---------------------------------------------------------------------------


def test_unknown_ean_is_reported_not_fatal(api):
    pool = FakePool(
        town={
            "id": 1,
            "slug": "drenje",
            "name": "Drenje",
            "lat": 45.38,
            "lon": 18.28,
            "town_has_mapping": True,
        },
        stores_by_town={"drenje": [_store(1, "boso", "B1", 45.38, 18.28)]},
        products={"X": 101},  # "MISSING" is unknown to the catalog
        chain_products=[{"id": 1001, "chain_id": 1, "product_id": 101}],
        prices=[_price(1001, 1, 1.0)],
    )
    r = api(pool).get(URL, params={"town": "drenje", "eans": "X,MISSING"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert "MISSING" in body["unknown_eans"]
    # The unknown item is missing everywhere, so the local option lacks it.
    assert {m["ean"] for m in body["local"]["missing_items"]} == {"MISSING"}


def test_radius_km_over_max_is_400(api):
    pool = FakePool(
        town={
            "id": 1,
            "slug": "drenje",
            "name": "Drenje",
            "lat": 45.38,
            "lon": 18.28,
            "town_has_mapping": True,
        },
        stores_by_town={"drenje": [_store(1, "boso", "B1", 45.38, 18.28)]},
    )
    r = api(pool).get(URL, params={"town": "drenje", "eans": "X", "radius_km": 900})
    assert r.status_code == 400


def test_unknown_town_is_404(api):
    pool = FakePool(town=None, stores_by_town={})
    r = api(pool).get(URL, params={"town": "nepostoji", "eans": "X"})
    assert r.status_code == 404


def test_empty_eans_is_400(api):
    pool = FakePool(
        town={
            "id": 1,
            "slug": "drenje",
            "name": "Drenje",
            "lat": 45.38,
            "lon": 18.28,
            "town_has_mapping": True,
        },
        stores_by_town={"drenje": [_store(1, "boso", "B1", 45.38, 18.28)]},
    )
    r = api(pool).get(URL, params={"town": "drenje", "eans": ""})
    assert r.status_code == 400


# ---------------------------------------------------------------------------
# S2-1 (#893): a 0-store town must never become an option — its town-row
# coordinates inside radius_km used to fill options with empty 0-store
# entries.
# ---------------------------------------------------------------------------


def test_zero_store_town_is_not_an_option(api):
    pool = FakePool(
        town={
            "id": 1,
            "slug": "drenje",
            "name": "Drenje",
            "lat": 45.38,
            "lon": 18.28,
            "town_has_mapping": True,
        },
        stores_by_town={"drenje": [_store(1, "boso", "B1", 45.38, 18.28)]},
        candidates=[
            {
                # 0 stores, but the town row HAS coordinates inside the
                # radius — the pre-fix behaviour offered it as an option
                # with an empty store list.
                "slug": "praznograd",
                "name": "Prazno Grad",
                "town_lat": 45.4,
                "town_lon": 18.3,
                "store_count": 0,
                "stores_with_coords": 0,
                "coord_lat_avg": None,
                "coord_lon_avg": None,
            }
        ],
        products={"X": 101},
        chain_products=[{"id": 1001, "chain_id": 1, "product_id": 101}],
        prices=[_price(1001, 1, 1.0)],
    )
    r = api(pool).get(URL, params={"town": "drenje", "eans": "X", "radius_km": 500})
    assert r.status_code == 200, r.text
    body = r.json()
    slugs = [o["town"]["slug"] for o in body["options"]]
    assert "praznograd" not in slugs
    assert body["options"] == []


# ---------------------------------------------------------------------------
# S2-2 (#893): NaN (and inf) must be rejected with 400, not smuggled past
# the bounds checks (NaN <= 0 and NaN > MAX are both False) into
# Decimal("NaN") comparisons → 500.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("param", ["radius_km", "km_cost"])
@pytest.mark.parametrize("bad", ["nan", "-nan", "inf", "-inf", "0", "-1"])
def test_bad_bound_values_are_400_not_500(api, param, bad):
    pool = FakePool(
        town={
            "id": 1,
            "slug": "drenje",
            "name": "Drenje",
            "lat": 45.38,
            "lon": 18.28,
            "town_has_mapping": True,
        },
        stores_by_town={"drenje": [_store(1, "boso", "B1", 45.38, 18.28)]},
    )
    params = {"town": "drenje", "eans": "X", param: bad}
    r = api(pool).get(URL, params=params)
    assert r.status_code == 400, r.text


def test_valid_bounds_still_accepted(api):
    # The tightened checks must not reject finite in-range values.
    pool = FakePool(
        town={
            "id": 1,
            "slug": "drenje",
            "name": "Drenje",
            "lat": 45.38,
            "lon": 18.28,
            "town_has_mapping": True,
        },
        stores_by_town={"drenje": [_store(1, "boso", "B1", 45.38, 18.28)]},
        products={"X": 101},
        chain_products=[{"id": 1001, "chain_id": 1, "product_id": 101}],
        prices=[_price(1001, 1, 1.0)],
    )
    r = api(pool).get(URL, params={"town": "drenje", "eans": "X", "radius_km": 10})
    assert r.status_code == 200, r.text


# ---------------------------------------------------------------------------
# cjena-crawler#219: an over-cap candidate town's pair_reason must not make
# the absolute "carried by no store" claim over the capped subset.
# ---------------------------------------------------------------------------


def test_over_cap_candidate_pair_reason_is_scoped(api):
    # The candidate town has 81 stores: 80 cluster stores carry X, and ONLY
    # the far store (outside the nearest-80 subset) carries Y. No store is
    # complete, so the #247 selection degenerates to the nearest 80 and Y is
    # uncarryable within the subset. The candidate pair_reason must be scoped
    # to the considered stores — the basket view prices Y in the far store,
    # so the absolute claim would contradict it for the same as_of.
    from service.routers.v2 import MAX_PLAN_STORES

    cluster = [
        _store(100 + i, "spar", f"C{i}", 45.4, 18.3)
        for i in range(1, MAX_PLAN_STORES + 1)
    ]
    far = [_store(100 + MAX_PLAN_STORES + 1, "spar", "FAR", 46.0, 18.3)]
    pool = FakePool(
        town={
            "id": 1,
            "slug": "drenje",
            "name": "Drenje",
            "lat": 45.38,
            "lon": 18.28,
            "town_has_mapping": True,
        },
        stores_by_town={
            "drenje": [_store(1, "boso", "B1", 45.38, 18.28)],
            "velike": cluster + far,
        },
        candidates=[
            {
                "slug": "velike",
                "name": "Velike",
                "town_lat": 45.4,
                "town_lon": 18.3,
                "store_count": MAX_PLAN_STORES + 1,
                "stores_with_coords": MAX_PLAN_STORES + 1,
                "coord_lat_avg": 45.4074,
                "coord_lon_avg": 18.3,
            }
        ],
        products={"X": 101, "Y": 102},
        chain_products=[
            {"id": 1001, "chain_id": 1, "product_id": 101},
            {"id": 1002, "chain_id": 1, "product_id": 102},
        ],
        prices=[_price(1001, 100 + i, 1.0) for i in range(1, MAX_PLAN_STORES + 1)]
        + [_price(1002, 100 + MAX_PLAN_STORES + 1, 2.0)],
    )
    r = api(pool).get(URL, params={"town": "drenje", "eans": "X,Y", "radius_km": 500})
    assert r.status_code == 200, r.text
    body = r.json()
    options = [o for o in body["options"] if o["town"]["slug"] == "velike"]
    assert options, body["options"]
    pair_reason = options[0]["pair_reason"]
    scoped = f"not carried by any of the {MAX_PLAN_STORES} stores considered"
    assert scoped in pair_reason, pair_reason
    assert "carried by no store" not in pair_reason, pair_reason


# ---------------------------------------------------------------------------
# Luna BLOCK (cjena-hr PR #1522, finding 2): the generated client schema for
# this endpoint was only `{ [key: string]: unknown }`, so clients could not
# type-check the trip totals, missing items, travel cost or savings. The
# route must declare concrete Pydantic response models, and the generated
# OpenAPI must carry them — not an empty object schema.
# ---------------------------------------------------------------------------


def _resolve_ref(spec: dict[str, Any], schema: dict[str, Any]) -> dict[str, Any]:
    """Follow $ref chains into components/schemas (bounded)."""
    seen = 0
    while "$ref" in schema and seen < 10:
        name = schema["$ref"].rsplit("/", 1)[-1]
        schema = spec["components"]["schemas"][name]
        seen += 1
    return schema


def _flat_types(schema: dict[str, Any]) -> set[str]:
    """Leaf JSON-schema type tokens of a schema (anyOf included)."""
    out: set[str] = set()
    if "type" in schema:
        out.add(schema["type"])
    for sub in schema.get("anyOf", []) + schema.get("oneOf", []):
        out |= _flat_types(sub)
    return out


def test_compare_trip_openapi_has_concrete_response_schema():
    # FAILS before the response_model exists: FastAPI publishes a bare
    # object schema (no $ref) for `-> dict[str, Any]`. PASSES after: the 200
    # response is a $ref to a component with concrete properties.
    from fastapi import FastAPI

    import service.routers.v2 as v2mod

    app = FastAPI()
    app.include_router(v2mod.router, prefix="/v2")
    spec = app.openapi()
    schema = spec["paths"]["/v2/basket/compare-trip"]["get"]["responses"]["200"][
        "content"
    ]["application/json"]["schema"]
    assert "$ref" in schema, f"compare-trip 200 schema is not a $ref: {schema}"
    top = _resolve_ref(spec, schema)
    props = top.get("properties", {})
    # Every top-level field the endpoint actually returns is declared.
    assert set(props) >= {
        "local_town",
        "local",
        "options",
        "excluded_towns_without_coords",
        "unknown_eans",
        "radius_km",
        "km_cost",
        "round_trip",
        "coverage",
        "rule",
    }, sorted(props)


def test_compare_trip_openapi_user_facing_fields_are_concrete():
    # The fields Luna's finding names — price totals, missing items, travel
    # cost, savings — must resolve to concrete typed schemas, never `{}`.
    from fastapi import FastAPI

    import service.routers.v2 as v2mod

    app = FastAPI()
    app.include_router(v2mod.router, prefix="/v2")
    spec = app.openapi()
    schema = spec["paths"]["/v2/basket/compare-trip"]["get"]["responses"]["200"][
        "content"
    ]["application/json"]["schema"]
    assert "$ref" in schema, f"no response model declared: {schema}"
    top = _resolve_ref(spec, schema)

    # options: array of objects carrying the per-town totals/savings.
    options_prop = _resolve_ref(spec, top["properties"]["options"])
    assert options_prop["type"] == "array"
    opt = _resolve_ref(spec, options_prop["items"])
    opt_props = opt["properties"]
    for field in (
        "town",
        "travel_km",
        "travel_cost",
        "single",
        "pair",
        "best_total",
        "net_saving",
        "missing_items",
        "coverage",
    ):
        assert field in opt_props, f"option.{field} missing from the schema"
    # savings + travel cost + best total are concrete numbers (nullable).
    for field in ("net_saving", "best_total", "travel_cost"):
        types = _flat_types(_resolve_ref(spec, opt_props[field]))
        assert "number" in types, f"{field} is not a number: {opt_props[field]}"
    # missing items carry ean + name.
    missing = _resolve_ref(spec, opt_props["missing_items"])
    assert missing["type"] == "array"
    item = _resolve_ref(spec, missing["items"])
    assert {"ean", "name"} <= set(item["properties"])
    # single carries the store total (nullable: anyOf with a null branch).
    single = _resolve_ref(spec, opt_props["single"])
    if "anyOf" in single:
        branch = next((b for b in single["anyOf"] if "$ref" in b), None)
        assert branch is not None, single
        single = _resolve_ref(spec, branch)
    assert "total" in single.get("properties", {}), single


def _rich_pool() -> FakePool:
    """Local town complete; one candidate with a pair only, one with a
    single; one candidate with stores but no coordinates (excluded)."""
    return FakePool(
        town={
            "id": 1,
            "slug": "drenje",
            "name": "Drenje",
            "lat": 45.38,
            "lon": 18.28,
            "town_has_mapping": True,
        },
        stores_by_town={
            "drenje": [_store(1, "boso", "B1", 45.38, 18.28)],
            # grad: store 2 carries X,Y; store 3 carries Z → pair only.
            "grad": [
                _store(2, "spar", "S2", 45.5, 18.4),
                _store(3, "konzum", "K3", 45.5, 18.4),
            ],
            # komplet: store 4 carries everything → single.
            "komplet": [_store(4, "spar", "S4", 45.6, 18.5)],
            # bezcoords: stores, but no coordinates anywhere → excluded.
            "bezcoords": [_store(5, "spar", "S5", None, None)],
        },
        candidates=[
            {
                "slug": "grad",
                "name": "Grad",
                "town_lat": 45.5,
                "town_lon": 18.4,
                "store_count": 2,
                "stores_with_coords": 2,
                "coord_lat_avg": 45.5,
                "coord_lon_avg": 18.4,
            },
            {
                "slug": "komplet",
                "name": "Komplet",
                "town_lat": 45.6,
                "town_lon": 18.5,
                "store_count": 1,
                "stores_with_coords": 1,
                "coord_lat_avg": 45.6,
                "coord_lon_avg": 18.5,
            },
            {
                "slug": "bezcoords",
                "name": "Bez Koords",
                "town_lat": None,
                "town_lon": None,
                "store_count": 5,
                "stores_with_coords": 0,
                "coord_lat_avg": None,
                "coord_lon_avg": None,
            },
        ],
        products={"X": 101, "Y": 102, "Z": 103},
        product_names={"X": "Arbeida"},
        chain_products=[
            {"id": 1001, "chain_id": 1, "product_id": 101},
            {"id": 1002, "chain_id": 1, "product_id": 102},
            {"id": 1003, "chain_id": 1, "product_id": 103},
        ],
        prices=[
            _price(1001, 1, 2.0),
            _price(1002, 1, 3.0),
            _price(1003, 1, 4.0),
            _price(1001, 2, 1.0),
            _price(1002, 2, 2.0),
            _price(1003, 3, 3.0),
            _price(1001, 4, 0.5),
            _price(1002, 4, 1.0),
            _price(1003, 4, 1.5),
        ],
    )


def test_compare_trip_response_payload_round_trips_through_model(api):
    # The REAL payload the endpoint returns must validate against the
    # declared response model with nothing dropped or invented: the model
    # round-trips byte-for-byte (model_dump == response JSON).
    import service.routers.v2 as v2mod

    model_cls = getattr(v2mod, "CompareTripResponse", None)
    assert model_cls is not None, "endpoint must declare a Pydantic response model"

    # Scenario A: complete local option, a pair-only option, a single option,
    # an excluded coordinate-less town — every field branch present.
    r = api(_rich_pool()).get(URL, params={"town": "drenje", "eans": "X,Y,Z"})
    assert r.status_code == 200, r.text
    body = r.json()
    # Spot-check the user-facing fields Luna's finding names.
    by_slug = {o["town"]["slug"]: o for o in body["options"]}
    assert body["local"]["single"]["total"] == 9.0
    pair_opt = by_slug["grad"]
    assert pair_opt["single"] is None
    assert pair_opt["pair"] is not None and len(pair_opt["pair"]["split"]) == 3
    assert pair_opt["net_saving"] is not None  # local total known → saving real
    assert by_slug["komplet"]["single"]["total"] == 3.0
    assert "bezcoords" in {t["slug"] for t in body["excluded_towns_without_coords"]}
    validated = model_cls.model_validate(body)
    assert validated.model_dump() == body

    # Scenario B: degraded — unknown EAN, local single None, missing items.
    pool = FakePool(
        town={
            "id": 1,
            "slug": "drenje",
            "name": "Drenje",
            "lat": 45.38,
            "lon": 18.28,
            "town_has_mapping": True,
        },
        stores_by_town={"drenje": [_store(1, "boso", "B1", 45.38, 18.28)]},
        products={"X": 101},  # "MISSING" is unknown to the catalog
        chain_products=[{"id": 1001, "chain_id": 1, "product_id": 101}],
        prices=[_price(1001, 1, 1.0)],
    )
    r = api(pool).get(URL, params={"town": "drenje", "eans": "X,MISSING"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["local"]["single"] is None
    assert body["unknown_eans"] == ["MISSING"]
    assert {m["ean"]: m["name"] for m in body["local"]["missing_items"]} == {
        "MISSING": None
    }
    validated = model_cls.model_validate(body)
    assert validated.model_dump() == body
