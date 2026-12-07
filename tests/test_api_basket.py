"""Basket endpoint tests — AC13 (issue #18): incomplete baskets must NOT be
able to win the cheapest ranking.

The fixture is discovered from the seeded real crawl (cjena_api_test): pick a
chain+town, an EAN `e1` sold in many of the town's stores and an EAN `e2`
sold in strictly fewer — which GUARANTEES at least one store carries e1 but
not e2, i.e. a genuinely incomplete basket. The test then proves:

- that store gets `complete: false`, `total: null`, `missing_count >= 1` and
  its EAN listed in `missing_eans`;
- `ranking` contains complete stores only, sorted by total ascending;
- `cheapest` is the first ranked store or null;
- a complete store's `total` equals the sum of its item prices AND an
  independent SQL computation of the same basket for that store;
- unknown EANs are reported, not fatal; >50 items is a 4xx.

Run (from fork/):
    CJENA_REQUIRE_V2_DB=1 uv run --frozen pytest tests/test_api_basket.py -v
"""

from __future__ import annotations

import pytest

EFF = (
    "LEAST(COALESCE(p.regular_price, p.special_price), "
    "COALESCE(p.special_price, p.regular_price))"
)

# Candidate (chain, town) pairs; discovery picks the first that yields a
# discriminating fixture. Zagreb first: most stores of most chains.
CANDIDATES = [
    ("lidl", "zagreb"),
    ("tommy", "zagreb"),
    ("ntl", "zagreb"),
    ("studenac", "zagreb"),
    ("konzum", "zagreb"),
    ("boso", "zagreb"),
]


@pytest.fixture(scope="module")
def basket_fixture(dbq):
    for chain, town in CANDIDATES:
        rows = dbq(
            """
            WITH town_stores AS (
                SELECT s.id AS store_id
                FROM cjena.store_town st
                JOIN cjena.towns t ON t.slug = st.town_slug
                JOIN public.chains ch ON ch.code::text = st.chain_code
                JOIN public.stores s ON s.chain_id = ch.id AND s.code::text = st.store_code
                WHERE st.town_slug = $2 AND st.chain_code = $1),
                 latest AS (
                SELECT DISTINCT ON (p.chain_product_id, p.store_id)
                       p.chain_product_id, p.store_id, {eff} AS eff
                FROM public.prices p
                JOIN public.chain_products cp ON cp.id = p.chain_product_id
                JOIN public.chains c ON c.id = cp.chain_id
                WHERE c.code = $1
                  AND p.store_id IN (SELECT store_id FROM town_stores)
                  AND p.price_date <= CURRENT_DATE
                  AND p.available IS DISTINCT FROM FALSE
                ORDER BY p.chain_product_id, p.store_id, p.price_date DESC)
            SELECT pr.ean, count(*) AS n_stores, min(l.eff) AS min_eff
            FROM latest l
            JOIN public.chain_products cp ON cp.id = l.chain_product_id
            JOIN public.products pr ON pr.id = cp.product_id
            GROUP BY pr.ean
            HAVING count(*) >= 1
            """.format(eff=EFF),
            chain,
            town,
        )
        rows.sort(key=lambda r: (-r["n_stores"], r["min_eff"]))
        if len(rows) < 2:
            continue
        e1 = rows[0]
        # e2: strictly fewer stores than e1 (guarantees an incomplete store),
        # prefer a cheap one so a wrong "sum what you have" rule would rank it.
        e2 = min(
            rows[1:], key=lambda r: (-(r["n_stores"] < e1["n_stores"]), r["min_eff"])
        )
        if e2["n_stores"] >= e1["n_stores"]:
            continue
        return {
            "chain": chain,
            "town": town,
            "e1": e1["ean"],
            "e2": e2["ean"],
            "e1_stores": e1["n_stores"],
            "e2_stores": e2["n_stores"],
        }
    pytest.skip("no (chain, town) pair in the seed DB yields an incomplete basket")


def test_incomplete_store_cannot_win(client, basket_fixture, dbq):
    fx = basket_fixture
    r = client.get(
        "/v2/basket/",
        params={
            "town": fx["town"],
            "eans": f"{fx['e1']},{fx['e2']}",
            "chains": fx["chain"],
        },
    )
    assert r.status_code == 200, r.text
    body = r.json()

    stores = body["stores"]
    assert stores, "basket returned no stores"
    assert all(s["chain"] == fx["chain"] for s in stores)

    incomplete = [s for s in stores if not s["complete"]]
    complete = [s for s in stores if s["complete"]]
    # The fixture guarantees at least one store carries e1 but not e2.
    assert incomplete, (
        f"fixture degenerate: every {fx['chain']} store in {fx['town']} carries both items"
    )
    for s in incomplete:
        assert s["total"] is None, "incomplete store must have total: null"
        assert s["missing_count"] >= 1
        assert s["missing_eans"], "missing EANs must be listed"
        assert all(e in (fx["e1"], fx["e2"]) for e in s["missing_eans"])

    # CRITICAL: ranking is complete-stores-only and sorted by total asc.
    ranked_ids = {(x["chain"], x["store_code"]) for x in body["ranking"]}
    incomplete_ids = {(s["chain"], s["store_code"]) for s in incomplete}
    assert not (ranked_ids & incomplete_ids), "an incomplete store entered the ranking!"
    totals = [x["total"] for x in body["ranking"]]
    assert totals == sorted(totals)
    assert all(t is not None for t in totals)
    assert {x["store_code"] for x in body["ranking"]} == {
        s["store_code"] for s in complete
    }
    assert body["cheapest"] == (body["ranking"][0] if body["ranking"] else None)

    # A wrong "sum what you have" rule would rank an incomplete store whose
    # partial total beats the cheapest complete store. Prove the API did not.
    partial_beaters = [
        s
        for s in incomplete
        if sum(i["price"] for i in s["items"] if i["price"] is not None)
        and body["ranking"]
        and sum(i["price"] for i in s["items"] if i["price"] is not None)
        < body["ranking"][-1]["total"]
    ]
    # (informational, but the invariant above is the assertion that matters)
    assert all(s["total"] is None for s in partial_beaters)

    # Complete-store total equals the sum of its items, rounded to cents.
    if complete:
        s = complete[0]
        assert abs(s["total"] - round(sum(i["price"] for i in s["items"]), 2)) < 0.011

        # Independent SQL check of that store's basket total.
        exp = dbq(
            """
            WITH latest AS (
                SELECT DISTINCT ON (p.chain_product_id)
                       {eff} AS eff
                FROM public.prices p
                JOIN public.chain_products cp ON cp.id = p.chain_product_id
                JOIN public.products pr ON pr.id = cp.product_id
                JOIN public.chains c ON c.id = cp.chain_id
                JOIN public.stores st ON st.id = p.store_id
                WHERE c.code = $1 AND st.code = $2
                  AND pr.ean = ANY($3::text[])
                  AND p.price_date <= CURRENT_DATE
                  AND p.available IS DISTINCT FROM FALSE
                ORDER BY p.chain_product_id, p.price_date DESC)
            SELECT sum(eff) AS total, count(*) AS n FROM latest
            """.format(eff=EFF),
            fx["chain"],
            s["store_code"],
            [fx["e1"], fx["e2"]],
        )[0]
        assert exp["n"] == 2, "store no longer carries both items"
        assert abs(s["total"] - float(exp["total"])) < 0.011


def test_basket_unknown_ean_reported_not_fatal(client, basket_fixture):
    fx = basket_fixture
    body = client.get(
        "/v2/basket/",
        params={"town": fx["town"], "eans": f"{fx['e1']},0000000000000"},
    ).json()
    assert "0000000000000" in body["unknown_eans"]
    # every store now misses an item -> nobody can rank
    assert body["ranking"] == []
    assert body["cheapest"] is None
    assert all(s["complete"] is False for s in body["stores"])
    assert all(s["total"] is None for s in body["stores"])


def test_basket_bounds_and_validation(client, basket_fixture):
    fx = basket_fixture
    # > 50 items -> 400 (AC10 control). The contract is MAX_BASKET_ITEMS = 50
    # (service/routers/v2.py): the endpoint rejects only len(ean_list) > 50,
    # with detail exactly "Basket is limited to 50 items".
    many = ",".join(f"{9000000000000 + i}" for i in range(51))
    r = client.get("/v2/basket/", params={"town": fx["town"], "eans": many})
    assert r.status_code == 400
    assert r.json()["detail"] == "Basket is limited to 50 items"

    # exactly 50 -> ACCEPTED with 200 (issue #44: this used to be
    # `in (200, 400)`, which passed even if the API rejected at-limit
    # requests). All 50 EANs are synthetic, so the honest 200 payload must
    # report every one as unknown, leave every store incomplete, and rank
    # nobody.
    exactly_50 = [f"{9000000000000 + i}" for i in range(50)]
    r = client.get(
        "/v2/basket/", params={"town": fx["town"], "eans": ",".join(exactly_50)}
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["items_requested"] == 50
    assert body["unknown_eans"] == exactly_50
    assert body["stores"], "the fixture town must have stores"
    assert all(s["complete"] is False for s in body["stores"])
    assert all(s["total"] is None for s in body["stores"])
    assert body["ranking"] == []
    assert body["cheapest"] is None

    # empty / missing
    assert (
        client.get("/v2/basket/", params={"town": fx["town"], "eans": ""}).status_code
        == 400
    )
    assert client.get("/v2/basket/", params={"eans": fx["e1"]}).status_code == 422

    # unknown town
    assert (
        client.get(
            "/v2/basket/", params={"town": "nema-takvog", "eans": fx["e1"]}
        ).status_code
        == 404
    )


def test_basket_injection_strings_are_data(client, basket_fixture):
    fx = basket_fixture
    r = client.get(
        "/v2/basket/",
        params={
            "town": fx["town"],
            "eans": "'; DROP TABLE products;--," + fx["e1"],
        },
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert len(body["unknown_eans"]) == 1  # the injection string is just an unknown EAN
    assert body["stores"], "the real EAN still resolved"


def test_basket_boundary_offline_fake_db(monkeypatch):
    """Offline companion for the 50-item boundary (issue #44).

    The DB-backed tests above skip when no seeded test DB exists; this test
    fakes the v2 pool (``service.routers.v2._v2db``) so the at-limit and
    over-limit contract is provable WITHOUT a database:

    - 51 distinct EANs -> 400 with detail exactly
      "Basket is limited to 50 items", rejected BEFORE any DB access (the
      fake records zero queries);
    - exactly 50 distinct EANs -> 200 with the honest payload: items_requested
      50, all 50 reported unknown, the single fake store incomplete with
      missing_count 50 and total null, empty ranking, cheapest null.
    """
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    import service.routers.v2 as v2mod

    class FakeV2Db:
        def __init__(self):
            self.queries: list[tuple[str, tuple]] = []

        async def fetchrow(self, sql, *args):
            self.queries.append((sql, args))
            if "cjena.towns" in sql:
                return {"name": "Fakestown"}
            return None

        async def fetch(self, sql, *args):
            self.queries.append((sql, args))
            if "cjena.store_town" in sql:
                return [
                    {
                        "store_id": 1,
                        "chain_code": "lidl",
                        "store_code": "S1",
                        "address": "Testing 1",
                    }
                ]
            # No product/chain-product rows: every requested EAN is unknown.
            return []

    fake = FakeV2Db()
    monkeypatch.setattr(v2mod, "_v2db", lambda: fake)
    app = FastAPI()
    app.include_router(v2mod.router, prefix="/v2")  # same mount as service.main
    client = TestClient(app)

    # over-limit (51 distinct EANs): rejected before the DB is touched
    many = ",".join(f"{9000000000000 + i}" for i in range(51))
    r = client.get("/v2/basket/", params={"town": "fake-town", "eans": many})
    assert r.status_code == 400
    assert r.json()["detail"] == "Basket is limited to 50 items"
    assert fake.queries == [], "over-limit basket must be rejected before DB access"

    # at-limit (exactly 50 distinct EANs): accepted, honest 200 payload
    exactly_50 = [f"{9000000000000 + i}" for i in range(50)]
    r = client.get(
        "/v2/basket/", params={"town": "fake-town", "eans": ",".join(exactly_50)}
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["items_requested"] == 50
    assert body["unknown_eans"] == exactly_50
    assert len(body["stores"]) == 1
    s = body["stores"][0]
    assert s["complete"] is False
    assert s["missing_count"] == 50
    assert s["total"] is None
    assert body["ranking"] == []
    assert body["cheapest"] is None
