"""Tests for the chain store-locator framework (cjena-crawler #177, lane 1).

No live network and no database: the parse functions run against saved
fixtures under ``evidence/locator-177/`` (real captured samples, trimmed),
and the HTTP etiquette is exercised against ``httpx.MockTransport``. The
fixtures are the proof that the parsers work on data the chains actually
publish.
"""

import json
from pathlib import Path

import httpx
import pytest

from crawler.store.locator import (
    GEO_QUALITY,
    GEO_SOURCE,
    LocatorBlocked,
    LocatorError,
    LocatorHit,
    LocatorHttp,
    LocatorUnsupported,
    _FETCHERS,
    _in_croatia_bbox,
    fetch_chain_locator,
    parse_konzum,
    parse_ntl,
    supported_chains,
)

EVIDENCE = Path(__file__).resolve().parents[1] / "evidence" / "locator-177"
KONZUM_FIXTURE = EVIDENCE / "fixture-konzum.json"
NTL_FIXTURE = EVIDENCE / "fixture-ntl.html"


# -- parse: Konzum ----------------------------------------------------------


def test_parse_konzum_fixture():
    payload = json.loads(KONZUM_FIXTURE.read_text(encoding="utf-8"))
    hits = parse_konzum(payload)
    assert len(hits) == 6
    for hit in hits:
        assert hit.chain_code == "konzum"
        assert hit.geo_source == GEO_SOURCE == "chain"
        assert hit.geo_quality == GEO_QUALITY == "exact"
        assert _in_croatia_bbox(hit.lat, hit.lon)
    # The locator id is the join key, zero-padded to the 4-digit store code.
    first = hits[0]
    assert first.store_code == "0007"
    assert first.address == "Gajnice 34, 10000 Zagreb"
    assert first.lat == pytest.approx(45.817079)
    assert first.lon == pytest.approx(15.872899)


def test_parse_konzum_drops_out_of_bbox():
    payload = {
        "locations": [
            {"id": 1, "coordinates": {"lat": 45.8, "lng": 16.0}, "address": "a"},
            {"id": 2, "coordinates": {"lat": 40.0, "lng": 16.0}, "address": "b"},
        ]
    }
    hits = parse_konzum(payload)
    assert [h.store_code for h in hits] == ["0001"]


def test_parse_konzum_skips_records_without_coordinates():
    payload = {
        "locations": [
            {"id": 3, "coordinates": {"lat": 45.8, "lng": 16.0}},
            {"id": 4},
            {"id": 5, "coordinates": {"lat": None, "lng": 16.0}},
        ]
    }
    assert [h.store_code for h in parse_konzum(payload)] == ["0003"]


def test_parse_konzum_rejects_non_object():
    with pytest.raises(LocatorError):
        parse_konzum([])
    with pytest.raises(LocatorError):
        parse_konzum({"nope": 1})


# -- parse: NTL -------------------------------------------------------------


def test_parse_ntl_fixture():
    html = NTL_FIXTURE.read_text(encoding="utf-8")
    hits = parse_ntl(html)
    assert len(hits) == 4
    for hit in hits:
        assert hit.chain_code == "ntl"
        assert hit.geo_source == "chain"
        assert hit.geo_quality == "exact"
        assert hit.store_code is None  # NTL publishes no store number
        assert hit.address  # the address is the identifier
        assert _in_croatia_bbox(hit.lat, hit.lon)
    # The first captured record is "NTL TRGOVINA BR.3121" at Drnje.
    assert hits[0].name == "NTL TRGOVINA BR.3121"
    assert hits[0].lat == pytest.approx(46.2209683, abs=1e-6)
    assert hits[0].lon == pytest.approx(16.8850348, abs=1e-6)


def test_parse_ntl_extracts_despite_nested_arrays():
    # working_hours contains nested ']' characters; raw_decode must not stop early.
    html = (
        "<script>var locations = ["
        '{"position": {"lat": 45.9, "lng": 16.0}, "title": "x", '
        '"working_hours": [{"name": "Pon", "time": "06-22"}]},'
        '{"position": {"lat": 45.8, "lng": 15.9}, "title": "y"}'
        "];</script>"
    )
    hits = parse_ntl(html)
    assert len(hits) == 2


def test_parse_ntl_missing_array_raises():
    with pytest.raises(LocatorError):
        parse_ntl("<html><body>no locations here</body></html>")


# -- registry / dispatch ----------------------------------------------------


def test_supported_chains():
    assert set(supported_chains()) == {"konzum", "ntl"}


def test_fetch_chain_locator_unknown_raises():
    with pytest.raises(LocatorUnsupported):
        fetch_chain_locator("studenac")  # not implemented yet (next candidates)


def test_fetch_chain_locator_dispatches_with_injected_http():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\n")
        if request.url.path == "/api/locations/":
            body = {"locations": [{"id": 9, "coordinates": {"lat": 45.5, "lng": 16.5}}]}
            return httpx.Response(200, json=body)
        return httpx.Response(404)

    http = LocatorHttp(
        log_path=None,
        transport=httpx.MockTransport(handler),
        min_interval=0.0,
        retry_backoff=0.0,
    )
    hits = fetch_chain_locator("konzum", http=http)
    assert len(hits) == 1
    assert hits[0].store_code == "0009"


# -- LocatorHttp etiquette --------------------------------------------------


def _http(handler, tmp_path, **kw):
    return LocatorHttp(
        log_path=tmp_path / "fetch-log.txt",
        transport=httpx.MockTransport(handler),
        min_interval=0.0,
        retry_backoff=0.0,
        **kw,
    )


def test_robots_txt_is_fetched_and_honoured(tmp_path):
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.path)
        if request.url.path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\nDisallow: /secret\n")
        return httpx.Response(200, text="ok")

    http = _http(handler, tmp_path)
    assert http.get("https://example.hr/public").status_code == 200
    with pytest.raises(LocatorBlocked):
        http.get("https://example.hr/secret/data")
    # robots.txt requested before the first crawl request, and only once.
    assert seen[0] == "/robots.txt"
    assert seen.count("/robots.txt") == 1


def test_missing_robots_txt_allows_all(tmp_path):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return httpx.Response(404)
        return httpx.Response(200, text="ok")

    http = _http(handler, tmp_path)
    assert http.get("https://example.hr/anything").status_code == 200


def test_retry_once_then_succeeds(tmp_path):
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return httpx.Response(200, text="")
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(500)
        return httpx.Response(200, json={"ok": True})

    http = _http(handler, tmp_path)
    assert http.get_json("https://example.hr/data") == {"ok": True}
    assert calls["n"] == 2  # one retry


def test_gives_up_after_one_retry(tmp_path):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\n")
        return httpx.Response(503)

    http = _http(handler, tmp_path)
    with pytest.raises(LocatorError):
        http.get("https://example.hr/data")


def test_403_is_blocked_not_retried(tmp_path):
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return httpx.Response(200, text="")
        calls["n"] += 1
        return httpx.Response(403)

    http = _http(handler, tmp_path)
    with pytest.raises(LocatorBlocked):
        http.get("https://example.hr/data")
    assert calls["n"] == 1  # no retry on 403


def test_every_fetch_is_logged(tmp_path):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\n")
        return httpx.Response(200, content=b"hello")

    http = _http(handler, tmp_path)
    http.get("https://example.hr/data")
    lines = (tmp_path / "fetch-log.txt").read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2  # robots.txt + the target
    assert any("/robots.txt 200" in line for line in lines)
    assert any("/data 200 5" in line for line in lines)


# -- S2 fixes raised by hydrogen on PR #197 ----------------------------------


def test_fetch_chain_locator_closes_client_it_created(monkeypatch):
    """S2-1: the LocatorHttp fetch_chain_locator creates is closed after use."""
    monkeypatch.setitem(_FETCHERS, "s2-test", lambda http: [])
    closed: list[LocatorHttp] = []
    real_close = LocatorHttp.close

    def spy_close(self: LocatorHttp) -> None:
        closed.append(self)
        real_close(self)

    monkeypatch.setattr(LocatorHttp, "close", spy_close)
    fetch_chain_locator("s2-test")  # no http passed -> the client is owned
    assert len(closed) == 1
    assert closed[0]._client.is_closed


def test_fetch_chain_locator_leaves_injected_client_open(monkeypatch):
    """S2-1: a caller-supplied client stays open; the caller owns it."""
    monkeypatch.setitem(_FETCHERS, "s2-test", lambda http: [])
    http = LocatorHttp(log_path=None, min_interval=0.0)
    try:
        fetch_chain_locator("s2-test", http=http)
        assert not http._client.is_closed
    finally:
        http.close()


def test_locator_http_is_a_context_manager():
    """S2-1: LocatorHttp supports `with`, so callers can close safely."""
    http = LocatorHttp(log_path=None, min_interval=0.0)
    with http as entered:
        assert entered is http
        assert not http._client.is_closed
    assert http._client.is_closed


def test_redirect_to_robots_disallowed_target_is_blocked(tmp_path):
    """S2-2: a redirect to a disallowed path is re-checked, not followed."""
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        if request.url.path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\nDisallow: /private\n")
        if request.url.path == "/start":
            return httpx.Response(302, headers={"location": "/private/final"})
        return httpx.Response(200, text="ok")

    http = _http(handler, tmp_path)
    with pytest.raises(LocatorBlocked):
        http.get("https://example.hr/start")
    # The disallowed redirect target was never fetched.
    assert "https://example.hr/private/final" not in seen


def test_redirect_to_other_host_gets_its_own_robots_check(tmp_path):
    """S2-2: a cross-host redirect is checked against the target host's rules."""
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        if request.url.path == "/robots.txt":
            if request.url.host == "example.hr":
                return httpx.Response(200, text="User-agent: *\n")
            return httpx.Response(200, text="User-agent: *\nDisallow: /secret\n")
        if request.url.path == "/go":
            return httpx.Response(
                302, headers={"location": "https://other.hr/secret/x"}
            )
        return httpx.Response(200, text="ok")

    http = _http(handler, tmp_path)
    with pytest.raises(LocatorBlocked):
        http.get("https://example.hr/go")
    # The other host's robots.txt was consulted; the disallowed page was not.
    assert "https://other.hr/robots.txt" in seen
    assert "https://other.hr/secret/x" not in seen


def test_redirect_chain_is_followed_hop_by_hop(tmp_path):
    """S2-2: allowed redirects are still followed, relative and absolute."""

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\n")
        if request.url.path == "/a":
            return httpx.Response(301, headers={"location": "/b"})
        if request.url.path == "/b":
            return httpx.Response(302, headers={"location": "https://example.hr/c"})
        return httpx.Response(200, text="done")

    http = _http(handler, tmp_path)
    resp = http.get("https://example.hr/a")
    assert resp.status_code == 200
    assert resp.text == "done"


def test_redirect_loop_raises(tmp_path):
    """S2-2: an endless redirect chain fails instead of looping forever."""

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\n")
        return httpx.Response(302, headers={"location": "/loop"})

    http = _http(handler, tmp_path)
    with pytest.raises(LocatorError, match="redirects"):
        http.get("https://example.hr/loop")


def test_robots_5xx_fails_closed(tmp_path):
    """S2-3: a 5xx robots.txt disallows everything instead of allowing all."""

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return httpx.Response(500)
        return httpx.Response(200, text="ok")

    http = _http(handler, tmp_path)
    with pytest.raises(LocatorBlocked):
        http.get("https://example.hr/anything")


def test_robots_network_error_fails_closed(tmp_path):
    """S2-3: an unreachable robots.txt disallows everything (fail closed)."""

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            raise httpx.ConnectError("connection refused")
        return httpx.Response(200, text="ok")

    http = _http(handler, tmp_path)
    with pytest.raises(LocatorBlocked):
        http.get("https://example.hr/anything")


def test_robots_429_fails_closed(tmp_path):
    """S2-3: 429 is rate limiting, not 'no rules' — fail closed."""

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return httpx.Response(429)
        return httpx.Response(200, text="ok")

    http = _http(handler, tmp_path)
    with pytest.raises(LocatorBlocked):
        http.get("https://example.hr/anything")


def test_robots_403_allows_all(tmp_path):
    """S2-3: 4xx except 429 may be treated as empty per RFC 9309."""

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return httpx.Response(403)
        return httpx.Response(200, text="ok")

    http = _http(handler, tmp_path)
    assert http.get("https://example.hr/anything").status_code == 200


# -- LocatorHit -------------------------------------------------------------


def test_normalized_address_folds_diacritics_and_case():
    hit = LocatorHit(
        chain_code="x", lat=45.0, lon=16.0, address="Ul. Frana Galovića 11A"
    )
    assert hit.normalized_address == "ul frana galovica 11a"
    assert LocatorHit(chain_code="x", lat=45.0, lon=16.0).normalized_address is None


def test_croatia_bbox_helper():
    assert _in_croatia_bbox(45.8, 16.0)
    assert not _in_croatia_bbox(47.0, 16.0)
    assert not _in_croatia_bbox(45.0, 20.0)
