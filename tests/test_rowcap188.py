"""Issue bureksirovic-web/cjena-hr#188 (S2) — row cap + pagination on the
public store-list endpoints.

The back-review finding (evidence/back-review-2026-12-07, sonnet-crawler-6)
warned that public list endpoints can return unbounded rows. This lane
bounds and paginates the two public store-list endpoints:

- ``GET /v2/stores/`` (issue #17 endpoint; #130/#181 radius fallback kept)
- ``GET /v2/towns/{slug}/stores/`` (issue #15 mapping endpoint)

What changed (additive, backward-compatible):

- hard row cap ``MAX_STORES_PER_TOWN`` 500 -> 2000, generously above the
  largest town in the live DB (Zagreb: 713 mapped stores, measured
  2026-12-07), so no current town truncates at max limit;
- new ``offset`` query param (ge=0) — page beyond the first ``limit`` rows;
- new additive response keys ``has_more`` / ``total`` (and ``offset``,
  ``count``/``limit`` echo on /v2/towns/{slug}/stores/). Every pre-existing
  key and all row values are unchanged; the default ``limit`` stays 200, so
  demo-town responses (virovitica, zagreb) keep their rows byte-for-byte.

The #130/#181 geospatial fallback gate logic is untouched; only the
fallback page SQL gained ``OFFSET $6`` (a no-op at the default offset=0).

Test layers:
- Offline (FakePool, no DB): cap validation, offset reaching the SQL,
  has_more/total arithmetic on both the mapping and the fallback path,
  and the pre-existing response keys surviving.
- Live DB (``client``/``dbq`` fixtures, seeded cjena_api_test by default):
  pagination covers EVERY mapped row of the largest town (picks computed
  dynamically from the mapping — no hardcoded fixture), totals match an
  independent SQL count, and the cap accepts the documented maximum.
  ``CJENA_REQUIRE_V2_DB=1`` turns a missing DSN into a failure.
"""

from __future__ import annotations

from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

STORES_URL = "/v2/stores/"
TOWNS_STORES_URL = "/v2/towns/{slug}/stores/"


class FakePool:
    """In-memory stand-in for the read-only v2 pool. Dispatches on SQL
    content like tests/test_stores_radius_181.py, extended with a
    ``count(*)`` branch for the issue #188 total queries. Records every
    (sql, args) pair so tests can assert what reached the database."""

    def __init__(
        self,
        *,
        town: dict[str, Any] | None = None,
        stores: list[dict[str, Any]] | None = None,
        radius_stores: list[dict[str, Any]] | None = None,
        total: int = 0,
        fallback_total: int = 0,
    ) -> None:
        self.town = town
        self.stores = stores or []
        self.radius_stores = radius_stores or []
        self.total = total
        self.fallback_total = fallback_total
        self.queries: list[tuple[str, tuple[Any, ...]]] = []

    async def fetchrow(self, sql: str, *args: Any):
        self.queries.append((sql, args))
        if "FROM cjena.towns" in sql:
            return dict(self.town) if self.town else None
        return None

    async def fetch(self, sql: str, *args: Any):
        self.queries.append((sql, args))
        # Issue #188 page queries carry `count(*) OVER () AS total_count`;
        # inject it so the endpoint's has_more/total logic is exercised.
        if "FROM cjena.store_town" in sql:
            return [{**dict(r), "total_count": self.total} for r in self.stores]
        if "FROM public.stores" in sql:
            # checked AFTER store_town: the mapping query JOINs public.stores
            return [
                {**dict(r), "total_count": self.fallback_total}
                for r in self.radius_stores
            ]
        return []


TOWN_MAPPED: dict[str, Any] = {
    "id": 1,
    "slug": "testtown",
    "name": "Testtown",
    "municipality": None,
    "county": None,
    "lat": 45.82,
    "lon": 15.99,
    "town_has_mapping": True,
}


def _town_store(chain: str, code: str) -> dict[str, Any]:
    return {
        "chain_code": chain,
        "store_code": code,
        "address": "Some street 1",
        "city": "Testtown",
        "zipcode": "10000",
        "lat": 45.82,
        "lon": 15.99,
        "store_type": None,
        "imported": True,
    }


def _radius_store(sid: int, chain: str, code: str) -> dict[str, Any]:
    return {
        "store_id": sid,
        "chain_code": chain,
        "store_code": code,
        "store_type": None,
        "address": "Some street 1",
        "city": "Testtown",
        "zipcode": "10000",
        "lat": 45.82,
        "lon": 15.99,
        "distance_m": 123.0,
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
        # _v2db() resolves settings.get_v2_db() per request — patch getter.
        monkeypatch.setattr(settings, "get_v2_db", lambda: pool)
        app = FastAPI()
        # Mount exactly as service/main.py does (prefix="/v2").
        app.include_router(v2mod.router, prefix="/v2")
        return TestClient(app)

    return _client


# ---------------------------------------------------------------------------
# 1. The documented cap is a real constant and bounds validation.
# ---------------------------------------------------------------------------


def test_cap_constant_is_2000():
    import service.routers.v2 as v2mod

    # Guards against silent drift of the documented cap (issue #188).
    assert v2mod.MAX_STORES_PER_TOWN == 2000


@pytest.mark.parametrize(
    "url", [STORES_URL + "?town=testtown", TOWNS_STORES_URL.format(slug="x")]
)
def test_cap_and_offset_validation(api, url):
    client = api(FakePool(town=dict(TOWN_MAPPED)))
    # The documented maximum is accepted ...
    r = client.get(f"{url}&limit=2000" if "?" in url else f"{url}?limit=2000")
    assert r.status_code == 200, r.text
    # ... one above it is rejected (422 before any SQL runs) ...
    sep = "&" if "?" in url else "?"
    r = client.get(f"{url}{sep}limit=2001")
    assert r.status_code == 422, r.text
    # ... limit=0 and negative offsets are rejected too.
    assert client.get(f"{url}{sep}limit=0").status_code == 422
    assert client.get(f"{url}{sep}offset=-1").status_code == 422


# ---------------------------------------------------------------------------
# 2. /v2/towns/{slug}/stores/ — offset reaches the SQL; indicators correct.
# ---------------------------------------------------------------------------


def test_town_stores_offset_reaches_sql(api):
    pool = FakePool(town=dict(TOWN_MAPPED), stores=[_town_store("spar", "S1")])
    r = api(pool).get("/v2/towns/testtown/stores/?limit=1&offset=7")
    assert r.status_code == 200, r.text
    page_sql_args = [args for sql, args in pool.queries if "LIMIT $3" in sql]
    assert page_sql_args, "page query not issued"
    # args: slug, chain_filter, limit, offset
    assert page_sql_args[0][3] == 7


def test_town_stores_indicators(api):
    # 2 of 5 rows on this page -> has_more true, total 5.
    pool = FakePool(
        town=dict(TOWN_MAPPED),
        stores=[_town_store("spar", "S1"), _town_store("spar", "S2")],
        total=5,
    )
    body = api(pool).get("/v2/towns/testtown/stores/?limit=2").json()
    assert body["count"] == 2
    assert body["limit"] == 2
    assert body["offset"] == 0
    assert body["total"] == 5
    assert body["has_more"] is True
    # Last page: offset 4 -> 1 row, no more.
    pool2 = FakePool(
        town=dict(TOWN_MAPPED),
        stores=[_town_store("spar", "S5")],
        total=5,
    )
    body2 = api(pool2).get("/v2/towns/testtown/stores/?limit=2&offset=4").json()
    assert body2["count"] == 1
    assert body2["has_more"] is False
    assert body2["total"] == 5


# ---------------------------------------------------------------------------
# 3. /v2/stores/ — mapping path indicators; fallback path indicators;
#    pre-existing keys survive.
# ---------------------------------------------------------------------------


def test_stores_mapping_path_indicators(api):
    pool = FakePool(
        town=dict(TOWN_MAPPED),
        stores=[_radius_store(1, "spar", "S1")],
        total=10,
    )
    body = api(pool).get("/v2/stores/?town=testtown&limit=1").json()
    assert body["total"] == 10
    assert body["has_more"] is True
    assert body["count"] == 1
    assert body["source"] == "store_town"


def test_stores_fallback_path_indicators(api):
    # Unmapped town WITH coords and an empty mapping -> #130 fallback runs;
    # the total comes from the fallback (earth_box) count query.
    pool = FakePool(
        town={**TOWN_MAPPED, "town_has_mapping": False},
        stores=[],
        radius_stores=[_radius_store(901, "spar", "S9")],
        total=0,
        fallback_total=3,
    )
    body = api(pool).get("/v2/stores/?town=testtown&radius_km=10").json()
    assert body["source"] == "town_radius"
    assert body["radius_applied_km"] == 10
    assert body["total"] == 3  # fallback count, not the mapping count
    assert body["has_more"] is True  # 1 of 3 on this page
    assert body["count"] == 1


def test_stores_preexisting_keys_survive(api):
    pool = FakePool(town=dict(TOWN_MAPPED), stores=[_radius_store(1, "spar", "S1")])
    body = api(pool).get("/v2/stores/?town=testtown").json()
    # Every key the endpoint returned before #188 is still present ...
    for key in (
        "town",
        "town_name",
        "radius_km",
        "count",
        "limit",
        "stores",
        "source",
        "radius_applied_km",
    ):
        assert key in body, key
    # ... with unchanged semantics: count stays the page length.
    assert body["count"] == len(body["stores"])
    assert body["radius_km"] is None
    assert body["limit"] == 200  # default page size untouched


# ---------------------------------------------------------------------------
# 4. Live DB — pagination covers every row of the largest town; totals are
#    exact; the cap accepts the documented maximum.
# ---------------------------------------------------------------------------


def _largest_town(dbq) -> str:
    rows = dbq(
        """
        SELECT town_slug, count(*) AS n
        FROM cjena.store_town
        GROUP BY town_slug
        ORDER BY n DESC, town_slug
        LIMIT 1
        """
    )
    assert rows, "test DB has no cjena.store_town rows"
    return rows[0]["town_slug"]


def test_live_stores_pagination_covers_every_row(client, dbq):
    town = _largest_town(dbq)
    # Independent expectation: the exact join the endpoint performs, as a
    # MULTISET (the seed DB can hold duplicate mapping rows — e.g. the test
    # DB has tommy/10142 twice — and the endpoint counts/returns rows, not
    # distinct pairs).
    expected = sorted(
        (r["chain_code"], r["store_code"])
        for r in dbq(
            """
            SELECT c.code AS chain_code, s.code AS store_code
            FROM cjena.store_town st
            JOIN cjena.towns t ON t.slug = st.town_slug
            JOIN public.chains c ON c.code::text = st.chain_code
            JOIN public.stores s ON s.chain_id = c.id
                 AND s.code::text = st.store_code
            WHERE st.town_slug = $1
            """,
            town,
        )
    )
    assert expected, f"no joined rows for {town} — seed too small"

    seen: list[tuple[str, str]] = []
    offset = 0
    pages = 0
    page_size = 10  # small enough that even the largest joined set paginates
    first = client.get(f"/v2/stores/?town={town}&limit={page_size}")
    assert first.status_code == 200, first.text
    body = first.json()
    assert body["total"] == len(expected), (
        f"total {body['total']} != independent count {len(expected)}"
    )
    while True:
        pages += 1
        seen.extend((s["chain_code"], s["store_code"]) for s in body["stores"])
        if not body["has_more"]:
            break
        assert pages < 100, "pagination did not terminate"
        offset += page_size
        r = client.get(f"/v2/stores/?town={town}&limit={page_size}&offset={offset}")
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["offset"] == offset
        assert len(body["stores"]) <= page_size

    assert sorted(seen) == expected, (
        f"paged rows != full row set; missing="
        f"{sorted(set(expected) - set(seen))}, extra={sorted(set(seen) - set(expected))}"
    )
    assert pages >= 2, (
        f"only {pages} page(s) for {len(expected)} rows — pagination not "
        "exercised (seed changed?)"
    )


def test_live_towns_stores_pagination_covers_every_row(client, dbq):
    town = _largest_town(dbq)
    # cjena-hr#46 (Luna FIX): build the expected slug set with the SAME
    # normalization and seat criteria as the endpoint query. The query
    # strips the administrative prefixes ^(Grad |Općina |Town of |
    # Municipality of ) case-insensitively from BOTH the picked town's
    # municipality and every member's municipality, and expands only when
    # the picked seat's normalized municipality equals its own name inside
    # a non-empty county. Matching the raw municipality against
    # [name, "Grad {name}"] under-counts seats whose registry label uses
    # Općina / Town of / Municipality of: the endpoint lists their
    # settlements, the expectation does not, and the pagination totals
    # disagree.
    prefix = r"^(Grad |Općina |Town of |Municipality of )"
    picked = dbq(
        """
        SELECT name, county,
               regexp_replace(municipality, $1, '', 'i') AS municipality_name
        FROM cjena.towns
        WHERE slug = $2
        """,
        prefix,
        town,
    )[0]
    slugs = [town]
    if picked["municipality_name"] == picked["name"] and picked["county"]:
        slugs += [
            row["slug"]
            for row in dbq(
                """
                SELECT member.slug
                FROM cjena.towns member
                WHERE member.county = $1
                  AND regexp_replace(member.municipality, $2, '', 'i') = $3
                  AND member.slug <> $4
                """,
                picked["county"],
                prefix,
                picked["municipality_name"],
                town,
            )
        ]
    expected = sorted(
        (r["chain_code"], r["store_code"])
        for r in dbq(
            "SELECT chain_code, store_code FROM cjena.store_town WHERE town_slug = ANY($1)",
            slugs,
        )
    )
    assert expected, f"no mapping rows for {town}"

    seen: list[tuple[str, str]] = []
    offset = 0
    pages = 0
    while True:
        pages += 1
        r = client.get(f"/v2/towns/{town}/stores/?limit=50&offset={offset}")
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["total"] == len(expected)
        seen.extend((s["chain_code"], s["store_code"]) for s in body["stores"])
        if not body["has_more"]:
            break
        assert pages < 100, "pagination did not terminate"
        offset += 50

    assert sorted(seen) == expected
    assert pages >= 2, "pagination not exercised (seed too small?)"


def test_live_total_respects_chain_filter(client, dbq):
    town = _largest_town(dbq)
    chains = [
        r["chain_code"]
        for r in dbq(
            "SELECT DISTINCT chain_code FROM cjena.store_town "
            "WHERE town_slug = $1 ORDER BY chain_code LIMIT 2",
            town,
        )
    ]
    assert chains, f"no chains mapped to {town}"
    one = chains[0]
    # The endpoint's total counts the same join its page query uses
    # (store_town JOIN chains JOIN stores), not raw mapping rows.
    expected = dbq(
        """
        SELECT count(*) AS n
        FROM cjena.store_town st
        JOIN cjena.towns t ON t.slug = st.town_slug
        JOIN public.chains c ON c.code::text = st.chain_code
        JOIN public.stores s ON s.chain_id = c.id AND s.code::text = st.store_code
        WHERE st.town_slug = $1 AND st.chain_code = $2
        """,
        town,
        one,
    )[0]["n"]
    body = client.get(f"/v2/stores/?town={town}&chains={one}").json()
    assert body["total"] == expected
    assert body["count"] == min(expected, 200)


def test_live_cap_accepts_documented_maximum(client, dbq):
    town = _largest_town(dbq)
    r = client.get(f"/v2/stores/?town={town}&limit=2000")
    assert r.status_code == 200, r.text
    assert r.json()["limit"] == 2000


def test_live_products_list_pagination_documented(client):
    # The price/product list endpoint already keyset-paginates (pre-existing
    # #188 scope check): it must expose has_more/next_cursor and its cap.
    r = client.get("/v2/products/list/?limit=5")
    assert r.status_code == 200, r.text
    body = r.json()
    assert "has_more" in body and "next_cursor" in body
    assert len(body["products"]) <= 5
