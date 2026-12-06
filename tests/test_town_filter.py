"""Issue #17 — e2e proof that GET /v2/stores/ town (+radius) filtering works.

Acceptance criteria (issue #17): "GET /stores returns only stores in the
requested town (+radius km); an e2e test town-filter picks Varaždin and every
listed store's town is in the requested set."

Every expected set is computed INDEPENDENTLY in SQL from cjena.store_town /
public.stores and compared against the API response — no hardcoded fixture.
The town test picks varazdin (Varaždin) as the issue requires.

Run (from fork/):
    CJENA_REQUIRE_V2_DB=1 uv run --frozen pytest tests/test_town_filter.py -v

The radius tests need stores with coordinates. The seeded test DB
(cjena_api_test) measured 0/2396 stores with lat/lon (2026-12-07), so there
they SKIP with that measured reason; point the suite at the live cjena DB
(read-only cjena_ro) to run them for real:
    TEST_DB=cjena CJENA_REQUIRE_V2_DB=1 uv run --frozen pytest tests/test_town_filter.py -v
"""

from __future__ import annotations

import math

import pytest

TOWN = "varazdin"  # Varaždin — the town the issue's AC names

# Independent SQL: the set of (chain_code, store_code) pairs mapped to a town
# AND present in public.stores — exactly what the endpoint must return.
_MAPPED_IN_TOWN_SQL = """
    SELECT c.code AS chain_code, s.code AS store_code
    FROM cjena.store_town st
    JOIN public.chains c ON c.code::text = st.chain_code
    JOIN public.stores s ON s.chain_id = c.id AND s.code::text = st.store_code
    WHERE st.town_slug = $1
"""


def _pairs(rows) -> set[tuple[str, str]]:
    return {(r["chain_code"], r["store_code"]) for r in rows}


def test_stores_town_filter_varazdin(client, dbq):
    """AC: every listed store's town is in the requested set (Varaždin)."""
    r = client.get(f"/v2/stores/?town={TOWN}&limit=500")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["town"] == TOWN
    assert body["town_name"] == "Varaždin"

    got = {(s["chain_code"], s["store_code"]) for s in body["stores"]}
    assert body["count"] == len(body["stores"])

    # Independent expectation from the real mapping — not from the endpoint.
    expected = _pairs(dbq(_MAPPED_IN_TOWN_SQL + " ORDER BY c.code, s.code", TOWN))
    assert got == expected, (
        f"API set != independent SQL set; extra={got - expected}, "
        f"missing={expected - got}"
    )
    # The filter must NARROW: the town set is a strict subset of all mapped
    # stores, so an endpoint ignoring `town` could not pass this assertion.
    everything = _pairs(
        dbq(
            _MAPPED_IN_TOWN_SQL.replace("st.town_slug = $1", "TRUE")
            + " ORDER BY c.code, s.code"
        )
    )
    assert got < everything, "town filter returned everything — filter not applied?"


def test_stores_unknown_town_404(client):
    r = client.get("/v2/stores/?town=no-such-town-xyz")
    assert r.status_code == 404, r.text


@pytest.mark.parametrize("radius", [0, -1, 51])
def test_stores_radius_validation(client, radius):
    r = client.get(f"/v2/stores/?town={TOWN}&radius_km={radius}")
    assert r.status_code == 422, r.text


def test_stores_radius_within_km(client, dbq):
    """AC: (+radius km) — only stores within radius_km of the town centre.

    Uses the stores.earth_point GiST index form (earth_box + earth_distance).
    Skips with a measured reason when the test DB has no geo-enabled stores.
    """
    town = dbq("SELECT lat, lon FROM cjena.towns WHERE slug = $1", TOWN)[0]
    geo_count = dbq(
        _MAPPED_IN_TOWN_SQL.replace(
            "st.town_slug = $1", "st.town_slug = $1 AND s.earth_point IS NOT NULL"
        ),
        TOWN,
    )
    if not geo_count:
        pytest.skip(
            "test DB has no varazdin-mapped stores with earth_point "
            "(measured 0; cjena_api_test has 0/2396 stores with lat/lon) — "
            "rerun with TEST_DB=cjena for the live-DB radius proof"
        )
    assert town["lat"] is not None and town["lon"] is not None

    # Radii chosen so the expected set is a strict subset of the geo-enabled
    # set on the live DB (measured 2026-12-07: varazdin 4/5 within 2 km), so
    # the filter is falsifiable, not merely equal-by-coincidence.
    for radius_km in (2.0, 5.0):
        r = client.get(f"/v2/stores/?town={TOWN}&radius_km={radius_km}&limit=500")
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["radius_km"] == radius_km
        # Every returned store is within the radius (exact great-circle math,
        # recomputed independently here from the response's own lat/lon).
        for s in body["stores"]:
            assert s["distance_m"] is not None
            assert s["distance_m"] <= radius_km * 1000.0 + 1.0, s
            # cross-check with haversine on the returned coordinates
            lat1, lon1, lat2, lon2 = map(
                math.radians,
                (town["lat"], town["lon"], s["lat"], s["lon"]),
            )
            a = (
                math.sin((lat2 - lat1) / 2) ** 2
                + math.cos(lat1) * math.cos(lat2) * math.sin((lon2 - lon1) / 2) ** 2
            )
            haversine_m = 2 * 6371000 * math.asin(math.sqrt(a))
            assert abs(haversine_m - s["distance_m"]) < 500.0, s
        # Independent SQL expectation for the same radius.
        expected = _pairs(
            dbq(
                _MAPPED_IN_TOWN_SQL.replace(
                    "st.town_slug = $1",
                    "st.town_slug = $1 AND s.earth_point IS NOT NULL "
                    "AND earth_distance(s.earth_point, ll_to_earth($2, $3)) "
                    "<= $4",
                ),
                TOWN,
                town["lat"],
                town["lon"],
                radius_km * 1000.0,
            )
        )
        got = {(s["chain_code"], s["store_code"]) for s in body["stores"]}
        assert got == expected, (
            f"radius {radius_km}: extra={got - expected}, missing={expected - got}"
        )
