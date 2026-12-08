"""Unit tests for crawler/store/geocoder_client.py (issue #177 lane 2).

All HTTP is mocked with httpx.MockTransport — these tests must NOT require
the live geocoder service (geo-177 contract: lanes test with mocks).
"""

from __future__ import annotations

import httpx
import pytest

from crawler.store.geocoder_client import (
    DEFAULT_BASE_URL,
    QUALITY_EXACT,
    QUALITY_STREET,
    QUALITY_TOWN,
    GeocoderClient,
    GeoResult,
    reset_default_client,
)

ZAGREB_HIT = {
    "place_id": 1,
    "lat": "45.8150118",
    "lon": "15.981919",
    "display_name": "Ilica 8, Zagreb, Grad Zagreb, 10000, Hrvatska",
    "addresstype": "house",
    "place_rank": 30,
}
STREET_HIT = {
    "place_id": 2,
    "lat": "45.81",
    "lon": "15.97",
    "display_name": "Ilica, Zagreb, 10000, Hrvatska",
    "addresstype": "road",
    "place_rank": 26,
}
TOWN_HIT = {
    "place_id": 3,
    "lat": "45.327",
    "lon": "14.275",
    "display_name": "Rovinj, Istarska županija, 52210, Hrvatska",
    "addresstype": "city",
    "place_rank": 5,
}
OUT_OF_COUNTRY_HIT = {
    "place_id": 4,
    "lat": "48.20849",
    "lon": "16.37208",  # Vienna — a plausible wrong match
    "display_name": "Neuer Markt 1, 1010 Wien, Austria",
    "addresstype": "house",
    "place_rank": 30,
}


def _client_with(handler) -> GeocoderClient:
    return GeocoderClient(
        base_url=DEFAULT_BASE_URL, transport=httpx.MockTransport(handler)
    )


def test_house_hit_is_exact_quality():
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.params["q"] == "Ilica 8, Zagreb"
        assert request.url.params["format"] == "jsonv2"
        return httpx.Response(200, json=[ZAGREB_HIT])

    result = _client_with(handler).geocode("Ilica 8, Zagreb")
    assert result is not None
    assert result.quality == QUALITY_EXACT
    assert result.lat == pytest.approx(45.8150118)
    assert result.lon == pytest.approx(15.981919)


def test_road_hit_is_street_quality():
    result = _client_with(lambda req: httpx.Response(200, json=[STREET_HIT])).geocode(
        "Ilica 8, Zagreb"
    )
    assert result is not None
    assert result.quality == QUALITY_STREET


def test_city_hit_is_town_quality():
    result = _client_with(lambda req: httpx.Response(200, json=[TOWN_HIT])).geocode(
        "Rovinj"
    )
    assert result is not None
    assert result.quality == QUALITY_TOWN


def test_first_in_bbox_candidate_wins():
    # Nominatim returns candidates in rank order; we take the first one
    # inside Croatia, so a foreign top hit must be skipped, not trusted.
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=[OUT_OF_COUNTRY_HIT, ZAGREB_HIT])

    result = _client_with(handler).geocode("Ilica 8, Zagreb")
    assert result is not None
    assert result.lat == pytest.approx(45.8150118)


def test_only_foreign_candidates_returns_none():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=[OUT_OF_COUNTRY_HIT])

    assert _client_with(handler).geocode("some vienna address") is None


def test_empty_result_returns_none():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=[])

    assert _client_with(handler).geocode("Does not exist 99") is None


def test_empty_address_returns_none_without_calling_service():
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200, json=[ZAGREB_HIT])

    client = _client_with(handler)
    assert client.geocode("") is None
    assert client.geocode("   ") is None
    assert calls == []


def test_service_down_returns_none_after_one_retry():
    attempts = []

    def handler(request: httpx.Request) -> httpx.Response:
        attempts.append(request)
        raise httpx.ConnectError("connection refused")

    client = _client_with(handler)
    assert client.geocode("Ilica 8, Zagreb") is None
    assert len(attempts) == 2  # exactly one retry (contract: retry-once)


def test_timeout_returns_none():
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timed out")

    assert _client_with(handler).geocode("Ilica 8, Zagreb") is None


def test_http_error_returns_none():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, text="service starting")

    assert _client_with(handler).geocode("Ilica 8, Zagreb") is None


def test_malformed_json_returns_none():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text="not json")

    assert _client_with(handler).geocode("Ilica 8, Zagreb") is None


def test_unexpected_body_shape_returns_none():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"error": "unexpected"})

    assert _client_with(handler).geocode("Ilica 8, Zagreb") is None


def test_missing_lat_lon_fields_returns_none():
    broken = {"place_id": 9, "display_name": "half a result"}
    result = _client_with(lambda req: httpx.Response(200, json=[broken])).geocode(
        "Ilica 8, Zagreb"
    )
    assert result is None


def test_env_override_base_url(monkeypatch):
    monkeypatch.setenv("GEOCODER_BASE_URL", "http://127.0.0.1:9999/")
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return httpx.Response(200, json=[ZAGREB_HIT])

    client = GeocoderClient(transport=httpx.MockTransport(handler))
    assert client.base_url == "http://127.0.0.1:9999"  # trailing slash stripped
    client.geocode("Ilica 8, Zagreb")
    assert seen[0].startswith("http://127.0.0.1:9999/search?q=")


def test_module_level_geocode_uses_default_client(monkeypatch):
    """The contract-facing entry point must work with a mocked transport."""
    reset_default_client()

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=[ZAGREB_HIT])

    transport = httpx.MockTransport(handler)
    # Inject the mock into the lazily-created default client.
    import crawler.store.geocoder_client as mod

    monkeypatch.setattr(mod, "_default_client", None)
    client = GeocoderClient(transport=transport)
    monkeypatch.setattr(mod, "_default_client", client)
    result = mod.geocode("Ilica 8, Zagreb")
    assert isinstance(result, GeoResult)
    reset_default_client()


def test_city_hint_rejects_wrong_city_match():
    # Measured on the live service: "Bartola Kašića 70, Osijek" geocodes to
    # a street in Đakovo (~40 km away). With the city hint the wrong-town
    # candidate is rejected and the caller falls back to the town centroid.
    def handler(request: httpx.Request) -> httpx.Response:
        assert "Osijek" in request.url.params["q"]
        return httpx.Response(200, json=[ZAGREB_HIT])

    client = _client_with(handler)
    result = client.geocode("Bartola Kašića 70, Osijek", city="Osijek")
    assert result is None  # ZAGREB_HIT display name has no "Osijek"


def test_city_hint_accepts_matching_city():
    hit = dict(ZAGREB_HIT)  # display name contains "Zagreb"

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=[hit])

    result = _client_with(handler).geocode("Ilica 8", city="Zagreb")
    assert result is not None
    assert result.quality == QUALITY_EXACT


def test_city_hint_diacritic_folded():
    # "Osijek" vs "Osijek" folded; a diacritic city name must still match.
    hit = {
        "lat": "45.55",
        "lon": "18.68",
        "display_name": "Ulica, Požega, 34000, Hrvatska",
        "addresstype": "road",
    }

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=[hit])

    result = _client_with(handler).geocode("Ulica 1", city="Pozega")
    assert result is not None  # folded "požega" == "pozega"


def test_city_hint_rejects_county_name_false_positive():
    # S2 diff-check finding: Croatian county names contain the county-seat
    # name ("Zagrebačka županija" contains "zagreb"), so a whole-string
    # substring check let a Samobor/Velika Gorica hit pass a city="Zagreb"
    # check. Token matching must reject it.
    hit = {
        "lat": "45.80",
        "lon": "15.70",  # Samobor — wrong town, inside the bbox
        "display_name": "Ilica 1, Samobor, Zagrebačka županija, 10430, Hrvatska",
        "addresstype": "road",
    }

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=[hit])

    result = _client_with(handler).geocode("Ilica 1", city="Zagreb")
    assert result is None  # "Zagrebačka županija" is a county token, not the city


def test_city_hint_accepts_county_seat_city():
    # The inverse: a genuine hit in the hinted city must still pass even
    # though the display name also carries a county token containing it.
    hit = {
        "lat": "43.508",
        "lon": "16.440",
        "display_name": "Ulica 5, Split, Splitsko-dalmatinska županija, 21000, Hrvatska",
        "addresstype": "road",
    }

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=[hit])

    result = _client_with(handler).geocode("Ulica 5", city="Split")
    assert result is not None


def test_4xx_is_not_retried():
    # S2 diff-check finding: a 4xx is a permanent "no result", not a
    # transient failure — exactly one attempt, then None.
    attempts = []

    def handler(request: httpx.Request) -> httpx.Response:
        attempts.append(request)
        return httpx.Response(400, text="bad query")

    client = _client_with(handler)
    assert client.geocode("Ilica 8, Zagreb") is None
    assert len(attempts) == 1  # no retry on 4xx


def test_5xx_is_retried_once():
    # Contrast with the 4xx case: 5xx stays transient and retried once.
    attempts = []

    def handler(request: httpx.Request) -> httpx.Response:
        attempts.append(request)
        return httpx.Response(503, text="service starting")

    client = _client_with(handler)
    assert client.geocode("Ilica 8, Zagreb") is None
    assert len(attempts) == 2


def test_quality_mapping_edge_cases():
    from crawler.store.geocoder_client import _quality

    assert _quality({"addresstype": "house"}) == QUALITY_EXACT
    assert _quality({"addresstype": "building"}) == QUALITY_STREET
    assert (
        _quality({"addresstype": "road"}) == QUALITY_STREET
    )  # Nominatim's street type
    assert _quality({"addresstype": "street"}) == QUALITY_STREET
    assert _quality({"addresstype": "city"}) == QUALITY_TOWN
    assert _quality({"addresstype": "", "place_rank": 15}) == QUALITY_STREET
    assert _quality({"addresstype": "", "place_rank": 5}) == QUALITY_TOWN
    assert _quality({}) == QUALITY_TOWN
