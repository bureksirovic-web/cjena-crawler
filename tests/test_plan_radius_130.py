"""Issue bureksirovic-web/cjena-hr#130 (S2, GOAL F2 "never an empty page") —
POST /v2/basket/plan/ radius widening for storeless towns.

The stores endpoint got its town_radius fallback in #130/#181, but the plan
endpoint still answered recommendation "none" / stores_considered 0 for a
town with no stores of its own, even when stores were a few km away (live
case: gornji-bogicevci — 0 cjena.store_town rows, coords 45.25944/17.23611,
26 geocoded stores within 15 km, Nova Gradiška ~12 km away).

Fix under test (service/routers/v2.py, basket_plan handler ONLY):
1. the town's OWN stores are used when they exist (never widened);
2. when the town has NO stores of its own AND has coordinates, the plan
   widens to a geospatial radius search around the town centre: 15 km
   first, then 30 km with `radius_widened: true` (the note);
3. the response carries the additive keys `store_source` ("store_town" /
   "town_radius"), `radius_km` (the widening radius, null when the town's
   own stores were used) and `radius_widened`;
4. no regression of #180: the widened set goes through the same
   nearest-MAX_PLAN_STORES (80) cap, `stores_considered` keeps its meaning;
5. a storeless town without coordinates, or with no stores within 30 km,
   keeps the previous honest "none" (GOAL F2 is about not hiding reachable
   stores, not about inventing coverage).

Falsification: tests 1, 2 and 6 FAIL against the pre-fix handler (the
response has no store_source/radius_km/radius_widened keys and the
recommendation is "none" with stores_considered 0); tests 3, 4 and 5 pass
both before and after (they pin the no-widens guards). The live-DB tests
run against real Postgres (seeded cjena_api_test by default; the storeless
towns with geocoded neighbours live in the live cjena DB — run with
TEST_DB=cjena CJENA_REQUIRE_V2_DB=1) and skip with a measured reason when
the DB under test has no geocoded stores near a storeless town.
"""

from __future__ import annotations

import datetime as dt
from decimal import Decimal
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

PLAN_URL = "/v2/basket/plan/"

# Storeless towns (live cjena DB, verified 2026-12-07): gornji-bogicevci,
# arapovac and apsevci have geocoded stores within 15 km; begluci has none
# within 15 km but stores within 30 km — the widening case.
STORELESS_TOWNS = ("gornji-bogicevci", "arapovac", "apsevci", "begluci")


class FakePool:
    """In-memory stand-in for the read-only v2 pool (same dispatch shape as
    tests/test_api_basket_plan.py), extended for the #130 widening: the
    geospatial radius query is dispatched by its radius argument (metres),
    so a test can make the 15 km ring empty and answer the 30 km one.
    Records (sql, args) for every call."""

    def __init__(
        self,
        *,
        town: dict[str, Any] | None = None,
        stores: list[dict[str, Any]] | None = None,
        radius_by_m: dict[float, list[dict[str, Any]]] | None = None,
        radius_stores: list[dict[str, Any]] | None = None,
        products: dict[str, int] | None = None,
        chain_products: list[dict[str, Any]] | None = None,
        prices: list[dict[str, Any]] | None = None,
    ) -> None:
        self.town = town
        self.stores = stores or []
        self.radius_by_m = radius_by_m
        self.radius_stores = radius_stores or []
        self.products = products or {}
        self.chain_products = chain_products or []
        self.prices = prices or []
        self.queries: list[tuple[str, tuple[Any, ...]]] = []
        self.radius_calls: list[float] = []

    async def fetchrow(self, sql: str, *args: Any):
        self.queries.append((sql, args))
        if "FROM cjena.towns" in sql:
            return dict(self.town) if self.town else None
        return None

    async def fetch(self, sql: str, *args: Any):
        self.queries.append((sql, args))
        if "FROM cjena.store_town" in sql:
            return [dict(r) for r in self.stores]
        if "FROM public.stores" in sql:
            # The #130 widening query: args[0] is the radius in metres.
            radius_m = float(args[0])
            self.radius_calls.append(radius_m)
            if self.radius_by_m is not None:
                return [dict(r) for r in self.radius_by_m.get(radius_m, [])]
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
            store_ids = args[2] if len(args) > 2 else None
            rows = [
                dict(r)
                for r in self.prices
                if r["chain_product_id"] in cps
                and (store_ids is None or r["store_id"] in set(store_ids))
            ]
            return rows
        return []


TOWN_STORELESS = {
    "id": 7,
    "slug": "gornji-bogicevci",
    "name": "Gornji Bogićevci",
    "lat": 45.25944,
    "lon": 17.23611,
}
TOWN_STORELESS_NO_COORDS = {
    "id": 8,
    "slug": "tekici",
    "name": "Tekići",
    "lat": None,
    "lon": None,
}
TOWN_WITH_STORES = {
    "id": 1,
    "slug": "virovitica",
    "name": "Virovitica",
    "lat": 45.83448,
    "lon": 17.38555,
}


def _store(sid: int, chain: str, code: str, addr: str) -> dict[str, Any]:
    return {
        "store_id": sid,
        "chain_code": chain,
        "store_code": code,
        "address": addr,
        "lat": 45.3,
        "lon": 17.2,
    }


def _price(cp: int, sid: int, eff: float) -> dict[str, Any]:
    return {
        "chain_product_id": cp,
        "store_id": sid,
        "price_date": dt.date(2026, 12, 6),
        "eff_price": Decimal(str(eff)),
        "regular_price": Decimal(str(eff)),
        "special_price": None,
        "unit_price": Decimal(str(eff)),
    }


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
# 1. A storeless town with coords gets a plan from the 15 km radius search
#    (the GOAL F2 core case — pre-fix: recommendation "none", 0 stores).
# ---------------------------------------------------------------------------


def test_storeless_town_with_coords_gets_plan_from_radius(api):
    pool = FakePool(
        town=TOWN_STORELESS,
        stores=[],  # no store_town rows for this town
        radius_stores=[
            _store(1, "plodine", "P1", "Near street 1"),
            _store(2, "konzum", "K2", "Near street 2"),
        ],
        products={"X": 101},
        chain_products=[
            {"id": 1001, "chain_id": 1, "product_id": 101},
            {"id": 1002, "chain_id": 2, "product_id": 101},
        ],
        prices=[_price(1001, 1, 1.00), _price(1002, 2, 2.00)],
    )
    r = api(pool).post(
        PLAN_URL, json={"town": "gornji-bogicevci", "items": [{"ean": "X", "qty": 1}]}
    )
    assert r.status_code == 200, r.text
    body = r.json()
    # GOAL F2: not an empty page.
    assert body["recommendation"] == "single"
    assert body["stores_considered"] == 2
    assert body["single"]["store_id"] == "1"
    assert body["single"]["total"] == 1.00
    # The widening note fields.
    assert body["store_source"] == "town_radius"
    assert body["radius_km"] == 15.0
    assert body["radius_widened"] is False
    # Only the 15 km query ran (the 30 km query is not needed).
    assert pool.radius_calls == [15000.0]
    # The widening query is the #181 geospatial form (GiST-compatible).
    widening = [sql for sql, _ in pool.queries if "earth_box" in sql]
    assert len(widening) == 1
    assert "earth_distance" in widening[0]


# ---------------------------------------------------------------------------
# 2. Empty 15 km ring → widen to 30 km and NOTE it (radius_widened).
# ---------------------------------------------------------------------------


def test_storeless_town_widens_to_30km_and_notes_it(api):
    pool = FakePool(
        town=TOWN_STORELESS,
        stores=[],
        radius_by_m={
            15000.0: [],  # nothing within 15 km
            30000.0: [_store(5, "spar", "S5", "Far street 5")],  # but within 30
        },
        products={"X": 101},
        chain_products=[{"id": 1005, "chain_id": 5, "product_id": 101}],
        prices=[_price(1005, 5, 3.00)],
    )
    r = api(pool).post(
        PLAN_URL, json={"town": "gornji-bogicevci", "items": [{"ean": "X", "qty": 1}]}
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["recommendation"] == "single"
    assert body["stores_considered"] == 1
    assert body["store_source"] == "town_radius"
    assert body["radius_km"] == 30.0
    # The note: the response says the radius was widened.
    assert body["radius_widened"] is True
    # Both rings were tried, 15 km first.
    assert pool.radius_calls == [15000.0, 30000.0]


# ---------------------------------------------------------------------------
# 3. Nothing within 30 km → the honest "none" stands (no invented coverage).
# ---------------------------------------------------------------------------


def test_storeless_town_beyond_30km_stays_none(api):
    pool = FakePool(
        town=TOWN_STORELESS,
        stores=[],
        radius_by_m={15000.0: [], 30000.0: []},
        products={"X": 101},
        chain_products=[{"id": 1001, "chain_id": 1, "product_id": 101}],
        prices=[_price(1001, 999, 1.00)],  # price at a store outside any ring
    )
    r = api(pool).post(
        PLAN_URL, json={"town": "gornji-bogicevci", "items": [{"ean": "X", "qty": 1}]}
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["recommendation"] == "none"
    assert body["stores_considered"] == 0
    assert body["store_source"] == "store_town"
    assert body["radius_km"] is None
    assert body["radius_widened"] is False
    # Both rings were tried before giving up.
    assert pool.radius_calls == [15000.0, 30000.0]


# ---------------------------------------------------------------------------
# 4. A storeless town WITHOUT coordinates cannot widen (previous behaviour).
# ---------------------------------------------------------------------------


def test_storeless_town_without_coords_stays_none(api):
    pool = FakePool(
        town=TOWN_STORELESS_NO_COORDS,
        stores=[],
        radius_stores=[_store(1, "plodine", "P1", "x")],  # must NOT be used
        products={"X": 101},
        chain_products=[{"id": 1001, "chain_id": 1, "product_id": 101}],
        prices=[_price(1001, 1, 1.00)],
    )
    r = api(pool).post(
        PLAN_URL, json={"town": "tekici", "items": [{"ean": "X", "qty": 1}]}
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["recommendation"] == "none"
    assert body["stores_considered"] == 0
    assert body["store_source"] == "store_town"
    assert body["radius_km"] is None
    assert body["radius_widened"] is False
    assert pool.radius_calls == []  # no widening query ran


# ---------------------------------------------------------------------------
# 5. A town WITH its own stores never widens (#180/#147/#89 untouched).
# ---------------------------------------------------------------------------


def test_town_with_own_stores_never_widens(api):
    pool = FakePool(
        town=TOWN_WITH_STORES,
        stores=[_store(1, "plodine", "P1", "Own street 1")],
        radius_stores=[_store(2, "spar", "S2", "Far street 2")],  # must NOT be used
        products={"X": 101},
        chain_products=[{"id": 1001, "chain_id": 1, "product_id": 101}],
        prices=[_price(1001, 1, 2.00)],
    )
    r = api(pool).post(
        PLAN_URL, json={"town": "virovitica", "items": [{"ean": "X", "qty": 1}]}
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["recommendation"] == "single"
    assert body["stores_considered"] == 1
    assert body["single"]["store_id"] == "1"
    assert body["store_source"] == "store_town"
    assert body["radius_km"] is None
    assert body["radius_widened"] is False
    assert pool.radius_calls == []  # no widening query ran


# ---------------------------------------------------------------------------
# 6. #180 bound preserved on the widened set: >80 radius stores → capped at
#    MAX_PLAN_STORES, stores_considered stays the cap. cjena-hr#247: the cap
#    selects by COMPLETE-basket price FIRST, so the far cheap store (sid
#    100, 0.01) now WINS. Falsification: without the cap stores_considered
#    is 100; pre-#247 the far store was dropped and sid 1 (1.00) won.
# ---------------------------------------------------------------------------


def test_widened_set_is_capped_at_80_nearest(api):
    town_lat, town_lon = 45.0, 17.0
    stores = []
    prices = []
    for sid in range(1, 101):
        # Planar distance from the town centre grows with sid: the nearest
        # 80 are sids 1..80; sid 100 is the farthest.
        stores.append(
            {
                "store_id": sid,
                "chain_code": "plodine",
                "store_code": f"P{sid}",
                "address": f"Street {sid}",
                "lat": town_lat + sid * 0.01,
                "lon": town_lon,
            }
        )
        # Sid 100 (farthest) is the cheapest; sids 1..80 cost 1.00..1.80.
        eff = 0.01 if sid == 100 else 1.00 + (sid - 1) * 0.01
        prices.append(_price(1000 + sid, sid, eff))
    pool = FakePool(
        town={**TOWN_STORELESS, "lat": town_lat, "lon": town_lon},
        stores=[],
        radius_by_m={15000.0: stores},
        products={"X": 101},
        chain_products=[
            {"id": 1000 + sid, "chain_id": 1, "product_id": 101}
            for sid in range(1, 101)
        ],
        prices=prices,
    )
    r = api(pool).post(
        PLAN_URL, json={"town": "gornji-bogicevci", "items": [{"ean": "X", "qty": 1}]}
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["stores_considered"] == 80  # MAX_PLAN_STORES cap (#180)
    # cjena-hr#247 (orchestrator-granted flip): price-first selection on the
    # widened set — the far cheap store (sid 100, 0.01) is COMPLETE, so it
    # now WINS instead of being dropped by the old distance-only cap.
    assert body["recommendation"] == "single"
    assert body["single"]["store_id"] == "100"
    assert body["single"]["total"] == 0.01


# ---------------------------------------------------------------------------
# 7. Live-DB proof: storeless towns (gornji-bogicevci and others) get a
#    real plan. Runs against whatever DB the suite points at (cjena_api_test
#    by default; the live cjena DB via TEST_DB=cjena). Skips with a measured
#    reason when the DB under test has no geocoded stores near a storeless
#    town (cjena_api_test's slice has no earth_point rows at all).
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("slug", STORELESS_TOWNS)
def test_live_storeless_town_gets_plan(client, dbq, slug):
    town_rows = dbq("SELECT lat, lon FROM cjena.towns WHERE slug = $1", slug)
    if not town_rows:
        pytest.skip(f"{slug} not in the test DB")
    lat, lon = town_rows[0]["lat"], town_rows[0]["lon"]
    if lat is None or lon is None:
        pytest.skip(f"{slug} has no coordinates in the test DB")
    mapping = dbq(
        "SELECT COUNT(*) AS n FROM cjena.store_town WHERE town_slug = $1", slug
    )
    if mapping[0]["n"] != 0:
        pytest.skip(f"{slug} has its own stores in the test DB (not a widening case)")

    def _nearby_count(radius_m: float) -> int:
        rows = dbq(
            """
            SELECT COUNT(*) AS n
            FROM public.stores s
            WHERE s.earth_point IS NOT NULL
              AND s.earth_point && earth_box(ll_to_earth($2, $3), $1)
              AND earth_distance(s.earth_point, ll_to_earth($2, $3)) <= $1
            """,
            radius_m,
            lat,
            lon,
        )
        return int(rows[0]["n"])

    n15 = _nearby_count(15000.0)
    if n15 == 0:
        if _nearby_count(30000.0) == 0:
            pytest.skip(
                f"{slug}: no geocoded stores within 30 km in the test DB "
                "(cjena_api_test's slice has no earth_point rows)"
            )
        expected_radius = 30.0
    else:
        expected_radius = 15.0

    # Pick an EAN carried by a store within the expected radius, priced on
    # or before today (same availability rule as _LATEST_PRICES_SQL).
    ean_rows = dbq(
        """
        SELECT p.ean
        FROM public.prices pr
        JOIN public.chain_products cp ON cp.id = pr.chain_product_id
        JOIN public.products p ON p.id = cp.product_id
        WHERE pr.store_id = ANY(
              SELECT s.id
              FROM public.stores s
              WHERE s.earth_point IS NOT NULL
                AND s.earth_point && earth_box(ll_to_earth($2, $3), $1)
                AND earth_distance(s.earth_point, ll_to_earth($2, $3)) <= $1
            )
          AND pr.price_date <= CURRENT_DATE
          AND pr.available IS DISTINCT FROM FALSE
        GROUP BY p.ean
        ORDER BY COUNT(DISTINCT pr.store_id) DESC
        LIMIT 1
        """,
        expected_radius * 1000.0,
        lat,
        lon,
    )
    if not ean_rows:
        pytest.skip(f"{slug}: no priced EAN within {expected_radius} km in the test DB")
    ean = ean_rows[0]["ean"]

    r = client.post(PLAN_URL, json={"town": slug, "items": [{"ean": ean, "qty": 1}]})
    assert r.status_code == 200, r.text
    body = r.json()
    # GOAL F2: the storeless town gets a real plan, not an empty page.
    assert body["recommendation"] != "none", body
    assert body["stores_considered"] > 0
    assert body["store_source"] == "town_radius"
    assert body["radius_km"] == expected_radius
    assert body["radius_widened"] is (expected_radius == 30.0)
