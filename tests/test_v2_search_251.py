"""Issue bureksirovic-web/cjena-hr#251 (S2, DEMO-CRITICAL): /v2/search/
short-query trigram threshold excludes the demo TOST item.

The demo product EAN 3858881320017 (TOST 500 g ZP KLARA) has its best
trigram similarity to the query "tost" at 0.2941 (measured on the live
cjena DB, chain_products row "TOST KLARA 500 g" / "TOST 500 g KLARA"),
below the 0.3 short-query threshold that _fuzzy_set_config applies to
queries of <=5 base characters. Every row of the product was excluded,
so q=tost never returned the demo item at any limit.

The v1 path was fixed by mirroring PR #27's substring branch; this file
pins the same recall guarantee on the v2 endpoint:

(a) q=tost returns the demo EAN within limit=20 (fails pre-fix: item
    absent; passes post-fix).
(b) The regression queries kruh/klara/toast/secer/mlijeko each return
    non-empty results at limit=20 post-fix (the fix is purely additive:
    LIKE-only matches score below the %-threshold, so higher-ranked
    results cannot be displaced).
(c) Determinism: the same query three times yields identical result
    order (ORDER BY score DESC, product_id is a total order).

Runs against the seeded test DB (cjena_api_test) via the shared `client`
fixture; the demo item exists there (products.id 28089, row "TOST 500 g
KLARA" at similarity 0.2941 — the same sub-0.3 exclusion reproduces).
"""

from __future__ import annotations

DEMO_EAN = "3858881320017"
REGRESSION_QUERIES = ["kruh", "klara", "toast", "secer", "mlijeko"]


def test_tost_returns_demo_item(client):
    """(a) q=tost must include EAN 3858881320017 within limit=20.

    Pre-fix this fails: the item's best trigram similarity (0.2941) is
    below the 0.3 short-query threshold, so no row of the product is
    matched by the % operator at any limit.
    """
    r = client.get("/v2/search/", params={"q": "tost", "limit": 20})
    assert r.status_code == 200, r.text
    eans = [p["ean"] for p in r.json()["products"]]
    assert DEMO_EAN in eans, (
        f"demo EAN {DEMO_EAN} (TOST 500 g ZP KLARA) missing from "
        f"q=tost&limit=20 results (cjena-hr#251): got {eans}"
    )


def test_regression_queries_nonempty(client):
    """(b) kruh/klara/toast/secer/mlijeko each return results at limit=20.

    The fix only ADDS substring-matched rows (scored below the %-match
    threshold), so these queries must stay non-empty — and their top
    results cannot regress.
    """
    for q in REGRESSION_QUERIES:
        r = client.get("/v2/search/", params={"q": q, "limit": 20})
        assert r.status_code == 200, f"q={q}: {r.text}"
        assert r.json()["products"], f"q={q} returned no products (#251 regression)"


def test_search_results_deterministic(client):
    """(c) Same query 3x -> identical result ids (total ordering)."""
    runs = []
    for _ in range(3):
        r = client.get("/v2/search/", params={"q": "tost", "limit": 20})
        assert r.status_code == 200, r.text
        runs.append([p["ean"] for p in r.json()["products"]])
    assert runs[0] == runs[1] == runs[2], (
        f"q=tost results not deterministic across 3 runs: {runs}"
    )
