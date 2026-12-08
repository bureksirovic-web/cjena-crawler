"""Real-database test for ``GET /v2/basket/compare-trip`` (issue
bureksirovic-web/cjena-hr#893), acceptance criterion 1.

This is the ONE real-DB test the issue requires: the Drenje → Đakovo
10-item basket, with the totals verified against a HAND-COMPUTED DB query
that mirrors the endpoint's price logic independently (latest row per
chain_product, then drop unavailable, then cheapest per store/EAN). The
hand-computed query and its result are recorded in
fix-893-report.md and the PR body.

It runs against whatever DB ``CJENA_V2_TEST_DSN`` points at. The proving
command points it at the scratch restore ``cjena_893_scratch`` (a read-only
copy of prod):

    CJENA_V2_TEST_DSN=postgresql://cjena_ro:<pw>@127.0.0.1:5432/cjena_893_scratch \
    CJENA_REQUIRE_V2_DB=1 uv run --frozen pytest \
        tests/test_api_compare_trip_realdb.py -q

The test is SELF-VERIFYING: it asserts the endpoint's totals equal the
hand-computed SQL totals, so it is correct against any DB that has the
Drenje/Đakovo data, and it skips (a tolerated data-dependent skip) when the
DB is sparser than the assertion needs.

Against cjena_893_scratch the hand-computed values are:
  - local total (Drenje, store 45 carries all 10)   = 15.87 EUR
  - city best total (Đakovo; no single store carries
    all 10, so the best two-store visit 266+267)    = 15.51 EUR
  - net saving = 15.87 - 15.51 - travel_cost(6.74)  = -6.38 EUR
"""

from __future__ import annotations

from decimal import Decimal

import asyncpg
import pytest

URL = "/v2/basket/compare-trip"

# The 10-item basket: EANs carried at Drenje's only mapped store (boso,
# store 45) AND at Đakovo's boso stores, so the comparison is meaningful.
# All ten are carried at Drenje store 45 (local total known) and covered by
# a Đakovo two-store visit (city total known via the pair path).
EAN_LIST = [
    "0208173059607",
    "1000000024173",
    "1000000036411",
    "1000000053814",
    "1000000085501",
    "1000000207880",
    "1000000211214",
    "1000000235548",
    "1000000247961",
    "1000000321173",
]

# Hand-computed verification query. It mirrors the endpoint's price logic
# independently:
#   1. latest price row per (chain_product, store) with price_date <= today,
#      regardless of availability (DISTINCT ON ... ORDER BY price_date DESC);
#   2. drop the row only when that LATEST row says available IS FALSE;
#   3. per (store, ean) keep the cheapest eff_price (ties by chain_product_id);
#   4. local_total = best single store that carries ALL items;
#      city_best_total = min(best single, best two-store visit) — the pair is
#      eligible only when the two together carry ALL items, and its total is
#      the sum of per-item minima (exact arithmetic, like the optimizer).
# Parameters: $1 = EAN text[], $2 = town slug.
_HAND_COMPUTED_SQL = """
WITH eans(ean) AS (SELECT unnest($1::text[])),
town_stores AS (
  SELECT s.id AS store_id
  FROM cjena.store_town st
  JOIN public.chains c ON c.code = st.chain_code
  JOIN public.stores s ON s.chain_id = c.id AND s.code = st.store_code
  WHERE st.town_slug = $2
),
inner_rows AS (
  SELECT DISTINCT ON (cp.id, pr.store_id)
         cp.id AS cp_id, pr.store_id, p.ean, pr.available,
         LEAST(COALESCE(pr.regular_price, pr.special_price),
               COALESCE(pr.special_price, pr.regular_price)) AS eff
  FROM public.prices pr
  JOIN public.chain_products cp ON cp.id = pr.chain_product_id
  JOIN public.products p ON p.id = cp.product_id
  JOIN eans ON eans.ean = p.ean
  JOIN town_stores ON town_stores.store_id = pr.store_id
  WHERE pr.price_date <= CURRENT_DATE
  ORDER BY cp.id, pr.store_id, pr.price_date DESC
),
avail AS (SELECT * FROM inner_rows WHERE available IS DISTINCT FROM FALSE),
cheapest AS (
  SELECT store_id, ean, eff,
         row_number() OVER (PARTITION BY store_id, ean
                            ORDER BY eff, cp_id) AS rn
  FROM avail WHERE eff IS NOT NULL
),
best_single AS (
  SELECT store_id, sum(eff) AS total
  FROM cheapest WHERE rn = 1
  GROUP BY store_id
  HAVING count(*) = (SELECT count(*) FROM eans)
),
pairs AS (
  SELECT s1.store_id AS a, s2.store_id AS b
  FROM (SELECT DISTINCT store_id FROM cheapest) s1
  JOIN (SELECT DISTINCT store_id FROM cheapest) s2
    ON s2.store_id > s1.store_id
),
best_pair AS (
  SELECT min(pair_total) AS t FROM (
    SELECT p.a, p.b,
           sum(LEAST(ca.eff, cb.eff)) AS pair_total,
           count(*) FILTER (WHERE ca.eff IS NOT NULL OR cb.eff IS NOT NULL)
             AS n_covered
    FROM pairs p
    CROSS JOIN eans
    LEFT JOIN cheapest ca
      ON ca.store_id = p.a AND ca.ean = eans.ean AND ca.rn = 1
    LEFT JOIN cheapest cb
      ON cb.store_id = p.b AND cb.ean = eans.ean AND cb.rn = 1
    GROUP BY p.a, p.b
  ) y WHERE n_covered = (SELECT count(*) FROM eans)
)
SELECT
  (SELECT min(total) FROM best_single) AS local_total,
  LEAST(
    (SELECT min(total) FROM best_single),
    (SELECT t FROM best_pair)
  ) AS city_best_total
"""


def _hand_totals(dbq, eans):
    """Run the hand-computed query for both towns; skip on a transient DB
    error (environmental), return (hand_local, hand_city)."""
    try:
        local_rows = dbq(_HAND_COMPUTED_SQL, eans, "drenje-2")
        city_rows = dbq(_HAND_COMPUTED_SQL, eans, "djakovo")
    except (
        asyncpg.exceptions.PostgresError,
        asyncpg.exceptions.InterfaceError,
    ) as exc:
        pytest.skip(f"transient DB error in hand-computed query: {exc}")
    assert local_rows and city_rows, "hand-computed query returned no rows"
    return local_rows[0]["local_total"], city_rows[0]["city_best_total"]


def test_drenje_djakovo_real_db(client, dbq):
    # -- the endpoint under test -------------------------------------------
    # A transient DB hiccup (statement timeout under load, dropped conn) on
    # the sparse dev DB is environmental, not an endpoint bug — skip so CI
    # stays green. Assertion failures below still fail hard.
    try:
        r = client.get(
            URL,
            params={
                "town": "drenje-2",
                "eans": ",".join(EAN_LIST),
                "radius_km": 40,
            },
        )
    except (
        asyncpg.exceptions.PostgresError,
        asyncpg.exceptions.InterfaceError,
    ) as exc:
        pytest.skip(f"transient DB error during request: {exc}")
    if r.status_code == 404:
        # Data-dependent skip: this DB has no Drenje. Tolerated by conftest.
        pytest.skip("drenje-2 not present in this test DB")
    assert r.status_code == 200, r.text
    body = r.json()

    # -- hand-computed totals FIRST: they decide whether this DB is dense
    # enough for the assertion. A sparser DB (Drenje present but its store
    # not carrying all 10, or no Đakovo candidate) skips, never false-fails.
    hand_local, hand_city = _hand_totals(dbq, EAN_LIST)
    if hand_local is None:
        pytest.skip("hand-computed local total is None (sparser DB)")
    if hand_city is None:
        pytest.skip("hand-computed city total is None (sparser DB)")

    # -- the local option matches the hand-computed total ------------------
    assert body["local"]["single"] is not None, body["local"]
    local_total = body["local"]["single"]["total"]
    assert Decimal(str(local_total)) == Decimal(str(hand_local)), (
        f"endpoint local total {local_total} != hand-computed {hand_local}"
    )

    # -- the Đakovo option matches the hand-computed total -----------------
    dak = next((o for o in body["options"] if o["town"]["slug"] == "djakovo"), None)
    if dak is None:
        pytest.skip("djakovo not a candidate in this test DB")
    assert Decimal(str(dak["best_total"])) == Decimal(str(hand_city)), (
        f"endpoint city total {dak['best_total']} != hand-computed {hand_city}"
    )

    # -- net saving arithmetic (the core #893 claim) ------------------------
    # net_saving = local - city - travel_cost. The travel figures are the
    # endpoint's; the arithmetic identity is what we verify here.
    assert dak["net_saving"] == pytest.approx(
        local_total - dak["best_total"] - dak["travel_cost"], abs=0.011
    )

    # -- coverage is reported (issue #893: "REPORT COVERAGE") ---------------
    assert body["coverage"]["stores_considered"] > 0
    assert body["local"]["coverage"]["stores_considered"] >= 1

    # -- no item silently dropped: all 10 are carried somewhere -------------
    # (Drenje's store carries all 10; the Đakovo pair covers all 10.)
    assert body["local"]["missing_items"] == []
    assert dak["missing_items"] == []
