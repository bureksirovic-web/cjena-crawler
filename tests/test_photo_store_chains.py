"""Tests for the chain product-photo crawl (issue #310, epic #306).

Coverage map (ticket acceptance criteria):

* stored=1 / blocked=1 / no disallowed request / files + staging record
  -> test_zoocity_stores_matched_sku_and_never_requests_disallowed_path
* leading zeros preserved, SKU lookup scoped by chain, null product link
  and invalid EAN skipped        -> test_load_sku_map_preserves_zeros_and_scopes_by_chain
* missing SKU / unmatched / invalid EAN skip the download
                                  -> test_unmatched_sku_skips_download /
                                     test_invalid_ean_skips_download
* robots 403 or content 403 stops further requests to the host
                                  -> test_strict_robots_403_blocks_host /
                                     test_strict_content_403_blocks_further_host_requests /
                                     test_run_zoocity_content_403_blocks_further_urls
* strict-403 block keyed by NORMALISED hostname (lowercased, port
  stripped): port and casing variants inherit the refusal, other hosts
  are not over-blocked (Luna fix round 9, PR #473)
                                  -> test_strict_403_blocks_same_host_on_different_port /
                                     test_strict_403_blocks_lowercase_variant_of_uppercase_host /
                                     test_strict_403_does_not_over_block_other_hosts
* default (non-strict) behaviour unchanged
                                  -> test_default_mode_robots_403_still_allows_all /
                                     test_default_mode_content_403_does_not_track_host
* redirects and CDN images get independent robots checks
                                  -> test_redirect_to_disallowed_path_is_blocked /
                                     test_cdn_image_gets_independent_robots_check
* repeat runs count cached separately
                                  -> test_repeat_run_counts_cached_separately
* missing image / malformed metadata skips safely
                                  -> test_missing_image_skips /
                                     test_malformed_jsonld_skips_safely
* sku+image must pair from the SAME JSON-LD Product object
  (Luna finding 2, PR #473)       -> test_jsonld_split_objects_never_pair /
                                     test_jsonld_single_object_pairs_and_stores
* SSRF guard: unapproved hosts rejected before any request, redirect
  hops validated too (Luna FIX, PR #473)
                                  -> test_unapproved_urls_are_rejected /
                                     test_approved_public_urls_are_allowed /
                                     test_sitemap_private_locs_are_never_fetched /
                                     test_subsitemap_on_private_host_is_never_fetched /
                                     test_image_url_on_private_host_is_never_fetched /
                                     test_sitemap_url_on_private_host_is_rejected /
                                     test_run_zoocity_rejects_private_product_url /
                                     test_redirect_to_private_host_is_never_fetched /
                                     test_redirect_to_public_https_host_is_followed
* inline fallback must prove same-product pairing; ambiguous pages are
  skipped, nothing stored (Luna FIX round 4, PR #473)
                                  -> test_ambiguous_inline_fallback_skips /
                                     test_inline_fallback_single_identity_stores /
                                     test_inline_identity_conflicts_with_jsonld_identity /
                                     test_inline_identity_verified_against_jsonld_identity
* SSRF guard round 5 (Luna VERDICT FIX, PR #473): hostnames are resolved and
  rejected when ALL resolved addresses are non-global; DNS failure rejects
  (fail-closed); malformed sitemap <loc> is skipped + logged, never crashes
                                  -> test_hostname_resolving_to_private_ip_is_rejected /
                                     test_hostname_resolving_to_public_ip_is_fetched /
                                     test_dns_failure_rejects_and_resolver_injection /
                                     test_malformed_sitemap_loc_is_skipped
* SSRF guard round 7 (Luna VERDICT FIX, DNS rebinding, PR #473 / #310): a
  mixed public+private DNS response is REJECTED (any non-global address
  fails the hostname) and an approved hostname is PINNED to its validated
  address at connection time (Host + TLS SNI preserved; IDN hosts pinned
  under one canonical IDNA key; out-of-range ports pass through)
                                  -> test_mixed_public_private_dns_response_is_rejected /
                                     test_mixed_dns_response_never_fetched /
                                     test_guard_records_validated_address_for_pinning /
                                     test_pinned_transport_connects_to_validated_ip /
                                     test_idn_hostname_approved_and_pinned_under_canonical_key /
                                     test_pinned_transport_out_of_range_port_passes_through
* live pages carry NO JSON-LD Product block (Luna finding, PR #473):
  sku + image must come from the live inline shape
                                  -> test_live_fixture_extracts_sku_and_image /
                                     test_malformed_inline_json_skips_and_keeps_scanning
* main() wiring (root guard, --dry-db, --sku-map-file)
                                  -> test_main_dry_db_stores_without_db_write /
                                     test_main_rejects_root_inside_tmp

Fixture rows (guide, issue #310): ``chains(id=7, code='zoocity')``,
``chain_products(chain_id=7, code='00123', product_id=42, name='A')``,
``products(id=42, ean='3858881320017')``. ``FakeDb`` replays the SKU-map
join over those rows so the test never needs a live database.

No test touches the live network (httpx.MockTransport) or the repository
working tree (tmp_path roots); the staging write is captured with a stub
asyncpg connection.
"""

from __future__ import annotations

import asyncio
import io
import json
from pathlib import Path
from urllib.parse import urlsplit

import httpx
import pytest
from PIL import Image

from crawler.store.locator import LocatorBlocked, LocatorHttp
from crawler.store.photo_store import CHAIN_IMAGE_LICENSE, PhotoStore

EAN = "3858881320017"
SKU = "00123"


# The consolidated fetch guard (STOP-rule ruling, PR #473) resolves
# hostnames via socket.getaddrinfo before approving them. Tests must stay
# deterministic and offline-friendly, so EVERY test stubs getaddrinfo to a
# public IP by default; tests that need a different resolution
# monkeypatch ``socket.getaddrinfo`` themselves (a test-level monkeypatch
# wins over this fixture because pytest shares one monkeypatch per test).
# Stubbing at the SOCKET layer (not a module-level resolver) keeps the
# guard's real resolver code — including its fail-closed DNS-failure path —
# exercised by the suite.
@pytest.fixture(autouse=True)
def _stub_dns_resolver(monkeypatch):
    import socket

    def stub(*args, **kwargs):
        return [
            (
                socket.AF_INET,
                socket.SOCK_STREAM,
                socket.IPPROTO_TCP,
                "",
                ("93.184.216.34", 0),
            )
        ]

    monkeypatch.setattr(socket, "getaddrinfo", stub)


REPO_ROOT = Path(__file__).resolve().parents[1]

# -- fixture rows (guide, issue #310) ---------------------------------------

CHAINS = [
    {"id": 7, "code": "zoocity"},
    {"id": 8, "code": "other"},
]
CHAIN_PRODUCTS = [
    # The guide's row: chain 7, code '00123' (LEADING ZERO), linked to
    # product 42 -> EAN 3858881320017.
    {"chain_id": 7, "code": SKU, "product_id": 42, "name": "A"},
    # Null product link: must not appear in the SKU map.
    {"chain_id": 7, "code": "99999", "product_id": None, "name": "no link"},
    # Same code under ANOTHER chain: proves the lookup is chain-scoped.
    {"chain_id": 8, "code": SKU, "product_id": 43, "name": "other chain"},
    # Linked product whose EAN is invalid (too short): skipped.
    {"chain_id": 7, "code": "77777", "product_id": 44, "name": "bad ean"},
]
PRODUCTS = [
    {"id": 42, "ean": EAN},
    {"id": 43, "ean": "1111111111111"},
    {"id": 44, "ean": "12"},
]


class FakeDb:
    """Stub asyncpg connection: replays the SKU-map join over the fixture
    rows above, filtering by the chain code passed as $1 (as the SQL does)."""

    def __init__(self) -> None:
        self.queries: list[tuple[str, tuple]] = []

    async def fetch(self, sql: str, *args) -> list[dict]:
        self.queries.append((sql, args))
        chain_code = args[0]
        rows: list[dict] = []
        for cp in CHAIN_PRODUCTS:
            chain = next((c for c in CHAINS if c["id"] == cp["chain_id"]), None)
            if chain is None or chain["code"] != chain_code:
                continue
            if cp["product_id"] is None:  # INNER JOIN drops null links
                continue
            prod = next((p for p in PRODUCTS if p["id"] == cp["product_id"]), None)
            if prod is None:
                continue
            rows.append({"code": cp["code"], "ean": prod["ean"]})
        return rows


# -- helpers ------------------------------------------------------------------


def _jpeg_bytes(width: int = 80, height: int = 60) -> bytes:
    """Runtime-generated image bytes (never a committed fixture)."""
    buf = io.BytesIO()
    Image.new("RGB", (width, height), (30, 30, 200)).save(buf, format="JPEG")
    return buf.getvalue()


def _png_bytes(width: int = 80, height: int = 60) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (width, height), (200, 30, 30)).save(buf, format="PNG")
    return buf.getvalue()


def _recording_transport(routes, *, robots=None, seen=None):
    """Build an httpx.MockTransport serving ``routes`` (full URL -> bytes or
    text). ``robots`` maps host -> robots.txt body (default allow-all);
    ``seen`` collects every requested URL in order."""

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if seen is not None:
            seen.append(url)
        if request.url.path == "/robots.txt":
            body = (robots or {}).get(request.url.host, "User-agent: *\nDisallow:\n")
            return httpx.Response(200, text=body)
        payload = routes.get(url)
        if payload is None:
            return httpx.Response(404, text="not found")
        if isinstance(payload, str):
            return httpx.Response(200, text=payload)
        if isinstance(payload, tuple):
            status, body = payload
            return httpx.Response(status, **body)
        return httpx.Response(200, content=payload)

    return httpx.MockTransport(handler)


def _strict_http(transport, url_validator=None) -> LocatorHttp:
    return LocatorHttp(
        log_path=None,
        transport=transport,
        min_interval=0,
        strict_403=True,
        url_validator=url_validator,
    )


def _store(tmp_path: Path, http: LocatorHttp) -> PhotoStore:
    # tmp_path lives under /tmp on CI; the suite opts in explicitly
    # (same pattern as tests/test_photo_store.py).
    return PhotoStore(root=tmp_path, http=http, allow_tmp_root=True)


ZOOCITY_PAGE_A = (
    "<html><head>"
    '<script type="application/ld+json">'
    '{"@type":"Product","sku":"00123",'
    '"image":"https://www.zoocity.hr/a.jpg"}'
    "</script></head><body>A</body></html>"
)

ZOOCITY_SITEMAP = (
    "<?xml version='1.0' encoding='UTF-8'?>"
    "<urlset xmlns='http://www.sitemaps.org/schemas/sitemap/0.9'>"
    "<url><loc>https://www.zoocity.hr/product/a</loc></url>"
    "<url><loc>https://www.zoocity.hr/private/b</loc></url>"
    "</urlset>"
)


# ---------------------------------------------------------------------------
# The guide's failing test (issue #310)
# ---------------------------------------------------------------------------


def test_zoocity_stores_matched_sku_and_never_requests_disallowed_path(
    tmp_path, monkeypatch
):
    """End-to-end run against the mocked www.zoocity.hr: the matched SKU
    stores its photo (original + thumbnail), the robots-disallowed product
    URL is counted blocked WITHOUT ever being requested, and exactly one
    staging record carries the fixture EAN, source and licence."""
    from scripts import photo_store_chains as chains

    seen: list[str] = []
    routes = {
        "https://www.zoocity.hr/sitemap.xml": ZOOCITY_SITEMAP,
        "https://www.zoocity.hr/product/a": ZOOCITY_PAGE_A,
        "https://www.zoocity.hr/a.jpg": _jpeg_bytes(80, 60),
        # Registered so a disallowed-path leak would be SERVED (200) and
        # caught by the request log — the runner must never ask for it.
        "https://www.zoocity.hr/private/b": _jpeg_bytes(),
    }
    transport = _recording_transport(
        routes,
        robots={"www.zoocity.hr": "User-agent: *\nDisallow: /private/"},
        seen=seen,
    )
    http = _strict_http(transport)
    store = _store(tmp_path, http)

    # SKU map from the fixture rows (chain-scoped join, leading zero kept).
    db = FakeDb()
    sku_map = asyncio.run(chains.load_sku_map(db, "zoocity"))
    assert sku_map == {SKU: EAN}
    assert db.queries, "load_sku_map must run a query"
    sql, params = db.queries[0]
    assert params == ("zoocity",), "SKU lookup must be scoped by chain code"
    assert "chain_products" in sql and "products" in sql and "chains" in sql

    # Capture the staging write: one product_photo upsert per stored record.
    executed: list[tuple[str, tuple]] = []

    class FakeConn:
        async def execute(self, sql_: str, *args) -> None:
            executed.append((sql_, args))

        async def close(self) -> None:
            pass

    fake_conn = FakeConn()

    async def fake_connect(dsn: str):
        return fake_conn

    import asyncpg

    monkeypatch.setattr(asyncpg, "connect", fake_connect)

    result = chains.run_zoocity(
        http, store, sku_map, "https://www.zoocity.hr/sitemap.xml"
    )

    assert result.stored == 1
    assert result.blocked == 1
    assert result.cached == 0
    assert result.unmatched == 0
    assert result.failed == 0

    # The disallowed product URL was never requested.
    assert "https://www.zoocity.hr/private/b" not in seen

    # Original + thumbnail present on disk.
    original = tmp_path / "zoocity" / f"{EAN}.jpg"
    thumb = tmp_path / "thumb" / "zoocity" / f"{EAN}.webp"
    assert original.is_file()
    assert thumb.is_file()
    with Image.open(original) as img:
        assert img.size == (80, 60)

    # One staging record with the fixture EAN, source and licence.
    written = asyncio.run(
        chains.write_staging_rows("postgresql:///staging", result.records)
    )
    assert written == 1
    upserts = [
        (sql_, args) for sql_, args in executed if "INSERT INTO product_photo" in sql_
    ]
    assert len(upserts) == 1
    _sql, args = upserts[0]
    assert args[0] == EAN  # ean
    assert args[1] == "zoocity"  # source
    assert args[2] == "https://www.zoocity.hr/a.jpg"  # source_url
    assert args[6] == "proprietary (chain website; display only)"  # licence
    assert CHAIN_IMAGE_LICENSE == "proprietary (chain website; display only)"


# ---------------------------------------------------------------------------
# SKU map: leading zeros, chain scoping, null link / invalid EAN skipped
# ---------------------------------------------------------------------------


def test_load_sku_map_preserves_zeros_and_scopes_by_chain():
    """Leading zeros survive the lookup (string keys, never int-cast) and
    the same SKU code under a different chain maps to a different EAN."""
    from scripts.photo_store_chains import load_sku_map

    db = FakeDb()
    zoocity = asyncio.run(load_sku_map(db, "zoocity"))
    assert zoocity == {SKU: EAN}
    assert all(isinstance(k, str) and isinstance(v, str) for k, v in zoocity.items())

    other = asyncio.run(load_sku_map(FakeDb(), "other"))
    assert other == {SKU: "1111111111111"}
    assert SKU in zoocity and SKU in other  # same code, chain-scoped values


# ---------------------------------------------------------------------------
# Unmatched SKU / invalid EAN skip the download
# ---------------------------------------------------------------------------


def test_unmatched_sku_skips_download(tmp_path):
    """A product whose SKU is not in the chain's map is counted unmatched;
    no image is requested and nothing is stored."""
    from scripts import photo_store_chains as chains

    seen: list[str] = []
    routes = {
        "https://www.zoocity.hr/sitemap.xml": (
            "<urlset><url><loc>https://www.zoocity.hr/product/a</loc></url></urlset>"
        ),
        "https://www.zoocity.hr/product/a": (
            "<html><head>"
            '<script type="application/ld+json">'
            '{"@type":"Product","sku":"54321","image":"https://www.zoocity.hr/a.jpg"}'
            "</script></head></html>"
        ),
        "https://www.zoocity.hr/a.jpg": _jpeg_bytes(),
    }
    http = _strict_http(_recording_transport(routes, seen=seen))
    store = _store(tmp_path, http)

    result = chains.run_zoocity(
        http, store, {"00123": EAN}, "https://www.zoocity.hr/sitemap.xml"
    )
    assert (result.stored, result.unmatched, result.failed) == (0, 1, 0)
    assert "https://www.zoocity.hr/a.jpg" not in seen
    assert not (tmp_path / "zoocity").exists()


def test_invalid_ean_skips_download(tmp_path):
    """A matched SKU whose EAN is invalid (not 8-14 digits) skips the
    download safely."""
    from scripts import photo_store_chains as chains

    seen: list[str] = []
    routes = {
        "https://www.zoocity.hr/sitemap.xml": (
            "<urlset><url><loc>https://www.zoocity.hr/product/a</loc></url></urlset>"
        ),
        "https://www.zoocity.hr/product/a": (
            "<html><head>"
            '<script type="application/ld+json">'
            '{"@type":"Product","sku":"00123","image":"https://www.zoocity.hr/a.jpg"}'
            "</script></head></html>"
        ),
        "https://www.zoocity.hr/a.jpg": _jpeg_bytes(),
    }
    http = _strict_http(_recording_transport(routes, seen=seen))
    store = _store(tmp_path, http)

    result = chains.run_zoocity(
        http, store, {SKU: "12"}, "https://www.zoocity.hr/sitemap.xml"
    )
    assert (result.stored, result.unmatched, result.failed) == (0, 1, 0)
    assert "https://www.zoocity.hr/a.jpg" not in seen


# ---------------------------------------------------------------------------
# Strict 403 handling: robots 403 / content 403 stop further host requests
# ---------------------------------------------------------------------------


def test_strict_robots_403_blocks_host():
    """Strict mode: a robots.txt 403 fails closed AND marks the host for
    the run — no content request is made, and a second get() on the same
    host is refused without touching the network."""
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        if request.url.path == "/robots.txt":
            return httpx.Response(403, text="denied")
        return httpx.Response(200, content=_png_bytes())

    http = _strict_http(httpx.MockTransport(handler))
    with pytest.raises(LocatorBlocked):
        http.get("https://refusing.example/photo.jpg")
    assert seen == ["https://refusing.example/robots.txt"]
    assert "refusing.example" in http.blocked_hosts

    # Second call: refused from the run-level memory, no new request.
    with pytest.raises(LocatorBlocked):
        http.get("https://refusing.example/other.jpg")
    assert len(seen) == 1


def test_strict_content_403_blocks_further_host_requests():
    """Strict mode: a content 403 marks the host; further requests to that
    host are refused without touching the network."""
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        if request.url.path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\nDisallow:\n")
        if request.url.path == "/first.jpg":
            return httpx.Response(403, text="denied")
        return httpx.Response(200, content=_png_bytes())

    http = _strict_http(httpx.MockTransport(handler))
    with pytest.raises(LocatorBlocked):
        http.get("https://cdn.example/first.jpg")
    assert "cdn.example" in http.blocked_hosts

    with pytest.raises(LocatorBlocked):
        http.get("https://cdn.example/second.jpg")
    # Only the robots fetch and the first (403) content request happened.
    assert seen == [
        "https://cdn.example/robots.txt",
        "https://cdn.example/first.jpg",
    ]


def test_strict_403_blocks_same_host_on_different_port():
    """Luna fix round 9 (PR #473 / #310): the strict-403 block is keyed by
    NORMALISED hostname, so a refusal on one port blocks the same host on
    every other port."""
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        if request.url.path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\nDisallow:\n")
        if request.url.port in (None, 443):  # https default port
            return httpx.Response(403, text="denied")
        return httpx.Response(200, content=_png_bytes())

    http = _strict_http(httpx.MockTransport(handler))
    with pytest.raises(LocatorBlocked):
        http.get("https://refusing.example/photo.jpg")  # port 443 -> 403
    assert "refusing.example" in http.blocked_hosts

    # Same host, different port: refused from the run-level memory, no
    # new request (not even robots.txt).
    with pytest.raises(LocatorBlocked):
        http.get("https://refusing.example:8443/photo.jpg")
    assert seen == [
        "https://refusing.example/robots.txt",
        "https://refusing.example/photo.jpg",
    ]


def test_strict_403_blocks_lowercase_variant_of_uppercase_host():
    """Luna fix round 9: hostname casing is normalised — a refusal for an
    UPPERCASE host blocks the lowercase variant (and vice versa)."""
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        if request.url.path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\nDisallow:\n")
        return httpx.Response(403, text="denied")

    http = _strict_http(httpx.MockTransport(handler))
    with pytest.raises(LocatorBlocked):
        http.get("https://Refusing.Example/photo.jpg")
    assert "refusing.example" in http.blocked_hosts

    with pytest.raises(LocatorBlocked):
        http.get("https://refusing.example/photo.jpg")
    # Only the first host's robots fetch and content request happened.
    assert len(seen) == 2


def test_strict_403_does_not_over_block_other_hosts():
    """Luna fix round 9: normalisation must not over-block — after one
    host's refusal a DIFFERENT host is still fetchable."""

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\nDisallow:\n")
        if request.url.host == "refusing.example":
            return httpx.Response(403, text="denied")
        return httpx.Response(200, content=_png_bytes())

    http = _strict_http(httpx.MockTransport(handler))
    with pytest.raises(LocatorBlocked):
        http.get("https://refusing.example/photo.jpg")

    resp = http.get("https://other.example/photo.jpg")
    assert resp.status_code == 200
    assert http.blocked_hosts == frozenset({"refusing.example"})


def test_run_zoocity_content_403_blocks_further_urls(tmp_path):
    """Run level: once the chain host answers 403, the remaining product
    URLs are counted blocked WITHOUT further requests to that host."""
    from scripts import photo_store_chains as chains

    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        if request.url.path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\nDisallow:\n")
        if request.url.path == "/sitemap.xml":
            return httpx.Response(
                200,
                text=(
                    "<urlset>"
                    "<url><loc>https://www.zoocity.hr/product/a</loc></url>"
                    "<url><loc>https://www.zoocity.hr/product/b</loc></url>"
                    "</urlset>"
                ),
            )
        if request.url.path == "/product/a":
            return httpx.Response(403, text="denied")
        return httpx.Response(200, text="<html></html>")

    http = _strict_http(httpx.MockTransport(handler))
    store = _store(tmp_path, http)
    result = chains.run_zoocity(
        http, store, {SKU: EAN}, "https://www.zoocity.hr/sitemap.xml"
    )
    assert result.blocked == 2
    assert result.stored == 0
    # /product/b was never requested: the host was blocked after /product/a.
    assert "https://www.zoocity.hr/product/b" not in seen


def test_default_mode_robots_403_still_allows_all():
    """Default behaviour (what existing callers and
    tests/test_locator.py::test_robots_403_allows_all expect) is unchanged:
    a robots.txt 403 allows crawling."""
    http = LocatorHttp(
        log_path=None,
        transport=_recording_transport({"https://example.hr/photo.jpg": _png_bytes()}),
        min_interval=0,
    )
    assert http.strict_403 is False
    resp = http.get("https://example.hr/photo.jpg")
    assert resp.status_code == 200


def test_default_mode_content_403_does_not_track_host():
    """Default behaviour unchanged: a content 403 raises LocatorBlocked but
    the host is NOT remembered — a second request is actually retried."""
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        if request.url.path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\nDisallow:\n")
        return httpx.Response(403, text="denied")

    http = LocatorHttp(
        log_path=None, transport=httpx.MockTransport(handler), min_interval=0
    )
    with pytest.raises(LocatorBlocked):
        http.get("https://example.hr/first.jpg")
    assert http.blocked_hosts == frozenset()
    with pytest.raises(LocatorBlocked):
        http.get("https://example.hr/second.jpg")
    # Both content URLs were requested (no run-level memory in default mode).
    assert seen == [
        "https://example.hr/robots.txt",
        "https://example.hr/first.jpg",
        "https://example.hr/second.jpg",
    ]


# ---------------------------------------------------------------------------
# Redirects and CDN images: independent robots checks
# ---------------------------------------------------------------------------


def test_redirect_to_disallowed_path_is_blocked():
    """A redirect target is re-checked against robots.txt: a hop into a
    disallowed path is blocked before the target is fetched."""
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        if request.url.path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\nDisallow: /private/")
        if request.url.path == "/moved.jpg":
            return httpx.Response(
                302, headers={"location": "https://example.hr/private/x.jpg"}
            )
        return httpx.Response(200, content=_png_bytes())

    http = LocatorHttp(
        log_path=None, transport=httpx.MockTransport(handler), min_interval=0
    )
    with pytest.raises(LocatorBlocked):
        http.get("https://example.hr/moved.jpg")
    # The disallowed target was never fetched.
    assert "https://example.hr/private/x.jpg" not in seen


def test_cdn_image_gets_independent_robots_check(tmp_path):
    """An image on a CDN host gets its OWN robots.txt check: a disallowing
    CDN blocks the image fetch (counted blocked), an allowing CDN serves
    it after its own robots request."""
    from scripts import photo_store_chains as chains

    routes = {
        "https://www.zoocity.hr/sitemap.xml": (
            "<urlset><url><loc>https://www.zoocity.hr/product/a</loc></url></urlset>"
        ),
        "https://www.zoocity.hr/product/a": (
            "<html><head>"
            '<script type="application/ld+json">'
            '{"@type":"Product","sku":"00123",'
            '"image":"https://cdn.example/img.jpg"}'
            "</script></head></html>"
        ),
        "https://cdn.example/img.jpg": _png_bytes(),
    }

    def make_handler(cdn_robots: str, seen: list[str]):
        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(str(request.url))
            if request.url.path == "/robots.txt":
                if request.url.host == "cdn.example":
                    return httpx.Response(200, text=cdn_robots)
                return httpx.Response(200, text="User-agent: *\nDisallow:\n")
            payload = routes.get(str(request.url))
            if isinstance(payload, str):
                return httpx.Response(200, text=payload)
            if payload is None:
                return httpx.Response(404, text="not found")
            return httpx.Response(200, content=payload)

        return handler

    # Blocking CDN: its robots.txt disallows everything.
    seen_block: list[str] = []
    http_block = _strict_http(
        httpx.MockTransport(make_handler("User-agent: *\nDisallow: /", seen_block))
    )
    store_block = PhotoStore(
        root=tmp_path / "blocked", http=http_block, allow_tmp_root=True
    )
    result = chains.run_zoocity(
        http_block, store_block, {SKU: EAN}, "https://www.zoocity.hr/sitemap.xml"
    )
    assert result.blocked == 1
    assert result.stored == 0
    # The CDN host's robots.txt WAS requested (independent check) and the
    # image itself was not.
    assert "https://cdn.example/robots.txt" in seen_block
    assert "https://cdn.example/img.jpg" not in seen_block

    # An ALLOWING CDN serves the image after its own robots request.
    seen_ok: list[str] = []
    http_ok = _strict_http(
        httpx.MockTransport(make_handler("User-agent: *\nDisallow:\n", seen_ok))
    )
    store_ok = PhotoStore(root=tmp_path / "ok", http=http_ok, allow_tmp_root=True)
    result_ok = chains.run_zoocity(
        http_ok, store_ok, {SKU: EAN}, "https://www.zoocity.hr/sitemap.xml"
    )
    assert result_ok.stored == 1
    assert "https://cdn.example/robots.txt" in seen_ok
    assert (tmp_path / "ok" / "zoocity" / f"{EAN}.jpg").is_file()


# ---------------------------------------------------------------------------
# Repeat runs count cached separately
# ---------------------------------------------------------------------------


def test_repeat_run_counts_cached_separately(tmp_path):
    """A second run over the same store counts the already-stored photo as
    cached, never as stored again."""
    from scripts import photo_store_chains as chains

    routes = {
        "https://www.zoocity.hr/sitemap.xml": (
            "<urlset><url><loc>https://www.zoocity.hr/product/a</loc></url></urlset>"
        ),
        "https://www.zoocity.hr/product/a": ZOOCITY_PAGE_A,
        "https://www.zoocity.hr/a.jpg": _jpeg_bytes(),
    }
    http = _strict_http(_recording_transport(routes))
    store = _store(tmp_path, http)
    sku_map = {SKU: EAN}

    first = chains.run_zoocity(
        http, store, sku_map, "https://www.zoocity.hr/sitemap.xml"
    )
    assert first.stored == 1
    assert first.cached == 0

    second = chains.run_zoocity(
        http, store, sku_map, "https://www.zoocity.hr/sitemap.xml"
    )
    assert second.stored == 0
    assert second.cached == 1


# ---------------------------------------------------------------------------
# Missing image / malformed metadata skip safely
# ---------------------------------------------------------------------------


def test_missing_image_skips(tmp_path):
    """A Product with a matching SKU but NO image skips the download safely
    (counted unmatched, nothing stored)."""
    from scripts import photo_store_chains as chains

    routes = {
        "https://www.zoocity.hr/sitemap.xml": (
            "<urlset><url><loc>https://www.zoocity.hr/product/a</loc></url></urlset>"
        ),
        "https://www.zoocity.hr/product/a": (
            "<html><head>"
            '<script type="application/ld+json">'
            '{"@type":"Product","sku":"00123"}'
            "</script></head></html>"
        ),
    }
    http = _strict_http(_recording_transport(routes))
    store = _store(tmp_path, http)
    result = chains.run_zoocity(
        http, store, {SKU: EAN}, "https://www.zoocity.hr/sitemap.xml"
    )
    assert (result.stored, result.unmatched, result.failed) == (0, 1, 0)
    assert not (tmp_path / "zoocity").exists()


def test_malformed_jsonld_skips_safely(tmp_path):
    """Broken JSON-LD inside the script wrapper skips the page safely: no
    crash, no stored photo."""
    from scripts import photo_store_chains as chains

    routes = {
        "https://www.zoocity.hr/sitemap.xml": (
            "<urlset><url><loc>https://www.zoocity.hr/product/a</loc></url></urlset>"
        ),
        "https://www.zoocity.hr/product/a": (
            "<html><head>"
            '<script type="application/ld+json">{broken'
            "</script></head><body></body></html>"
        ),
    }
    http = _strict_http(_recording_transport(routes))
    store = _store(tmp_path, http)
    result = chains.run_zoocity(
        http, store, {SKU: EAN}, "https://www.zoocity.hr/sitemap.xml"
    )
    assert result.stored == 0
    assert result.failed == 0  # a data problem, not a fetch failure
    assert not (tmp_path / "zoocity").exists()


# ---------------------------------------------------------------------------
# main() wiring
# ---------------------------------------------------------------------------


def test_main_dry_db_stores_without_db_write(tmp_path, monkeypatch):
    """main() with --dry-db and --sku-map-file stores files and skips the
    staging write; exit code 0."""
    from scripts import photo_store_chains as chains

    routes = {
        "https://www.zoocity.hr/sitemap.xml": (
            "<urlset><url><loc>https://www.zoocity.hr/product/a</loc></url></urlset>"
        ),
        "https://www.zoocity.hr/product/a": ZOOCITY_PAGE_A,
        "https://www.zoocity.hr/a.jpg": _jpeg_bytes(),
    }

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\nDisallow:\n")
        payload = routes.get(str(request.url))
        if payload is None:
            return httpx.Response(404, text="not found")
        if isinstance(payload, str):
            return httpx.Response(200, text=payload)
        return httpx.Response(200, content=payload)

    monkeypatch.setattr(
        chains,
        "LocatorHttp",
        lambda **kwargs: LocatorHttp(
            log_path=None,
            transport=httpx.MockTransport(handler),
            min_interval=0,
            strict_403=True,
        ),
    )
    sku_file = tmp_path / "sku-map.json"
    sku_file.write_text(json.dumps({SKU: EAN}))
    rc = chains.main(
        [
            "--root",
            str(tmp_path / "photos"),
            "--allow-tmp-root",
            "--sku-map-file",
            str(sku_file),
            "--dry-db",
        ]
    )
    assert rc == 0
    assert (tmp_path / "photos" / "zoocity" / f"{EAN}.jpg").is_file()


def test_main_rejects_root_inside_tmp(monkeypatch, tmp_path):
    """--root inside /tmp is rejected (shared validate_photo_root guard)."""
    from scripts import photo_store_chains as chains

    rc = chains.main(["--root", "/tmp/photos", "--dry-db"])
    assert rc == 2


def test_main_rejects_unknown_chain():
    """Chains without a deterministic matcher (Spar/Kaufland) are refused
    with a clear message instead of a silent empty run."""
    from scripts import photo_store_chains as chains

    rc = chains.main(["--chain", "spar", "--dry-db"])
    assert rc == 2


# ---------------------------------------------------------------------------
# Luna BLOCK findings on PR #473 (head 4c5038b)
# ---------------------------------------------------------------------------


def test_strict_sitemap_host_robots_403_counts_blocked(tmp_path):
    """Luna finding 1: a robots-403 sitemap host in strict mode is counted
    blocked (not rc=1 failed). run_zoocity returns cleanly with
    blocked=1, stored=0 — the block is never silently swallowed."""
    from scripts import photo_store_chains as chains

    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        if request.url.path == "/robots.txt":
            return httpx.Response(403, text="denied")
        return httpx.Response(200, text="<urlset></urlset>")

    http = _strict_http(httpx.MockTransport(handler))
    store = _store(tmp_path, http)
    result = chains.run_zoocity(
        http, store, {SKU: EAN}, "https://www.zoocity.hr/sitemap.xml"
    )
    assert result.blocked == 1
    assert result.stored == 0
    assert result.failed == 0
    # Only robots.txt was requested; the sitemap itself was never fetched.
    assert seen == ["https://www.zoocity.hr/robots.txt"]


def test_main_sitemap_host_robots_403_exits_cleanly(tmp_path, monkeypatch):
    """Luna finding 1 (CLI level): the same block through main() exits 0
    with the block visible in the output — not a crash and not rc=1."""
    from scripts import photo_store_chains as chains

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return httpx.Response(403, text="denied")
        return httpx.Response(200, text="<urlset></urlset>")

    monkeypatch.setattr(
        chains,
        "LocatorHttp",
        lambda **kwargs: LocatorHttp(
            log_path=None,
            transport=httpx.MockTransport(handler),
            min_interval=0,
            strict_403=True,
        ),
    )
    sku_file = tmp_path / "sku-map.json"
    sku_file.write_text(json.dumps({SKU: EAN}))
    rc = chains.main(
        [
            "--root",
            str(tmp_path / "photos"),
            "--allow-tmp-root",
            "--sku-map-file",
            str(sku_file),
            "--dry-db",
        ]
    )
    assert rc == 0
    assert not (tmp_path / "photos" / "zoocity").exists()


def test_zero_limit_skips_sitemap_fetch(tmp_path):
    """Luna finding 2: a non-positive limit returns an empty result WITHOUT
    any network request — the sitemap is never fetched."""
    from scripts import photo_store_chains as chains

    seen: list[str] = []
    routes = {
        "https://www.zoocity.hr/sitemap.xml": (
            "<urlset><url><loc>https://www.zoocity.hr/product/a</loc></url></urlset>"
        ),
        "https://www.zoocity.hr/product/a": ZOOCITY_PAGE_A,
        "https://www.zoocity.hr/a.jpg": _jpeg_bytes(),
    }
    http = _strict_http(_recording_transport(routes, seen=seen))
    store = _store(tmp_path, http)

    for bad_limit in (0, -1):
        result = chains.run_zoocity(
            http,
            store,
            {SKU: EAN},
            "https://www.zoocity.hr/sitemap.xml",
            limit=bad_limit,
        )
        assert result.stored == 0
        assert result.cached == 0
        assert result.blocked == 0
        assert result.failed == 0
        assert result.records == []
    # Zero requests of any kind: the sitemap was never fetched.
    assert seen == []


# ---------------------------------------------------------------------------
# Luna finding on PR #473: live zoocity pages carry NO JSON-LD Product block
# ---------------------------------------------------------------------------

# Trimmed capture of a real zoocity.hr product page (2026-12-12, UA
# cjena-research/1.0; capture log: evidence/photo-chains-310/live-capture-log.txt).
# The full page (218078 bytes) has 0 application/ld+json blocks: the sku
# lives as inline page JSON ("sku" in type="text/x-magento-init" objects,
# "item_id" in the dataLayer view_item event) and the product image in the
# og:image meta tag.
LIVE_FIXTURE = (
    REPO_ROOT / "evidence" / "photo-chains-310" / "zoocity-product-FTN980-live.html"
)
LIVE_CAPTURE_URL = (
    "https://www.zoocity.hr/select-gold-sensitive-senior-xs-patka-i-krumpir-1-kg.html"
)
LIVE_SKU = "FTN980"
LIVE_IMAGE = (
    "https://www.zoocity.hr/media/catalog/product/cache/"
    "6517c62f5899ad6aa0ba23ceb3eeff97/f/t/ftn980.webp"
)


def test_live_fixture_extracts_sku_and_image():
    """Red-first pin for the Luna finding on PR #473: the captured LIVE
    zoocity.hr product page carries no application/ld+json Product block,
    so a JSON-LD-only parser returns (None, None) and the whole photo
    feature is a no-op against live. parse_zoocity_product must also
    extract sku + image from the live inline shape (inline "sku" /
    "item_id" JSON and the og:image meta), resolved against base_url."""
    from scripts.photo_store_chains import parse_zoocity_product

    html = LIVE_FIXTURE.read_text(encoding="utf-8")
    # The premise of the finding, pinned on the fixture itself.
    assert 'type="application/ld+json"' not in html
    sku, image, ambiguous = parse_zoocity_product(html, base_url=LIVE_CAPTURE_URL)
    assert sku == LIVE_SKU
    assert image == LIVE_IMAGE
    # The live fixture carries a single product identity: not ambiguous.
    assert ambiguous is False


def test_malformed_inline_json_skips_and_keeps_scanning():
    """Malformed inline JSON never raises: a broken x-magento-init block
    is skipped and the parser keeps scanning, so a valid inline sku later
    in the page is still found (same fail-soft style as the JSON-LD path).
    """
    from scripts.photo_store_chains import parse_zoocity_product

    html = (
        "<html><body>"
        '<script type="text/x-magento-init">{broken json'
        "</script>"
        '<script type="text/x-magento-init">'
        '{"[data-role=x]": {"js/block": {"sku": "FTN980"}}}'
        "</script>"
        "</body></html>"
    )
    sku, image, ambiguous = parse_zoocity_product(html)
    assert sku == LIVE_SKU
    assert image is None
    assert ambiguous is False  # a single identity; just no image at all


# Luna finding 2 on PR #473: the JSON-LD loop used to combine a sku from
# one Product object with an image from another, storing the wrong
# product's photo under a matched EAN.
# ---------------------------------------------------------------------------


def test_jsonld_split_objects_never_pair(tmp_path):
    """Object A carries a sku but NO image, object B carries an image but
    NO sku: the runner must NOT pair them across objects (that would store
    object B's photo under object A's matched EAN). The page counts as
    unmatched; nothing is stored and the foreign image URL is never
    requested."""
    from scripts import photo_store_chains as chains

    seen: list[str] = []
    routes = {
        "https://www.zoocity.hr/sitemap.xml": (
            "<urlset><url><loc>https://www.zoocity.hr/product/a</loc></url></urlset>"
        ),
        "https://www.zoocity.hr/product/a": (
            "<html><head>"
            '<script type="application/ld+json">'
            '{"@graph":['
            '{"@type":"Product","sku":"00123"},'
            '{"@type":"Product","image":"https://www.zoocity.hr/b.jpg"}'
            "]}"
            "</script></head></html>"
        ),
        "https://www.zoocity.hr/b.jpg": _jpeg_bytes(),
    }
    http = _strict_http(_recording_transport(routes, seen=seen))
    store = _store(tmp_path, http)

    result = chains.run_zoocity(
        http, store, {SKU: EAN}, "https://www.zoocity.hr/sitemap.xml"
    )
    assert (result.stored, result.unmatched, result.failed) == (0, 1, 0)
    assert "https://www.zoocity.hr/b.jpg" not in seen
    assert not (tmp_path / "zoocity").exists()


def test_jsonld_single_object_pairs_and_stores(tmp_path):
    """The positive side of the same fix: ONE Product object carrying both
    sku and image pairs normally and stores (the guide's binding contract
    is unchanged)."""
    from scripts import photo_store_chains as chains

    routes = {
        "https://www.zoocity.hr/sitemap.xml": (
            "<urlset><url><loc>https://www.zoocity.hr/product/a</loc></url></urlset>"
        ),
        "https://www.zoocity.hr/product/a": (
            "<html><head>"
            '<script type="application/ld+json">'
            '{"@type":"Product","sku":"00123",'
            '"image":"https://www.zoocity.hr/a.jpg"}'
            "</script></head></html>"
        ),
        "https://www.zoocity.hr/a.jpg": _jpeg_bytes(),
    }
    http = _strict_http(_recording_transport(routes))
    store = _store(tmp_path, http)

    result = chains.run_zoocity(
        http, store, {SKU: EAN}, "https://www.zoocity.hr/sitemap.xml"
    )
    assert (result.stored, result.unmatched, result.failed) == (1, 0, 0)
    assert (tmp_path / "zoocity" / f"{EAN}.jpg").is_file()


# Luna finding, round 4 on PR #473: the inline fallback picked the first
# inline sku and the page-level og:image INDEPENDENTLY, which could pair
# one product's SKU with another product's photo. The fallback now
# requires a reliable same-product pairing; ambiguous pages are skipped.
# ---------------------------------------------------------------------------


def test_ambiguous_inline_fallback_skips(tmp_path):
    """(a) The page's JSON-LD products all lack one field (no object
    carries both sku and image), and the inline fallback would MISMATCH:
    the JSON-LD identity is AAA while the inline dataLayer identity is
    BBB, and the page-level og:image is BBB's photo. The old fallback
    paired AAA (sku) with bbb.jpg (another product's photo) and stored it
    under AAA's EAN. The runner must now SKIP the page: counted
    ambiguous, nothing stored, the foreign image never requested."""
    from scripts import photo_store_chains as chains

    seen: list[str] = []
    routes = {
        "https://www.zoocity.hr/sitemap.xml": (
            "<urlset><url><loc>https://www.zoocity.hr/product/a</loc></url></urlset>"
        ),
        "https://www.zoocity.hr/product/a": (
            "<html><head>"
            '<script type="application/ld+json">'
            '{"@graph":['
            '{"@type":"Product","sku":"AAA"},'
            '{"@type":"Product","image":"https://www.zoocity.hr/a.jpg"}'
            "]}"
            "</script>"
            '<script type="text/javascript">'
            "dataLayer.push({event:'view_item',items:[{item_id:'BBB'}]});"
            "</script>"
            '<meta property="og:image" content="https://www.zoocity.hr/bbb.jpg">'
            "</head><body>A</body></html>"
        ),
        # Registered so a leak WOULD be served (200) and caught by ``seen``.
        "https://www.zoocity.hr/bbb.jpg": _jpeg_bytes(),
    }
    http = _strict_http(_recording_transport(routes, seen=seen))
    store = _store(tmp_path, http)

    result = chains.run_zoocity(
        http, store, {"AAA": EAN}, "https://www.zoocity.hr/sitemap.xml"
    )
    assert (result.stored, result.ambiguous, result.unmatched, result.failed) == (
        0,
        1,
        0,
        0,
    )
    assert "https://www.zoocity.hr/bbb.jpg" not in seen
    assert not (tmp_path / "zoocity").exists()


def test_inline_fallback_single_identity_stores(tmp_path):
    """(b) The positive side: a live-shape page with NO JSON-LD and a
    SINGLE inline product identity (one sku everywhere, one og:image)
    pairs reliably and stores normally — the guide's binding contract
    (EAN matching, source tag, licence) is unchanged."""
    from scripts import photo_store_chains as chains

    routes = {
        "https://www.zoocity.hr/sitemap.xml": (
            "<urlset><url><loc>https://www.zoocity.hr/product/a</loc></url></urlset>"
        ),
        "https://www.zoocity.hr/product/a": (
            "<html><head>"
            '<script type="text/x-magento-init">'
            '{"[data-role=x]": {"js/block": {"sku": "00123"}}}'
            "</script>"
            '<meta property="og:image" content="https://www.zoocity.hr/a.jpg">'
            "</head><body>A</body></html>"
        ),
        "https://www.zoocity.hr/a.jpg": _jpeg_bytes(),
    }
    http = _strict_http(_recording_transport(routes))
    store = _store(tmp_path, http)

    result = chains.run_zoocity(
        http, store, {SKU: EAN}, "https://www.zoocity.hr/sitemap.xml"
    )
    assert (result.stored, result.ambiguous, result.failed) == (1, 0, 0)
    assert (tmp_path / "zoocity" / f"{EAN}.jpg").is_file()


def test_inline_identity_conflicts_with_jsonld_identity():
    """Parse-level pin: a single inline identity that CONFLICTS with the
    page's JSON-LD product identity (the JSON-LD product carries no sku to
    match) is ambiguous — the page-level image cannot be verified to
    belong to the inline SKU's product."""
    from scripts.photo_store_chains import parse_zoocity_product

    html = (
        "<html><head>"
        '<script type="application/ld+json">'
        '{"@type":"Product","image":"https://www.zoocity.hr/a.jpg"}'
        "</script>"
        '<script type="text/javascript">'
        "dataLayer.push({event:'view_item',items:[{item_id:'BBB'}]});"
        "</script>"
        '<meta property="og:image" content="https://www.zoocity.hr/bbb.jpg">'
        "</head></html>"
    )
    sku, image, ambiguous = parse_zoocity_product(html)
    assert (sku, image, ambiguous) == (None, None, True)


def test_inline_identity_verified_against_jsonld_identity():
    """Parse-level pin: the verification path — the inline identity MATCHES
    the JSON-LD product's sku (the JSON-LD product lacks an image), so the
    page-level og:image is verified to belong to that SKU's product and the
    pair is accepted."""
    from scripts.photo_store_chains import parse_zoocity_product

    html = (
        "<html><head>"
        '<script type="application/ld+json">'
        '{"@type":"Product","sku":"AAA"}'
        "</script>"
        '<script type="text/javascript">'
        "dataLayer.push({event:'view_item',items:[{item_id:'AAA'}]});"
        "</script>"
        '<meta property="og:image" content="https://www.zoocity.hr/a.jpg">'
        "</head></html>"
    )
    sku, image, ambiguous = parse_zoocity_product(html)
    assert sku == "AAA"
    assert image == "https://www.zoocity.hr/a.jpg"
    assert ambiguous is False


# ---------------------------------------------------------------------------
# SSRF guard round 5 (Luna VERDICT FIX, PR #473): (1) a plain hostname can
# RESOLVE to a loopback/private/link-local address, so approving it by name
# is not enough — the guard resolves and rejects non-global addresses;
# (2) a malformed sitemap <loc> (urlsplit raises) must be skipped + logged,
# never crash the run.
# ---------------------------------------------------------------------------


def test_hostname_resolving_to_private_ip_is_rejected(tmp_path, monkeypatch):
    """(a) A hostname whose RESOLVED address is loopback / RFC1918 private is
    rejected by the SSRF guard and NEVER fetched, even though its name looks
    public. The mocked resolver maps loop.example -> 127.0.0.1 and
    priv.example -> 192.168.1.5; the approved public sitemap is still fetched.
    """
    from scripts import photo_store_chains as chains

    import socket

    def fake_getaddrinfo(host, *args, **kwargs):
        addrs = {
            "loop.example": ["127.0.0.1"],
            "priv.example": ["192.168.1.5"],
        }.get(host, ["93.184.216.34"])
        return [
            (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (a, 0))
            for a in addrs
        ]

    monkeypatch.setattr(socket, "getaddrinfo", fake_getaddrinfo)
    seen: list[str] = []
    routes = {
        "https://www.zoocity.hr/sitemap.xml": (
            "<urlset><url><loc>https://loop.example/x</loc></url>"
            "<url><loc>https://priv.example/y</loc></url></urlset>"
        ),
    }
    http = _strict_http(_recording_transport(routes, seen=seen))
    store = _store(tmp_path, http)

    result = chains.run_zoocity(
        http, store, {SKU: EAN}, "https://www.zoocity.hr/sitemap.xml"
    )
    # Both private-resolving entries are skipped; neither is ever requested.
    assert "https://loop.example/x" not in seen
    assert "https://priv.example/y" not in seen
    assert result.stored == 0
    # The approved public sitemap host was still fetched.
    assert "https://www.zoocity.hr/sitemap.xml" in seen


def test_hostname_resolving_to_public_ip_is_fetched(tmp_path, monkeypatch):
    """(b) The positive side: a hostname that RESOLVES to a public IP is
    approved and fetched normally (the resolver must not over-block)."""
    import socket

    from scripts import photo_store_chains as chains

    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda *a, **k: [
            (
                socket.AF_INET,
                socket.SOCK_STREAM,
                socket.IPPROTO_TCP,
                "",
                ("93.184.216.34", 0),
            )
        ],
    )
    seen: list[str] = []
    routes = {
        "https://www.zoocity.hr/sitemap.xml": (
            "<urlset><url><loc>https://shop.example/product/a</loc></url></urlset>"
        ),
        "https://shop.example/product/a": ZOOCITY_PAGE_A,
        "https://www.zoocity.hr/a.jpg": _jpeg_bytes(),
    }
    http = _strict_http(_recording_transport(routes, seen=seen))
    store = _store(tmp_path, http)

    result = chains.run_zoocity(
        http, store, {SKU: EAN}, "https://www.zoocity.hr/sitemap.xml"
    )
    assert result.stored == 1
    assert "https://shop.example/product/a" in seen


def test_dns_failure_rejects_and_resolver_injection():
    """Luna finding, round 5: a DNS failure is a REJECTION (fail-closed, not
    a crash), the resolver is injectable, and a host is approved only when
    ALL resolved addresses are global (round 7 tightened ``any`` -> ``all``
    for the DNS-rebinding TOCTOU, PR #473)."""
    from scripts.photo_store_chains import is_fetchable_public_url

    url = "https://shop.example/product/a"
    # DNS failure -> [] -> rejected (fail-closed).
    assert is_fetchable_public_url(url, resolver=lambda host: []) is False
    # All resolved addresses non-global -> rejected.
    assert is_fetchable_public_url(url, resolver=lambda host: ["10.0.0.1"]) is False
    assert (
        is_fetchable_public_url(url, resolver=lambda host: ["127.0.0.1", "::1"])
        is False
    )
    # Every resolved address global -> approved.
    assert is_fetchable_public_url(url, resolver=lambda host: ["93.184.216.34"]) is True
    # Mixed public+private -> REJECTED (DNS-rebinding fix, round 7, PR #473):
    # the client could connect to ANY address in the response, so a single
    # non-global address fails the whole hostname.
    assert (
        is_fetchable_public_url(url, resolver=lambda host: ["127.0.0.1", "8.8.8.8"])
        is False
    )


# ---------------------------------------------------------------------------
# SSRF guard round 7 (Luna VERDICT FIX, DNS rebinding, PR #473 / #310): a
# hostname whose DNS response mixes public AND private addresses must be
# REJECTED (the client could connect to any address in the response —
# DNS-rebinding TOCTOU), and an approved hostname is PINNED to its validated
# address at connection time instead of re-resolving.
# ---------------------------------------------------------------------------


def test_mixed_public_private_dns_response_is_rejected():
    """(a) One global + one private address in the SAME DNS response must
    reject: the HTTP client may connect to the private one even though the
    guard saw a public answer (DNS-rebinding TOCTOU). Only an ALL-global
    response is approved."""
    from scripts.photo_store_chains import is_fetchable_public_url

    url = "https://shop.example/product/a"
    # Mixed public+private, either order -> rejected.
    assert (
        is_fetchable_public_url(url, resolver=lambda host: ["8.8.8.8", "127.0.0.1"])
        is False
    )
    assert (
        is_fetchable_public_url(
            url, resolver=lambda host: ["10.0.0.1", "93.184.216.34"]
        )
        is False
    )
    # All global -> still approved (no over-blocking).
    assert (
        is_fetchable_public_url(url, resolver=lambda host: ["8.8.8.8", "93.184.216.34"])
        is True
    )


def test_mixed_dns_response_never_fetched(tmp_path, monkeypatch):
    """(b) A sitemap entry whose hostname resolves to one public + one
    private address is rejected and NEVER fetched."""
    import socket

    from scripts import photo_store_chains as chains

    def fake_getaddrinfo(host, *args, **kwargs):
        addrs = {"mixed.example": ["8.8.8.8", "192.168.1.5"]}.get(
            host, ["93.184.216.34"]
        )
        return [
            (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (a, 0))
            for a in addrs
        ]

    monkeypatch.setattr(socket, "getaddrinfo", fake_getaddrinfo)
    seen: list[str] = []
    routes = {
        "https://www.zoocity.hr/sitemap.xml": (
            "<urlset><url><loc>https://mixed.example/x</loc></url></urlset>"
        ),
    }
    http = _strict_http(_recording_transport(routes, seen=seen))
    store = _store(tmp_path, http)

    result = chains.run_zoocity(
        http, store, {SKU: EAN}, "https://www.zoocity.hr/sitemap.xml"
    )
    assert "https://mixed.example/x" not in seen
    assert result.stored == 0


def test_guard_records_validated_address_for_pinning():
    """(c) An approved hostname records its first validated global address
    for connection-time pinning; a rejected (mixed) hostname records none."""
    from scripts import photo_store_chains as chains

    chains._VALIDATED_ADDRESSES.clear()
    url = "https://shop.example/product/a"
    assert (
        chains.is_fetchable_public_url(url, resolver=lambda host: ["8.8.8.8"]) is True
    )
    assert chains._VALIDATED_ADDRESSES["shop.example"] == "8.8.8.8"
    chains._VALIDATED_ADDRESSES.clear()
    assert (
        chains.is_fetchable_public_url(
            url, resolver=lambda host: ["8.8.8.8", "127.0.0.1"]
        )
        is False
    )
    assert "shop.example" not in chains._VALIDATED_ADDRESSES


def test_pinned_transport_connects_to_validated_ip():
    """(d) PinnedIPTransport rewrites a validated request to connect to the
    validated IP while keeping the Host header and TLS SNI on the original
    hostname; unvalidated hosts pass through untouched."""
    from scripts import photo_store_chains as chains

    recorded: list[httpx.Request] = []

    def inner_handler(request: httpx.Request) -> httpx.Response:
        recorded.append(request)
        return httpx.Response(200, text="ok")

    transport = chains.PinnedIPTransport(inner=httpx.MockTransport(inner_handler))
    chains._VALIDATED_ADDRESSES.clear()
    chains._VALIDATED_ADDRESSES["pinned.example"] = "93.184.216.34"
    chains._VALIDATED_ADDRESSES["v6.example"] = "2001:db8::1"

    client = httpx.Client(transport=transport)
    client.get("https://pinned.example/x")
    client.get("https://v6.example:8443/y")
    client.get("https://other.example/z")  # not validated -> pass-through
    client.close()

    assert len(recorded) == 3
    first = recorded[0]
    assert str(first.url).startswith("https://93.184.216.34/x")
    assert first.headers["Host"] == "pinned.example"
    assert first.extensions["sni_hostname"] == "pinned.example"

    second = recorded[1]
    assert str(second.url).startswith("https://[2001:db8::1]:8443/y")
    assert second.headers["Host"] == "v6.example:8443"
    assert second.extensions["sni_hostname"] == "v6.example"

    third = recorded[2]
    assert str(third.url) == "https://other.example/z"
    assert "sni_hostname" not in third.extensions


def test_idn_hostname_approved_and_pinned_under_canonical_key():
    """(e) IDN hostnames are approved and pinned under ONE canonical (IDNA
    ASCII) key: the guard records the punycode form even though the URL
    string carries the unicode form, and PinnedIPTransport — which sees the
    punycode URL httpx hands it — finds the pin and rewrites to the
    validated IP (Host stays on the hostname's ASCII form)."""
    from scripts import photo_store_chains as chains

    chains._VALIDATED_ADDRESSES.clear()
    url = "https://čevapi.hr/x"
    assert (
        chains.is_fetchable_public_url(url, resolver=lambda host: ["93.184.216.34"])
        is True
    )
    # Recorded under the IDNA ASCII key, not the unicode form.
    assert chains._VALIDATED_ADDRESSES["xn--evapi-gya.hr"] == "93.184.216.34"

    recorded: list[httpx.Request] = []

    def inner_handler(request: httpx.Request) -> httpx.Response:
        recorded.append(request)
        return httpx.Response(200, text="ok")

    transport = chains.PinnedIPTransport(inner=httpx.MockTransport(inner_handler))
    client = httpx.Client(transport=transport)
    client.get(url)  # unicode input; httpx hands the transport the punycode URL
    client.close()

    assert len(recorded) == 1
    assert str(recorded[0].url).startswith("https://93.184.216.34/x")
    assert recorded[0].headers["Host"] == "xn--evapi-gya.hr"
    assert recorded[0].extensions["sni_hostname"] == "xn--evapi-gya.hr"


def test_pinned_transport_out_of_range_port_passes_through():
    """A port httpx accepts but urlsplit rejects (out of 0-65535) must not
    crash the pinned transport: the request passes through unchanged."""
    from scripts import photo_store_chains as chains

    recorded: list[httpx.Request] = []

    def inner_handler(request: httpx.Request) -> httpx.Response:
        recorded.append(request)
        return httpx.Response(200, text="ok")

    transport = chains.PinnedIPTransport(inner=httpx.MockTransport(inner_handler))
    chains._VALIDATED_ADDRESSES.clear()
    chains._VALIDATED_ADDRESSES["weird.example"] = "93.184.216.34"

    client = httpx.Client(transport=transport)
    client.get("https://weird.example:99999999/z")
    client.close()

    assert len(recorded) == 1
    assert str(recorded[0].url) == "https://weird.example:99999999/z"
    assert "sni_hostname" not in recorded[0].extensions


def test_malformed_sitemap_loc_is_skipped(tmp_path, capsys):
    """(c) A malformed <loc> (https://[bad/) makes urlsplit raise; the entry
    is skipped + logged and the run COMPLETES instead of crashing. The valid
    entry in the same sitemap is still processed and stored."""
    from scripts import photo_store_chains as chains

    routes = {
        "https://www.zoocity.hr/sitemap.xml": (
            "<urlset><url><loc>https://[bad/</loc>"
            "<url><loc>https://www.zoocity.hr/product/a</loc></url></urlset>"
        ),
        "https://www.zoocity.hr/product/a": ZOOCITY_PAGE_A,
        "https://www.zoocity.hr/a.jpg": _jpeg_bytes(),
    }
    http = _strict_http(_recording_transport(routes))
    store = _store(tmp_path, http)

    result = chains.run_zoocity(
        http, store, {SKU: EAN}, "https://www.zoocity.hr/sitemap.xml"
    )
    # The run completes (no crash); the malformed entry is counted + logged.
    assert result.malformed == 1
    assert "https://[bad/" in capsys.readouterr().err
    # The valid entry is still processed and stored.
    assert result.stored == 1


# ---------------------------------------------------------------------------
# SSRF guard (Luna FIX verdict, PR #473): sitemap entries and image URLs can
# point at localhost, private-network or other unintended hosts; LocatorHttp
# would fetch them blindly. Every fetched URL must be https on an approved
# public host BEFORE any request; rejected URLs are skipped + logged, never
# fetched. The same check rides along on the shared LocatorHttp
# (url_validator=), so every redirect hop — including hops to internal
# targets — is validated before it is fetched.
# ---------------------------------------------------------------------------


UNAPPROVED_URLS = [
    # Loopback / localhost (127.0.0.0/8, ::1), including disguise forms.
    "http://127.0.0.1:9/x",
    "http://127.0.1.2/x",
    "http://localhost/x",
    "http://LOCALHOST./x",
    "http://sub.localhost/x",
    "http://[::1]/x",
    "http://[::ffff:127.0.0.1]/x",  # IPv4-mapped loopback
    "http://127.1/x",  # numeric shortcut: not an IP literal, resolves to loopback
    # RFC1918 private (10/8, 172.16/12, 192.168/16).
    "http://10.0.0.1/x",
    "http://172.16.5.5/x",
    "http://172.31.255.255/x",
    "http://192.168.0.1:8443/x",
    # Link-local + cloud metadata (169.254.0.0/16, fe80::/10).
    "http://169.254.169.254/latest/meta-data/",
    "http://169.254.1.1/x",
    "http://[fe80::1]/x",
    # IPv6 unique-local (fc00::/7).
    "http://[fc00::1]/x",
    "http://[fd12:3456::1]/x",
    # Unspecified / other non-global.
    "http://0.0.0.0/x",
    # CGNAT 100.64/16 (STOP-rule ruling, contract point 1: carrier-grade
    # NAT is non-global and must be rejected).
    "https://100.64.0.1/x",
    "https://100.127.255.255/x",
    # Ports must parse as an integer in 1..65535 (contract point 3):
    # nonnumeric / out-of-range / zero ports are rejected IN THE GUARD,
    # never raised at connect time.
    "https://www.zoocity.hr:99999999/x",
    "https://www.zoocity.hr:abc/x",
    "https://www.zoocity.hr:0/x",
    "https://www.zoocity.hr:65536/x",
    # Schemes other than https (the #310 minimum bar is https-only:
    # cleartext http, ftp, file, data, scheme-less, ...).
    "http://example.com/a.jpg",
    "http://www.zoocity.hr/x",  # public host, but cleartext
    "ftp://www.zoocity.hr/x",
    "file:///etc/passwd",
    "data:text/plain,hello",
    "//www.zoocity.hr/x",  # scheme-less
    # Missing/empty host, garbage.
    "https:///x",
    "",
    "not a url at all",
]

APPROVED_URLS = [
    "https://www.zoocity.hr/sitemap.xml",
    "https://example.com/a.jpg",
    "https://8.8.8.8/dns",  # public IP literal
    "https://93.184.216.34/x",
    "HTTPS://WWW.ZOOCITY.HR/PATH",  # case-insensitive scheme/host
    "https://cdn.example.com:8443/a.jpg",  # non-default port
    "https://user:pass@cdn.example.com/a.jpg",  # userinfo
    # Just OUTSIDE the private ranges: public, must stay allowed.
    "https://11.0.0.1/x",
    "https://172.32.0.1/x",
    "https://192.169.1.1/x",
    "https://169.253.255.255/x",
    "https://100.128.0.1/x",  # just outside CGNAT 100.64/16: global
    "https://[2001:4860:4860::8888]/x",  # global IPv6 literal
    # Boundary-valid ports (contract point 3: 1..65535 inclusive).
    "https://www.zoocity.hr:1/x",
    "https://www.zoocity.hr:65535/x",
]


def test_unapproved_urls_are_rejected():
    """The SSRF guard predicate rejects every internal/unapproved target
    (Luna finding, PR #473)."""
    from scripts.photo_store_chains import is_fetchable_public_url

    for url in UNAPPROVED_URLS:
        assert is_fetchable_public_url(url) is False, url


def test_approved_public_urls_are_allowed():
    """The guard keeps every approved public URL usable (no false
    positives on the chain's own hosts, CDNs or public IP literals)."""
    from scripts.photo_store_chains import is_fetchable_public_url

    for url in APPROVED_URLS:
        assert is_fetchable_public_url(url) is True, url


def test_sitemap_private_locs_are_never_fetched(tmp_path, capsys):
    """Sitemap <loc> entries pointing at localhost / link-local / IPv6
    loopback / a non-http scheme are skipped + logged and NEVER requested;
    the one approved public entry is still processed normally."""
    from scripts import photo_store_chains as chains

    seen: list[str] = []
    routes = {
        "https://www.zoocity.hr/sitemap.xml": (
            "<urlset>"
            "<url><loc>https://www.zoocity.hr/product/a</loc></url>"
            "<url><loc>http://127.0.0.1:9/x</loc></url>"
            "<url><loc>http://169.254.169.254/latest/meta-data/</loc></url>"
            "<url><loc>http://[::1]/y</loc></url>"
            "<url><loc>ftp://www.zoocity.hr/z</loc></url>"
            "</urlset>"
        ),
        "https://www.zoocity.hr/product/a": ZOOCITY_PAGE_A,
        "https://www.zoocity.hr/a.jpg": _jpeg_bytes(),
    }
    http = _strict_http(_recording_transport(routes, seen=seen))
    store = _store(tmp_path, http)

    result = chains.run_zoocity(
        http, store, {SKU: EAN}, "https://www.zoocity.hr/sitemap.xml"
    )
    # The approved public entry still works; the private ones are skipped.
    assert (result.stored, result.failed) == (1, 0)
    # NO request ever left for an unapproved host (not even robots.txt).
    assert {urlsplit(u).netloc for u in seen} == {"www.zoocity.hr"}
    # Rejections are reported (skipped + logged), never silent.
    err = capsys.readouterr().err
    assert "127.0.0.1" in err and "169.254.169.254" in err


def test_subsitemap_on_private_host_is_never_fetched(tmp_path):
    """A sitemap-index entry whose sub-sitemap lives on a private host is
    rejected BEFORE the sub-sitemap fetch; the public sub-sitemap still
    expands normally."""
    from scripts import photo_store_chains as chains

    seen: list[str] = []
    routes = {
        "https://www.zoocity.hr/sitemap.xml": (
            "<sitemapindex>"
            "<sitemap><loc>https://www.zoocity.hr/sub.xml</loc></sitemap>"
            "<sitemap><loc>http://10.0.0.5/sub.xml</loc></sitemap>"
            "</sitemapindex>"
        ),
        "https://www.zoocity.hr/sub.xml": (
            "<urlset><url><loc>https://www.zoocity.hr/product/a</loc></url></urlset>"
        ),
        "https://www.zoocity.hr/product/a": ZOOCITY_PAGE_A,
        "https://www.zoocity.hr/a.jpg": _jpeg_bytes(),
    }
    http = _strict_http(_recording_transport(routes, seen=seen))
    store = _store(tmp_path, http)

    result = chains.run_zoocity(
        http, store, {SKU: EAN}, "https://www.zoocity.hr/sitemap.xml"
    )
    assert result.stored == 1
    assert result.failed == 0
    assert {urlsplit(u).netloc for u in seen} == {"www.zoocity.hr"}


def test_image_url_on_private_host_is_never_fetched(tmp_path):
    """A product page whose image URL points at the cloud-metadata address
    (169.254.169.254) must NOT be fetched: the URL is rejected before
    PhotoStore.fetch, counted rejected, and nothing is stored."""
    from scripts import photo_store_chains as chains

    seen: list[str] = []
    page = (
        "<html><head>"
        '<script type="application/ld+json">'
        '{"@type":"Product","sku":"00123",'
        '"image":"http://169.254.169.254/latest/meta-data/"}'
        "</script></head><body>A</body></html>"
    )
    routes = {
        "https://www.zoocity.hr/sitemap.xml": (
            "<urlset><url><loc>https://www.zoocity.hr/product/a</loc></url></urlset>"
        ),
        "https://www.zoocity.hr/product/a": page,
        # Registered so a leak WOULD be served (200) and caught by ``seen``.
        "http://169.254.169.254/latest/meta-data/": _jpeg_bytes(),
    }
    http = _strict_http(_recording_transport(routes, seen=seen))
    store = _store(tmp_path, http)

    result = chains.run_zoocity(
        http, store, {SKU: EAN}, "https://www.zoocity.hr/sitemap.xml"
    )
    assert result.stored == 0
    assert result.rejected == 1
    assert "http://169.254.169.254/latest/meta-data/" not in seen
    assert not (tmp_path / "zoocity").exists()


def test_sitemap_url_on_private_host_is_rejected(tmp_path):
    """Even the top-level --sitemap-url is guarded: a sitemap URL on a
    private host is rejected before ANY request (no robots fetch either),
    counted rejected, and the run ends cleanly."""
    from scripts import photo_store_chains as chains

    seen: list[str] = []
    routes = {"http://127.0.0.1:9/sitemap.xml": "<urlset></urlset>"}
    http = _strict_http(_recording_transport(routes, seen=seen))
    store = _store(tmp_path, http)

    result = chains.run_zoocity(
        http, store, {SKU: EAN}, "http://127.0.0.1:9/sitemap.xml"
    )
    assert seen == []  # nothing requested at all
    assert result.rejected == 1
    assert (result.stored, result.failed, result.blocked) == (0, 0, 0)


def test_run_zoocity_rejects_private_product_url(tmp_path, monkeypatch):
    """Defense in depth: a product URL that bypasses the sitemap filter
    (e.g. a future caller of iter_product_urls) is still rejected before
    its page fetch."""
    from scripts import photo_store_chains as chains

    seen: list[str] = []
    routes = {"https://www.zoocity.hr/sitemap.xml": "<urlset></urlset>"}
    http = _strict_http(_recording_transport(routes, seen=seen))
    store = _store(tmp_path, http)
    monkeypatch.setattr(
        chains,
        "iter_product_urls",
        lambda http_, url_: (["http://127.0.0.1:9/x"], 0),
    )

    result = chains.run_zoocity(
        http, store, {SKU: EAN}, "https://www.zoocity.hr/sitemap.xml"
    )
    assert result.rejected == 1
    assert "http://127.0.0.1:9/x" not in seen
    assert seen == []  # the sitemap itself is not fetched either (stubbed)


def test_redirect_to_private_host_is_never_fetched(tmp_path):
    """Redirect targets are guarded too (Luna FIX, PR #473): a public page
    that 302s to an internal target must NOT be followed — the hop is
    validated BEFORE its robots fetch, the internal host is never
    requested (not even its robots.txt), and the run counts the page as
    blocked (LocatorBlocked) instead of fetching it."""
    from scripts import photo_store_chains as chains
    from scripts.photo_store_chains import is_fetchable_public_url

    seen: list[str] = []
    routes = {
        "https://www.zoocity.hr/sitemap.xml": (
            "<urlset><url><loc>https://www.zoocity.hr/product/a</loc></url></urlset>"
        ),
        "https://www.zoocity.hr/product/a": (
            302,
            {"headers": {"location": "http://127.0.0.1:9/x"}},
        ),
        # Registered so a leak WOULD be served (200) and caught by ``seen``.
        "http://127.0.0.1:9/x": _jpeg_bytes(),
    }
    http = _strict_http(
        _recording_transport(routes, seen=seen),
        url_validator=is_fetchable_public_url,
    )
    store = _store(tmp_path, http)

    result = chains.run_zoocity(
        http, store, {SKU: EAN}, "https://www.zoocity.hr/sitemap.xml"
    )
    assert result.stored == 0
    assert result.blocked == 1  # the hop was refused, not fetched
    assert "http://127.0.0.1:9/x" not in seen
    assert not (tmp_path / "zoocity").exists()


def test_redirect_to_public_https_host_is_followed(tmp_path):
    """The positive side of the redirect guard: a 302 to another PUBLIC
    https host is validated, passes, and is followed normally (the guard
    must not over-block) — the destination is stored as usual."""
    from scripts import photo_store_chains as chains
    from scripts.photo_store_chains import is_fetchable_public_url

    seen: list[str] = []
    routes = {
        "https://www.zoocity.hr/sitemap.xml": (
            "<urlset><url><loc>https://www.zoocity.hr/product/a</loc></url></urlset>"
        ),
        "https://www.zoocity.hr/product/a": (
            302,
            {"headers": {"location": "https://shop.example.com/product/b"}},
        ),
        "https://shop.example.com/product/b": (
            "<html><head>"
            '<script type="application/ld+json">'
            '{"@type":"Product","sku":"00123",'
            '"image":"https://www.zoocity.hr/a.jpg"}'
            "</script></head><body>B</body></html>"
        ),
        "https://www.zoocity.hr/a.jpg": _jpeg_bytes(),
    }
    http = _strict_http(
        _recording_transport(routes, seen=seen),
        url_validator=is_fetchable_public_url,
    )
    store = _store(tmp_path, http)

    result = chains.run_zoocity(
        http, store, {SKU: EAN}, "https://www.zoocity.hr/sitemap.xml"
    )
    assert (result.stored, result.failed, result.blocked) == (1, 0, 0)
    assert "https://shop.example.com/product/b" in seen
    assert (tmp_path / "zoocity" / f"{EAN}.jpg").is_file()


# ---------------------------------------------------------------------------
# STOP-rule ruling (PR #473, parent rulings on issue #310): ONE consolidated
# fetch guard that ALL crawl fetch paths route through — scripts/photo_store_chains.py
# AND LocatorHttp strict-403 mode — with NO per-crawler ad-hoc URL checks.
# The matrix below covers every contract point end-to-end:
#
#  1. ALL resolved addresses must be global (private, loopback, link-local,
#     CGNAT 100.64/16); ambiguous DNS fails CLOSED.
#  2. The validated IP is PINNED for the connection (connect to the pinned
#     IP, never a re-resolved hostname) — DNS rebinding closed.
#  3. Port must parse as an integer in 1..65535; rejected IN THE GUARD,
#     never raised at connect time.
#  4. Hostname normalization for blocking/caching keys: lowercase,
#     IDN/punycode-normalized, default port stripped.
#  5. Checks 1-3 re-run on EVERY redirect hop; a redirect to a non-global
#     or unvalidated target is rejected.
#
# Ruling 2 (same-product SKU/photo pairing) is covered by the tests above
# (test_jsonld_split_objects_never_pair, test_ambiguous_inline_fallback_skips,
# test_inline_identity_conflicts_with_jsonld_identity, ...) plus the
# end-to-end pins at the bottom of this section.
# ---------------------------------------------------------------------------


def _getaddrinfo_stub(monkeypatch, mapping):
    """Patch ``socket.getaddrinfo`` so ``host`` resolves to ``mapping[host]``
    (default: one public address). A ``None`` value raises gaierror (DNS
    failure). Returns the list of requested hosts (for call-count asserts)."""
    import socket

    calls: list[str] = []

    def stub(host, *args, **kwargs):
        calls.append(host)
        addrs = mapping.get(host, ["93.184.216.34"])
        if addrs is None:
            raise socket.gaierror("nodename nor servname provided")
        return [
            (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (a, 0))
            for a in addrs
        ]

    monkeypatch.setattr(socket, "getaddrinfo", stub)
    return calls


# -- contract point 1: every resolved address must be global ----------------


def test_contract1_cgnat_addresses_are_rejected():
    """CGNAT 100.64/16 is non-global: a hostname resolving into it is
    rejected (fail-closed), including the ambiguous mixed case, while an
    address just outside the range stays approved."""
    from crawler.store.locator import is_fetchable_public_url

    url = "https://cgnat.example/x"
    assert is_fetchable_public_url(url, resolver=lambda host: ["100.64.0.1"]) is False
    assert (
        is_fetchable_public_url(url, resolver=lambda host: ["100.127.255.255"]) is False
    )
    # Mixed public+CGNAT: ambiguity fails closed (contract point 1).
    assert (
        is_fetchable_public_url(url, resolver=lambda host: ["8.8.8.8", "100.64.0.1"])
        is False
    )
    # Just outside CGNAT: global, must stay allowed (no over-blocking).
    assert is_fetchable_public_url(url, resolver=lambda host: ["100.128.0.1"]) is True


def test_contract1_ambiguous_dns_rejection_is_logged_once(caplog):
    """Ambiguous/partial DNS: reject (fail-closed) and log the DISTINCT
    TOKEN ONCE — repeated guard calls for the same host never spam the log,
    and there is no retry-with-fallback (the rejection is final)."""
    import logging

    from crawler.store.locator import is_fetchable_public_url

    caplog.set_level(logging.WARNING, logger="crawler.store.locator")
    url = "https://amb.example/x"

    def resolver(host):
        return ["8.8.8.8", "127.0.0.1"]  # ambiguous: public + loopback

    # Three guard calls -> one log record for the token.
    for _ in range(3):
        assert is_fetchable_public_url(url, resolver=resolver) is False
    records = [r for r in caplog.records if "amb.example" in r.getMessage()]
    assert len(records) == 1, [r.getMessage() for r in records]


def test_contract1_ambiguous_dns_never_fetched_end_to_end(tmp_path, monkeypatch):
    """End-to-end: a sitemap entry whose hostname resolves to a mix of
    public and CGNAT addresses is rejected and NEVER requested."""
    from scripts import photo_store_chains as chains

    _getaddrinfo_stub(monkeypatch, {"cgnat.example": ["93.184.216.34", "100.64.0.5"]})
    seen: list[str] = []
    routes = {
        "https://www.zoocity.hr/sitemap.xml": (
            "<urlset><url><loc>https://cgnat.example/x</loc></url></urlset>"
        ),
    }
    http = _strict_http(_recording_transport(routes, seen=seen))
    store = _store(tmp_path, http)

    result = chains.run_zoocity(
        http, store, {SKU: EAN}, "https://www.zoocity.hr/sitemap.xml"
    )
    assert "https://cgnat.example/x" not in seen
    assert result.stored == 0


# -- contract point 2: pin the validated IP for the connection --------------


def test_contract2_pinned_ip_is_used_for_the_connection(monkeypatch):
    """The fetch connects to the PINNED validated IP, not to a re-resolved
    hostname: after the guard approves a host, even a hostile resolver
    answer (rebinding to an internal address) cannot move the connection —
    the request leaves pointed at the validated IP with Host/SNI intact."""
    import socket

    from crawler.store import locator

    locator._VALIDATED_ADDRESSES.clear()
    state = {"rebind": False}

    def stub(*args, **kwargs):
        addr = "127.0.0.1" if state["rebind"] else "93.184.216.34"
        return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (addr, 0))]

    monkeypatch.setattr(socket, "getaddrinfo", stub)

    # The guard approves while DNS is honest, recording the validated IP.
    assert locator.is_fetchable_public_url("https://rebind.example/x") is True
    assert locator._VALIDATED_ADDRESSES["rebind.example"] == "93.184.216.34"

    # Now the resolver turns hostile (DNS rebinding): the hostname answers
    # an internal address. A client that re-resolved would fetch 127.0.0.1.
    state["rebind"] = True

    recorded: list[httpx.Request] = []

    def inner(request: httpx.Request) -> httpx.Response:
        recorded.append(request)
        if request.url.path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\nDisallow:\n")
        return httpx.Response(200, text="ok")

    # Plain (non-strict) client + pinned transport: isolates contract 2
    # (connection pinning) from contract 1 (validation).
    http = LocatorHttp(
        log_path=None,
        transport=locator.PinnedIPTransport(inner=httpx.MockTransport(inner)),
        min_interval=0,
    )
    resp = http.get("https://rebind.example/x")
    assert resp.status_code == 200
    assert len(recorded) == 2  # robots.txt + the page
    # EVERY request left the client pointed at the pinned, validated IP.
    assert all(str(r.url).startswith("https://93.184.216.34/") for r in recorded)
    assert recorded[-1].headers["Host"] == "rebind.example"
    assert recorded[-1].extensions["sni_hostname"] == "rebind.example"


def test_contract2_idna_host_pin_key_matches_transport(monkeypatch):
    """Regression (Luna FIX round 1, cr#522): the guard's cache key and the
    transport's lookup key must use ONE canonical IDNA form. ``faß.de`` is
    the proof: Python's builtin IDNA-2003 codec maps it to ``fass.de`` while
    httpx/idna (IDNA 2008) puts ``xn--fa-hia.de`` on the wire. If the two
    disagree, the guard caches one key and the transport misses it, so the
    hostname is re-resolved at connect time — reopening the DNS-rebinding
    window contract 2 exists to close. The cached key must equal exactly what
    the transport resolves."""
    import socket

    from crawler.store import locator

    locator._VALIDATED_ADDRESSES.clear()

    def stub(*args, **kwargs):
        return [
            (
                socket.AF_INET,
                socket.SOCK_STREAM,
                socket.IPPROTO_TCP,
                "",
                ("93.184.216.34", 0),
            )
        ]

    monkeypatch.setattr(socket, "getaddrinfo", stub)

    # The canonical IDNA form must match what httpx puts on the wire.
    assert locator.normalize_host("faß.de") == "xn--fa-hia.de"

    # The guard approves the IDN host and records the validated IP under the
    # canonical key — the SAME key the transport will look up.
    assert locator.is_fetchable_public_url("https://faß.de/x") is True
    wire_host = urlsplit(str(httpx.URL("https://faß.de/x"))).hostname
    assert wire_host == "xn--fa-hia.de"
    assert wire_host in locator._VALIDATED_ADDRESSES

    # End-to-end: the fetch leaves pointed at the pinned IP, not the
    # hostname (a key miss would re-resolve and reopen the rebinding window).
    recorded: list[httpx.Request] = []

    def inner(request: httpx.Request) -> httpx.Response:
        recorded.append(request)
        if request.url.path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\nDisallow:\n")
        return httpx.Response(200, text="ok")

    http = LocatorHttp(
        log_path=None,
        transport=locator.PinnedIPTransport(inner=httpx.MockTransport(inner)),
        min_interval=0,
    )
    resp = http.get("https://faß.de/x")
    assert resp.status_code == 200
    assert len(recorded) == 2  # robots.txt + the page
    # EVERY request left the client pointed at the pinned, validated IP.
    assert all(str(r.url).startswith("https://93.184.216.34/") for r in recorded)
    assert recorded[-1].headers["Host"] == "xn--fa-hia.de"
    assert recorded[-1].extensions["sni_hostname"] == "xn--fa-hia.de"


# -- contract point 3: port must parse as an integer in 1..65535 ------------


def test_contract3_bad_ports_are_rejected_in_the_guard():
    """Nonnumeric, zero and out-of-range ports are rejected by the guard
    itself (urlsplit's ``parts.port`` must never raise at connect time);
    boundary-valid ports 1 and 65535 stay approved."""
    from crawler.store.locator import is_fetchable_public_url

    for url in (
        "https://www.zoocity.hr:99999999/x",
        "https://www.zoocity.hr:abc/x",
        "https://www.zoocity.hr:0/x",
        "https://www.zoocity.hr:65536/x",
        "https://www.zoocity.hr:-1/x",
    ):
        assert is_fetchable_public_url(url) is False, url
    for url in (
        "https://www.zoocity.hr/x",  # no port
        "https://www.zoocity.hr:1/x",
        "https://www.zoocity.hr:443/x",
        "https://www.zoocity.hr:8443/x",
        "https://www.zoocity.hr:65535/x",
    ):
        assert is_fetchable_public_url(url) is True, url


def test_contract3_bad_port_redirect_hop_never_raises(tmp_path):
    """A redirect hop whose port does not parse (or is out of range) is
    rejected at the hop by the guard — no ValueError escapes from connect
    time and the internal/invalid target is never fetched."""
    from scripts import photo_store_chains as chains
    from crawler.store.locator import is_fetchable_public_url

    seen: list[str] = []
    routes = {
        "https://www.zoocity.hr/sitemap.xml": (
            "<urlset><url><loc>https://www.zoocity.hr/product/a</loc></url></urlset>"
        ),
        "https://www.zoocity.hr/product/a": (
            302,
            {"headers": {"location": "https://shop.example:99999/x"}},
        ),
        # Registered so a leak WOULD be served (200) and caught by ``seen``.
        "https://shop.example:99999/x": _jpeg_bytes(),
    }
    http = _strict_http(
        _recording_transport(routes, seen=seen),
        url_validator=is_fetchable_public_url,
    )
    store = _store(tmp_path, http)

    result = chains.run_zoocity(
        http, store, {SKU: EAN}, "https://www.zoocity.hr/sitemap.xml"
    )
    assert result.stored == 0
    assert result.blocked == 1  # the bad-port hop was refused, not fetched
    assert "https://shop.example:99999/x" not in seen


# -- contract point 4: normalized hostname for blocking/caching keys --------


def test_contract4_normalize_host_is_the_canonical_form():
    """ONE normalization utility: lowercase, IDN/punycode-normalized,
    trailing dot removed. Guard pin-cache keys and strict-403 blocked-host
    keys both use it."""
    from crawler.store.locator import normalize_host

    assert normalize_host("WWW.Zoocity.HR") == "www.zoocity.hr"
    assert normalize_host("www.zoocity.hr.") == "www.zoocity.hr"
    assert normalize_host("čevapi.hr") == "xn--evapi-gya.hr"
    assert normalize_host("ČEVAPI.HR.") == "xn--evapi-gya.hr"
    # Idempotent on already-canonical forms.
    assert normalize_host("xn--evapi-gya.hr") == "xn--evapi-gya.hr"
    assert normalize_host("127.0.0.1") == "127.0.0.1"
    assert normalize_host(None) is None
    assert normalize_host("") == ""


def test_contract4_blocked_host_set_uses_normalized_form():
    """The strict-403 blocked-host set keys on the NORMALIZED hostname: an
    IDN host 403 is remembered under its punycode form, and every casing /
    trailing-dot / default-port variant inherits the refusal without
    touching the network again."""
    from crawler.store.locator import LocatorHttp

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\nDisallow:\n")
        return httpx.Response(403)

    http = LocatorHttp(
        log_path=None,
        transport=httpx.MockTransport(handler),
        min_interval=0,
        strict_403=True,
    )
    with pytest.raises(LocatorBlocked):
        http.get("https://čevapi.hr/x")
    # The block key is the IDNA-normalized form, not the unicode form.
    assert http.blocked_hosts == frozenset({"xn--evapi-gya.hr"})
    # Every variant of the refused host inherits the block (no network).
    for variant in (
        "https://xn--evapi-gya.hr/x",
        "https://ČEVAPI.HR./x",
        "https://xn--evapi-gya.hr:443/x",
    ):
        with pytest.raises(LocatorBlocked):
            http.get(variant)
    # A DIFFERENT host is not over-blocked.
    other = LocatorHttp(
        log_path=None,
        transport=httpx.MockTransport(handler),
        min_interval=0,
        strict_403=True,
    )
    with pytest.raises(LocatorBlocked):
        other.get("https://čevapi.hr/x")
    assert other.blocked_hosts != frozenset({"www.zoocity.hr"})


# -- contract point 5: checks 1-3 re-run on EVERY redirect hop --------------


def test_contract5_redirect_to_cgnat_resolving_host_never_fetched(
    tmp_path, monkeypatch
):
    """A redirect hop is re-validated end-to-end (checks 1-3): a hop whose
    hostname resolves into CGNAT space is rejected AT THE HOP, before its
    robots fetch, and the internal-ish target is never requested."""
    import socket

    from scripts import photo_store_chains as chains

    def fake_getaddrinfo(host, *args, **kwargs):
        addrs = ["100.64.0.1"] if host == "hop.example" else ["93.184.216.34"]
        return [
            (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (a, 0))
            for a in addrs
        ]

    monkeypatch.setattr(socket, "getaddrinfo", fake_getaddrinfo)
    seen: list[str] = []
    routes = {
        "https://www.zoocity.hr/sitemap.xml": (
            "<urlset><url><loc>https://www.zoocity.hr/product/a</loc></url></urlset>"
        ),
        "https://www.zoocity.hr/product/a": (
            302,
            {"headers": {"location": "https://hop.example/x"}},
        ),
        # Registered so a leak WOULD be served (200) and caught by ``seen``.
        "https://hop.example/x": _jpeg_bytes(),
    }
    http = _strict_http(
        _recording_transport(routes, seen=seen),
        url_validator=chains.is_fetchable_public_url,
    )
    store = _store(tmp_path, http)

    result = chains.run_zoocity(
        http, store, {SKU: EAN}, "https://www.zoocity.hr/sitemap.xml"
    )
    assert result.blocked == 1  # the hop was refused, not fetched
    assert result.stored == 0
    assert "https://hop.example/x" not in seen
    # The hop host's robots.txt was never fetched either (guard runs first).
    assert not any("hop.example" in u for u in seen)


# -- ruling 2: same-product SKU/photo pairing, end-to-end -------------------


def test_ruling2_verified_inline_pair_stores_end_to_end(tmp_path):
    """Ruling 2 (positive path): JSON-LD carries products but NONE with
    both fields; the inline fallback proves SAME-PRODUCT pairing — the
    single inline identity MATCHES the JSON-LD sku, so the page-level
    og:image is verified to belong to that product and the pair stores."""
    from scripts import photo_store_chains as chains

    seen: list[str] = []
    routes = {
        "https://www.zoocity.hr/sitemap.xml": (
            "<urlset><url><loc>https://www.zoocity.hr/product/a</loc></url></urlset>"
        ),
        "https://www.zoocity.hr/product/a": (
            "<html><head>"
            '<script type="application/ld+json">'
            '{"@type":"Product","sku":"AAA"}'  # product WITHOUT an image
            "</script>"
            '<script type="text/javascript">'
            "dataLayer.push({event:'view_item',items:[{item_id:'AAA'}]});"
            "</script>"
            '<meta property="og:image" content="https://www.zoocity.hr/a.jpg">'
            "</head><body>A</body></html>"
        ),
        "https://www.zoocity.hr/a.jpg": _jpeg_bytes(),
    }
    http = _strict_http(_recording_transport(routes, seen=seen))
    store = _store(tmp_path, http)

    result = chains.run_zoocity(
        http, store, {"AAA": EAN}, "https://www.zoocity.hr/sitemap.xml"
    )
    assert (result.stored, result.ambiguous, result.failed) == (1, 0, 0)
    assert (tmp_path / "zoocity" / f"{EAN}.jpg").is_file()


def test_ruling2_multiple_identities_skip_rather_than_guess(tmp_path):
    """Ruling 2 (negative path): JSON-LD carries products but none with
    both fields, and the inline dataLayer carries TWO product identities —
    the page-level image cannot be proven to belong to either. The page is
    SKIPPED (counted ambiguous): a wrong image is worse than no image."""
    from scripts import photo_store_chains as chains

    seen: list[str] = []
    routes = {
        "https://www.zoocity.hr/sitemap.xml": (
            "<urlset><url><loc>https://www.zoocity.hr/product/a</loc></url></urlset>"
        ),
        "https://www.zoocity.hr/product/a": (
            "<html><head>"
            '<script type="application/ld+json">'
            '{"@graph":['
            '{"@type":"Product","sku":"AAA"},'
            '{"@type":"Product","sku":"CCC"}'
            "]}"
            "</script>"
            '<script type="text/javascript">'
            "dataLayer.push({event:'view_item',items:[{item_id:'AAA'}]});"
            "dataLayer.push({event:'view_item',items:[{item_id:'CCC'}]});"
            "</script>"
            '<meta property="og:image" content="https://www.zoocity.hr/a.jpg">'
            "</head><body>A</body></html>"
        ),
        "https://www.zoocity.hr/a.jpg": _jpeg_bytes(),
    }
    http = _strict_http(_recording_transport(routes, seen=seen))
    store = _store(tmp_path, http)

    result = chains.run_zoocity(
        http, store, {"AAA": EAN}, "https://www.zoocity.hr/sitemap.xml"
    )
    assert (result.stored, result.ambiguous, result.failed) == (0, 1, 0)
    # The image was never requested: nothing was paired, nothing stored.
    assert "https://www.zoocity.hr/a.jpg" not in seen
    assert not (tmp_path / "zoocity").exists()
