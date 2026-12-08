"""#783 regression: GET /v2/stores/?radius_km= (empty) must behave as omitted.

A client that clears the radius filter field sends `radius_km=` (empty string,
or whitespace). Before the fix, FastAPI/pydantic tried to coerce "" to float
and answered 422; the endpoint now maps an empty/whitespace value to None —
identical to leaving the parameter out — while every other invalid value
(non-numeric, <= 0, > MAX_RADIUS_KM) still 422s via the Query constraints.

Uses the shared seeded test DB (cjena_api_test) through the session `client`
fixture, like tests/test_v2_public.py. Fail-closed: skips without a local
postgres unless CJENA_REQUIRE_V2_DB=1 (conftest guard).
"""

from __future__ import annotations

TOWN = "zagreb"  # mapped town in the seeded test DB (351 store_town rows)


def test_empty_radius_km_is_treated_as_omitted(client):
    r = client.get("/v2/stores/", params={"town": TOWN, "radius_km": ""})
    assert r.status_code == 200
    body = r.json()
    assert body["radius_km"] is None
    # Identical to omitting the parameter entirely.
    r2 = client.get("/v2/stores/", params={"town": TOWN})
    assert r2.status_code == 200
    assert body["radius_km"] == r2.json()["radius_km"]
    assert body["count"] == r2.json()["count"]
    assert body["stores"] == r2.json()["stores"]


def test_whitespace_radius_km_is_treated_as_omitted(client):
    r = client.get("/v2/stores/", params={"town": TOWN, "radius_km": " "})
    assert r.status_code == 200
    assert r.json()["radius_km"] is None


def test_valid_radius_km_still_filters(client):
    r = client.get("/v2/stores/", params={"town": TOWN, "radius_km": "15"})
    assert r.status_code == 200
    assert r.json()["radius_km"] == 15.0


def test_invalid_radius_km_still_422(client):
    for bad in ("abc", "0", "51"):
        r = client.get("/v2/stores/", params={"town": TOWN, "radius_km": bad})
        assert r.status_code == 422, f"radius_km={bad!r} should 422"
