"""Tests for the Tommy product-photo crawler (issue #308, epic #306).

The contract test is ``test_three_pages_store_only_valid_tommy_photo``:
three saved fixture pages (JSON-LD present, missing, malformed) crawled
through a mocked sitemap + robots + image transport, asserting the exact
run counters and exactly one staging upsert.

Edge cases the reviewer checks (issue #308):

* reject 4006381333932 / all-zero / restricted codes BEFORE downloading
  -> test_bad_check_digit_rejected_before_download,
     test_all_zero_and_restricted_rejected_before_download
* JSON-LD arrays, @graph, image lists, ImageObject.url; never combine
  different products -> test_graph_array_and_image_object_urls_are_parsed,
     test_never_combine_different_products
* malformed scripts must not hide subsequent valid scripts
  -> test_malformed_script_does_not_hide_valid_script
* robots denial, corrupt images and failed writes never count as stored
  -> test_robots_denial_never_counts_as_stored,
     test_corrupt_image_never_counts_as_stored,
     test_failed_write_never_counts_as_stored
* resume without duplicate rows or repeated successful downloads
  -> test_resume_without_duplicate_rows_or_redownload
* the coverage gate (nonzero pages, stored/pages >= 0.80)
  -> test_coverage_gate

No test touches the live network (httpx.MockTransport) or the repository
working tree (tmp_path roots with allow_tmp_root=True).
"""

from __future__ import annotations

import io
import json
from pathlib import Path

import httpx
from PIL import Image

from crawler.store.locator import LocatorHttp
from crawler.store.photo_store import PhotoStore

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "tommy_photos"

VALID_EAN = "4006381333931"
SECOND_EAN = "4010381333938"  # another valid, different GTIN-13
BAD_CHECK_DIGIT_EAN = "4006381333932"  # same prefix, wrong GS1 check digit
ALL_ZERO_EAN = "0000000000000"
RESTRICTED_EAN = "0212345678909"  # GS1 RCN prefix 02, valid check digit
CHAIN_LICENCE = "proprietary (chain website; display only)"

SITEMAP_INDEX_URL = "https://www.tommy.hr/sitemap.xml"
SITEMAP_CHILD_URL = "https://www.tommy.hr/sitemap-0.xml"
PAGE_A = "https://www.tommy.hr/proizvodi/a"
PAGE_B = "https://www.tommy.hr/proizvodi/b"
PAGE_C = "https://www.tommy.hr/proizvodi/c"
IMAGE_URL = "https://www.tommy.hr/a.jpg"
OTHER_IMAGE_URL = "https://www.tommy.hr/other.jpg"
BLOCKED_IMAGE_URL = "https://cdn.example/img.jpg"

SITEMAP_INDEX_XML = (
    '<?xml version="1.0" encoding="UTF-8"?>\n'
    '<sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
    f"  <sitemap><loc>{SITEMAP_CHILD_URL}</loc></sitemap>\n"
    "</sitemapindex>\n"
)


def _urlset_xml(urls: list[str]) -> str:
    body = "".join(f"  <url><loc>{u}</loc></url>\n" for u in urls if u)
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
        f"{body}</urlset>\n"
    )


def _jpeg_bytes(width: int = 80, height: int = 60) -> bytes:
    """Runtime-generated valid JPEG bytes (never a committed fixture)."""
    buf = io.BytesIO()
    Image.new("RGB", (width, height), (30, 30, 200)).save(buf, format="JPEG")
    return buf.getvalue()


class _RecordingIndex:
    """Recording stand-in for the staging database write.

    ``upserts`` records every (ean, source, source_url, licence) tuple the
    crawl tried to index, in call order; ``rows`` is the set of primary
    keys, so a second run over the same data must not grow it (the real
    PHOTO_UPSERT_SQL is an ON CONFLICT upsert on (ean, source)).
    """

    def __init__(self, fail: bool = False):
        self.upserts: list[tuple[str, str, str, str]] = []
        self.rows: set[tuple[str, str]] = set()
        self.fail = fail

    def __call__(self, records) -> int:
        if self.fail:
            raise RuntimeError("staging write failed")
        for rec in records:
            self.upserts.append((rec.ean, rec.source, rec.source_url, rec.licence))
            self.rows.add((rec.ean, rec.source))
        return len(records)


def _make_handler(
    pages: dict[str, str],
    images: dict[str, bytes],
    *,
    image_requests: list[str] | None = None,
):
    """MockTransport handler serving robots, the sitemap index/child, the
    given product pages and the given images. Anything unlisted 404s.

    robots.txt is allow-all on www.tommy.hr and Disallow-all on every
    other host (used for the denial test). Image requests are appended to
    ``image_requests`` when given, so tests can prove no download ran.
    """

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        path = request.url.path
        host = request.url.host
        if path == "/robots.txt":
            if host == "www.tommy.hr":
                return httpx.Response(200, text="User-agent: *\nDisallow:\n")
            return httpx.Response(200, text="User-agent: *\nDisallow: /\n")
        if url == SITEMAP_INDEX_URL:
            return httpx.Response(200, text=SITEMAP_INDEX_XML)
        if url == SITEMAP_CHILD_URL:
            return httpx.Response(200, text=_urlset_xml(list(pages)))
        if url in pages:
            return httpx.Response(200, text=pages[url])
        if url in images:
            if image_requests is not None:
                image_requests.append(url)
            return httpx.Response(200, content=images[url])
        return httpx.Response(404, text="not found")

    return handler


def _http(
    pages: dict[str, str],
    images: dict[str, bytes] | None = None,
    *,
    image_requests: list[str] | None = None,
) -> LocatorHttp:
    return LocatorHttp(
        log_path=None,
        transport=httpx.MockTransport(
            _make_handler(pages, images or {}, image_requests=image_requests)
        ),
        min_interval=0,
    )


def _store(tmp_path: Path, http: LocatorHttp, name: str = "photos") -> PhotoStore:
    return PhotoStore(root=tmp_path / name, http=http, allow_tmp_root=True)


def _fixture(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


def _page_with_jsonld(payload: str) -> str:
    return (
        "<!DOCTYPE html>\n<html>\n<head>\n"
        f'<script type="application/ld+json">\n{payload}\n</script>\n'
        "</head>\n<body></body>\n</html>\n"
    )


# ---------------------------------------------------------------------------
# The contract test (issue #308 AC1): three fixture pages, exact counters.
# ---------------------------------------------------------------------------


def test_three_pages_store_only_valid_tommy_photo(tmp_path):
    """present/missing/malformed fixture pages through a mocked sitemap:
    pages=3, with_gtin=1, with_image=1, stored=1, and exactly one upsert
    with the valid EAN, source tommy, the supplied image URL and the
    chain licence."""
    from scripts import tommy_photos

    http = _http(
        {
            PAGE_A: _fixture("present.html"),
            PAGE_B: _fixture("missing.html"),
            PAGE_C: _fixture("malformed.html"),
        },
        images={IMAGE_URL: _jpeg_bytes()},
    )
    store = _store(tmp_path, http)
    index = _RecordingIndex()
    pages = tommy_photos.discover_pages(http)
    counters = tommy_photos.crawl(http, store, pages, index=index)

    assert counters.pages == 3
    assert counters.with_gtin == 1
    assert counters.with_image == 1
    assert counters.stored == 1
    assert index.upserts == [(VALID_EAN, "tommy", IMAGE_URL, CHAIN_LICENCE)]


# ---------------------------------------------------------------------------
# EAN rejection BEFORE downloading (issue #308 edge case 1).
# ---------------------------------------------------------------------------


def test_bad_check_digit_rejected_before_download(tmp_path):
    """4006381333932 has a valid shape but a wrong GS1 check digit: the
    page must not trigger an image download and nothing is stored."""
    from scripts import tommy_photos

    page = _page_with_jsonld(
        f'{{"@type":"Product","gtin13":"{BAD_CHECK_DIGIT_EAN}","image":"{IMAGE_URL}"}}'
    )
    image_requests: list[str] = []
    http = _http(
        {PAGE_A: page}, images={IMAGE_URL: _jpeg_bytes()}, image_requests=image_requests
    )
    store = _store(tmp_path, http)
    index = _RecordingIndex()
    counters = tommy_photos.crawl(http, store, [PAGE_A], index=index)
    assert counters.pages == 1
    assert counters.with_gtin == 1  # a GTIN was published, just not valid
    assert counters.stored == 0
    assert index.upserts == []
    assert image_requests == []  # rejected before any download
    assert not (tmp_path / "photos" / "tommy").exists()


def test_all_zero_and_restricted_rejected_before_download(tmp_path):
    """All-zero sample slots and GS1 restricted-circulation codes are
    rejected before any download (issue #35 policy, #308 edge case 1)."""
    from scripts import tommy_photos

    pages = {
        PAGE_A: _page_with_jsonld(
            f'{{"@type":"Product","gtin13":"{ALL_ZERO_EAN}","image":"{IMAGE_URL}"}}'
        ),
        PAGE_B: _page_with_jsonld(
            f'{{"@type":"Product","gtin13":"{RESTRICTED_EAN}","image":"{IMAGE_URL}"}}'
        ),
    }
    image_requests: list[str] = []
    http = _http(
        pages, images={IMAGE_URL: _jpeg_bytes()}, image_requests=image_requests
    )
    store = _store(tmp_path, http)
    index = _RecordingIndex()
    counters = tommy_photos.crawl(http, store, [PAGE_A, PAGE_B], index=index)
    assert counters.pages == 2
    assert counters.with_gtin == 2
    assert counters.stored == 0
    assert index.upserts == []
    assert image_requests == []
    assert not (tmp_path / "photos" / "tommy").exists()


# ---------------------------------------------------------------------------
# JSON-LD shapes (issue #308 edge case 2): arrays, @graph, image lists,
# ImageObject.url — and never combining different products.
# ---------------------------------------------------------------------------


def test_graph_array_and_image_object_urls_are_parsed(tmp_path):
    """@graph + array @type + image as a list of ImageObject dicts: the
    usable image URL of the SAME product is stored."""
    from scripts import tommy_photos

    payload = (
        '{"@graph":[{"@type":["Product"],'
        f'"gtin13":"{VALID_EAN}",'
        f'"image":[{{"@type":"ImageObject","url":"{IMAGE_URL}"}}]}}]}}'
    )
    http = _http(
        {PAGE_A: _page_with_jsonld(payload)},
        images={IMAGE_URL: _jpeg_bytes()},
    )
    store = _store(tmp_path, http)
    index = _RecordingIndex()
    counters = tommy_photos.crawl(http, store, [PAGE_A], index=index)
    assert counters.stored == 1
    assert index.upserts == [(VALID_EAN, "tommy", IMAGE_URL, CHAIN_LICENCE)]


def test_never_combine_different_products(tmp_path):
    """Two Product nodes with DIFFERENT EANs and images: the stored pair
    must come from ONE product — the first complete one — never product
    1's EAN with product 2's image."""
    from scripts import tommy_photos

    # Product 1: EAN 4006381333931 with other.jpg. Product 2: a different
    # EAN with a.jpg. Neither may borrow the other's fields; the first
    # COMPLETE product (both fields) wins.
    payload = (
        "["
        f'{{"@type":"Product","gtin13":"{VALID_EAN}","image":'
        f'"{OTHER_IMAGE_URL}"}},'
        f'{{"@type":"Product","gtin13":"{SECOND_EAN}","image":"{IMAGE_URL}"}}'
        "]"
    )
    http = _http(
        {PAGE_A: _page_with_jsonld(payload)},
        images={IMAGE_URL: _jpeg_bytes(), OTHER_IMAGE_URL: _jpeg_bytes(60, 40)},
    )
    store = _store(tmp_path, http)
    index = _RecordingIndex()
    counters = tommy_photos.crawl(http, store, [PAGE_A], index=index)
    # Both products are valid; the first COMPLETE one (EAN + image from
    # the same node) is stored — never product 1's EAN with product 2's
    # image.
    assert counters.stored == 1
    assert index.upserts == [
        (VALID_EAN, "tommy", OTHER_IMAGE_URL, CHAIN_LICENCE),
    ]


def test_split_fields_are_never_combined_across_nodes():
    """Unit-level guard for the no-combine rule: when NO node is
    complete (one node has only a GTIN, another only an image), the
    returned pair must be ONE node's own fields — never the first
    node's GTIN paired with the second node's image."""
    from scripts import tommy_photos

    html = _page_with_jsonld(
        "["
        f'{{"@type":"Product","gtin13":"{VALID_EAN}"}},'
        f'{{"@type":"Product","image":"{IMAGE_URL}"}}'
        "]"
    )
    gtin, image = tommy_photos.parse_product(html, base_url=PAGE_A)
    # The first node with ANY field is the GTIN-only node; its own fields
    # are returned (image None), NOT the second node's image.
    assert gtin == VALID_EAN
    assert image is None


# ---------------------------------------------------------------------------
# Malformed scripts (issue #308 edge case 3).
# ---------------------------------------------------------------------------


def test_malformed_script_does_not_hide_valid_script(tmp_path):
    """A broken JSON-LD block must not hide a later VALID one on the
    same page."""
    from scripts import tommy_photos

    page = (
        "<!DOCTYPE html>\n<html>\n<head>\n"
        '<script type="application/ld+json">\n{broken\n</script>\n'
        '<script type="application/ld+json">\n'
        f'{{"@type":"Product","gtin13":"{VALID_EAN}","image":"{IMAGE_URL}"}}\n'
        "</script>\n</head>\n<body></body>\n</html>\n"
    )
    http = _http({PAGE_A: page}, images={IMAGE_URL: _jpeg_bytes()})
    store = _store(tmp_path, http)
    index = _RecordingIndex()
    counters = tommy_photos.crawl(http, store, [PAGE_A], index=index)
    assert counters.stored == 1
    assert index.upserts == [(VALID_EAN, "tommy", IMAGE_URL, CHAIN_LICENCE)]


# ---------------------------------------------------------------------------
# Never count as stored (issue #308 edge case 4).
# ---------------------------------------------------------------------------


def test_robots_denial_never_counts_as_stored(tmp_path):
    """A page whose image host refuses robots.txt (fail-closed LocatorHttp)
    counts as a fetched page but never as stored."""
    from scripts import tommy_photos

    page = _page_with_jsonld(
        f'{{"@type":"Product","gtin13":"{VALID_EAN}","image":"{BLOCKED_IMAGE_URL}"}}'
    )
    # The image host serves robots.txt "Disallow: /" (the _http helper's
    # default for non-www.tommy.hr hosts), so the download is blocked.
    http = _http({PAGE_A: page}, images={BLOCKED_IMAGE_URL: _jpeg_bytes()})
    store = _store(tmp_path, http)
    index = _RecordingIndex()
    counters = tommy_photos.crawl(http, store, [PAGE_A], index=index)
    assert counters.pages == 1
    assert counters.stored == 0
    assert counters.store_errors == 1
    assert index.upserts == []


def test_corrupt_image_never_counts_as_stored(tmp_path):
    """Unparsable image bytes raise PhotoStoreError: page fetched, photo
    not stored, no upsert."""
    from scripts import tommy_photos

    page = _page_with_jsonld(
        f'{{"@type":"Product","gtin13":"{VALID_EAN}","image":"{IMAGE_URL}"}}'
    )
    http = _http({PAGE_A: page}, images={IMAGE_URL: b"not an image at all"})
    store = _store(tmp_path, http)
    index = _RecordingIndex()
    counters = tommy_photos.crawl(http, store, [PAGE_A], index=index)
    assert counters.pages == 1
    assert counters.stored == 0
    assert counters.store_errors == 1
    assert index.upserts == []


def test_failed_write_never_counts_as_stored(tmp_path):
    """A staging write that raises leaves stored=0: the photo is on disk
    but not indexed, so it must not count (issue #308 decision 2)."""
    from scripts import tommy_photos

    page = _page_with_jsonld(
        f'{{"@type":"Product","gtin13":"{VALID_EAN}","image":"{IMAGE_URL}"}}'
    )
    http = _http({PAGE_A: page}, images={IMAGE_URL: _jpeg_bytes()})
    store = _store(tmp_path, http)
    index = _RecordingIndex(fail=True)
    counters = tommy_photos.crawl(http, store, [PAGE_A], index=index)
    assert counters.pages == 1
    assert counters.stored == 0
    assert counters.index_errors == 1


# ---------------------------------------------------------------------------
# Resume (issue #308 edge case 5).
# ---------------------------------------------------------------------------


def test_resume_without_duplicate_rows_or_redownload(tmp_path):
    """A second run over the same store must not re-download the photo
    (verified cache hit) and must not grow the indexed rows (the upsert
    is idempotent on (ean, source))."""
    from scripts import tommy_photos

    page = _page_with_jsonld(
        f'{{"@type":"Product","gtin13":"{VALID_EAN}","image":"{IMAGE_URL}"}}'
    )
    image_requests: list[str] = []
    http = _http(
        {PAGE_A: page},
        images={IMAGE_URL: _jpeg_bytes()},
        image_requests=image_requests,
    )
    store = _store(tmp_path, http)

    index1 = _RecordingIndex()
    counters1 = tommy_photos.crawl(http, store, [PAGE_A], index=index1)
    assert counters1.stored == 1
    assert image_requests == [IMAGE_URL]  # first run downloaded once

    # Second run: same store, fresh index stub. The photo is a verified
    # cache hit (no download), and the upsert rewrites the same row.
    index2 = _RecordingIndex()
    counters2 = tommy_photos.crawl(http, store, [PAGE_A], index=index2)
    assert counters2.stored == 1
    assert image_requests == [IMAGE_URL]  # no repeated download
    assert len(index2.rows) == 1  # no duplicate rows across runs
    assert index2.upserts == index1.upserts


# ---------------------------------------------------------------------------
# Coverage gate (issue #308 decision 2 / AC3).
# ---------------------------------------------------------------------------


def test_coverage_gate():
    """The gate is stored/eligible >= 0.80 with a nonzero eligible count
    (Luna fix round 4 finding 2 renamed the denominator: eligible pages
    only, not every fetched page)."""
    from scripts import tommy_photos

    assert tommy_photos.meets_coverage_gate(eligible=10, stored=8) is True
    assert tommy_photos.meets_coverage_gate(eligible=10, stored=7) is False
    assert tommy_photos.meets_coverage_gate(eligible=0, stored=0) is False
    assert tommy_photos.meets_coverage_gate(eligible=3, stored=1) is False


# ---------------------------------------------------------------------------
# Sitemap discovery (issue #308 decision 1).
# ---------------------------------------------------------------------------


def test_discover_pages_follows_index_and_dedupes():
    """discover_pages follows sitemap.xml -> sitemap-0.xml and returns
    deduplicated URLs in document order."""
    from scripts import tommy_photos

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\nDisallow:\n")
        if str(request.url) == SITEMAP_INDEX_URL:
            return httpx.Response(200, text=SITEMAP_INDEX_XML)
        if str(request.url) == SITEMAP_CHILD_URL:
            return httpx.Response(
                200, text=_urlset_xml([PAGE_A, PAGE_B, PAGE_A, PAGE_C, ""])
            )
        return httpx.Response(404, text="not found")

    http = LocatorHttp(
        log_path=None, transport=httpx.MockTransport(handler), min_interval=0
    )
    pages = tommy_photos.discover_pages(http)
    assert pages == [PAGE_A, PAGE_B, PAGE_C]


def test_discover_pages_recurses_nested_index_and_skips_html_children():
    """The live index nests a second sitemap index whose children
    currently serve HTML: discovery must recurse into real nested
    indexes and SKIP non-XML children instead of failing the run."""
    from scripts import tommy_photos

    nested_url = "https://www.tommy.hr/server-sitemap.xml"
    html_child_url = "https://www.tommy.hr/server-sitemap-products-hr-HR.xml"
    index_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
        f"  <sitemap><loc>{SITEMAP_CHILD_URL}</loc></sitemap>\n"
        f"  <sitemap><loc>{nested_url}</loc></sitemap>\n"
        "</sitemapindex>\n"
    )
    nested_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
        f"  <sitemap><loc>{html_child_url}</loc></sitemap>\n"
        "</sitemapindex>\n"
    )

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        path = request.url.path
        if path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\nDisallow:\n")
        if url == SITEMAP_INDEX_URL:
            return httpx.Response(200, text=index_xml)
        if url == SITEMAP_CHILD_URL:
            return httpx.Response(200, text=_urlset_xml([PAGE_A]))
        if url == nested_url:
            return httpx.Response(200, text=nested_xml)
        if url == html_child_url:
            # The live site serves an HTML page here, not XML.
            return httpx.Response(200, text="<!DOCTYPE html><html></html>")
        return httpx.Response(404, text="not found")

    http = LocatorHttp(
        log_path=None, transport=httpx.MockTransport(handler), min_interval=0
    )
    pages = tommy_photos.discover_pages(http)
    assert pages == [PAGE_A]


def test_discover_pages_filters_to_hr_product_urls():
    """The sitemap index also lists static pages, news and locale product
    pages. Discovery keeps ONLY the hr product pages (/proizvodi/...):
    static/news pages never carry a Product JSON-LD and locale pages are
    the same products under a language prefix (documented adaptation)."""
    from scripts import tommy_photos

    static_url = "https://www.tommy.hr/akcije"
    news_url = "https://www.tommy.hr/novosti/neka-novost"
    locale_url = "https://www.tommy.hr/en-GB/proizvodi/some-product"

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if request.url.path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\nDisallow:\n")
        if url == SITEMAP_INDEX_URL:
            return httpx.Response(200, text=SITEMAP_INDEX_XML)
        if url == SITEMAP_CHILD_URL:
            return httpx.Response(
                200,
                text=_urlset_xml([PAGE_A, static_url, news_url, locale_url, PAGE_A]),
            )
        return httpx.Response(404, text="not found")

    http = LocatorHttp(
        log_path=None, transport=httpx.MockTransport(handler), min_interval=0
    )
    pages = tommy_photos.discover_pages(http)
    # Only the hr product page survives; static/news/locale are dropped
    # and the duplicate PAGE_A is deduplicated.
    assert pages == [PAGE_A]


# ---------------------------------------------------------------------------
# Luna review regressions (PR #484 fix round, findings 1 & 2).
# ---------------------------------------------------------------------------


def test_off_host_sitemap_entries_are_skipped():
    """Luna finding 1: a sitemap entry may name ANY URL. Discovery must
    fetch only ``https://www.tommy.hr/...`` — an entry on a sibling host
    or over plain HTTP (which could reach internal services) is skipped,
    and no request is ever made to it."""
    from scripts import tommy_photos

    # Product-path URLs on other hosts / plain HTTP: only the HOST check
    # (not the path check) can drop these, so they isolate finding 1.
    other_host_url = "https://other-host/proizvodi/b"
    plain_http_url = "http://internal.example/proizvodi/c"
    requested: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        requested.append(url)
        if request.url.path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\nDisallow:\n")
        if url == SITEMAP_INDEX_URL:
            return httpx.Response(200, text=SITEMAP_INDEX_XML)
        if url == SITEMAP_CHILD_URL:
            return httpx.Response(
                200,
                text=_urlset_xml([PAGE_A, other_host_url, plain_http_url]),
            )
        return httpx.Response(404, text="not found")

    http = LocatorHttp(
        log_path=None, transport=httpx.MockTransport(handler), min_interval=0
    )
    pages = tommy_photos.discover_pages(http)
    # Only the Tommy-host product URL survives.
    assert pages == [PAGE_A]
    # And the crawler never requested an off-host or plain-HTTP URL.
    assert all("other-host" not in u for u in requested)
    assert all("internal.example" not in u for u in requested)
    assert all(u.startswith("https://") for u in requested)


def test_off_host_nested_sitemap_child_is_not_fetched():
    """Luna finding 1 (nested case): a sitemap INDEX child on another host
    or plain HTTP is skipped before it is ever fetched."""
    from scripts import tommy_photos

    off_host_child = "https://other-host/sitemap.xml"
    plain_http_child = "http://internal.example/sitemap.xml"
    requested: list[str] = []

    index_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
        f"  <sitemap><loc>{SITEMAP_CHILD_URL}</loc></sitemap>\n"
        f"  <sitemap><loc>{off_host_child}</loc></sitemap>\n"
        f"  <sitemap><loc>{plain_http_child}</loc></sitemap>\n"
        "</sitemapindex>\n"
    )

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        requested.append(url)
        if request.url.path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\nDisallow:\n")
        if url == SITEMAP_INDEX_URL:
            return httpx.Response(200, text=index_xml)
        if url == SITEMAP_CHILD_URL:
            return httpx.Response(200, text=_urlset_xml([PAGE_A]))
        return httpx.Response(404, text="not found")

    http = LocatorHttp(
        log_path=None, transport=httpx.MockTransport(handler), min_interval=0
    )
    pages = tommy_photos.discover_pages(http)
    assert pages == [PAGE_A]
    # The off-host / plain-HTTP children were never fetched.
    assert off_host_child not in requested
    assert plain_http_child not in requested


def test_sku_alone_does_not_attach_photo(tmp_path):
    """Luna finding 2: ``sku`` is not a GTIN field. A page whose only
    identifier is ``sku`` gets NO photo when no trusted register is
    available — even when the sku value happens to be a valid EAN —
    because a numeric internal SKU can coincidentally pass the check
    digit and attach a photo to the wrong EAN. A sku becomes an EAN
    only through the corroborated-register gate (fix round 2), which
    this test leaves empty (the default)."""
    from scripts import tommy_photos

    # sku carries a VALID EAN value; if sku were accepted without
    # corroboration this would store a photo, so the test guards the
    # regression.
    image_requests: list[str] = []
    payload = f'{{"@type":"Product","sku":"{VALID_EAN}","image":"{IMAGE_URL}"}}'
    http = _http(
        {PAGE_A: _page_with_jsonld(payload)},
        images={IMAGE_URL: _jpeg_bytes()},
        image_requests=image_requests,
    )
    store = _store(tmp_path, http)
    index = _RecordingIndex()
    counters = tommy_photos.crawl(http, store, [PAGE_A], index=index)
    # No GTIN field and no register -> no photo, no download, no row.
    assert counters.pages == 1
    assert counters.with_gtin == 0
    assert counters.with_image == 1
    assert counters.sku_resolved == 0
    assert counters.stored == 0
    assert image_requests == []
    assert index.upserts == []


# ---------------------------------------------------------------------------
# Luna fix round 2 (PR #484): SKU->EAN resolution against Tommy's own
# barcode register (the price-list CSVs at spiza.tommy.hr).
# ---------------------------------------------------------------------------


def test_sku_resolves_against_trusted_source_stores_photo(tmp_path):
    """A page whose only identifier is ``sku`` DOES store a photo when
    the sku is corroborated by Tommy's own barcode register AND passes
    ``canonical_ean``: the photo is stored under the resolved EAN with
    the usual licence, and the image is downloaded once."""
    from scripts import tommy_photos

    image_requests: list[str] = []
    payload = f'{{"@type":"Product","sku":"{VALID_EAN}","image":"{IMAGE_URL}"}}'
    http = _http(
        {PAGE_A: _page_with_jsonld(payload)},
        images={IMAGE_URL: _jpeg_bytes()},
        image_requests=image_requests,
    )
    store = _store(tmp_path, http)
    index = _RecordingIndex()
    counters = tommy_photos.crawl(
        http, store, [PAGE_A], index=index, trusted_barcodes={VALID_EAN}
    )
    assert counters.pages == 1
    assert counters.with_gtin == 0  # no explicit GTIN field was published
    assert counters.sku_resolved == 1  # corroborated by the register
    assert counters.stored == 1
    assert image_requests == [IMAGE_URL]
    assert index.upserts == [(VALID_EAN, "tommy", IMAGE_URL, CHAIN_LICENCE)]


def test_unresolved_sku_never_attaches_photo(tmp_path):
    """A sku that the register does NOT know (e.g. an internal article
    number, or an online-only product absent from the price lists) is
    skipped: no download, no staging row, and certainly no photo under
    a wrong EAN."""
    from scripts import tommy_photos

    image_requests: list[str] = []
    payload = f'{{"@type":"Product","sku":"{VALID_EAN}","image":"{IMAGE_URL}"}}'
    http = _http(
        {PAGE_A: _page_with_jsonld(payload)},
        images={IMAGE_URL: _jpeg_bytes()},
        image_requests=image_requests,
    )
    store = _store(tmp_path, http)
    index = _RecordingIndex()
    # The register knows a DIFFERENT valid EAN; VALID_EAN is not in it.
    counters = tommy_photos.crawl(
        http, store, [PAGE_A], index=index, trusted_barcodes={SECOND_EAN}
    )
    assert counters.pages == 1
    assert counters.sku_resolved == 0
    assert counters.stored == 0
    assert image_requests == []  # rejected before any download
    assert index.upserts == []


def test_sku_in_register_but_invalid_ean_skipped(tmp_path):
    """Register membership alone is not enough: a sku that fails the
    ``canonical_ean`` gate (wrong check digit) is rejected even when
    the register happens to contain it — the gate runs both legs."""
    from scripts import tommy_photos

    image_requests: list[str] = []
    payload = (
        f'{{"@type":"Product","sku":"{BAD_CHECK_DIGIT_EAN}","image":"{IMAGE_URL}"}}'
    )
    http = _http(
        {PAGE_A: _page_with_jsonld(payload)},
        images={IMAGE_URL: _jpeg_bytes()},
        image_requests=image_requests,
    )
    store = _store(tmp_path, http)
    index = _RecordingIndex()
    counters = tommy_photos.crawl(
        http, store, [PAGE_A], index=index, trusted_barcodes={BAD_CHECK_DIGIT_EAN}
    )
    assert counters.stored == 0
    assert counters.sku_resolved == 0
    assert image_requests == []
    assert index.upserts == []


PRICE_LISTING_PATH = "/api/v2/shop/store-prices-tables"
PRICE_CSV_PATH = PRICE_LISTING_PATH + "/STORE1"


def _price_api_http(requested: list[str], *, listing_fail: bool = False):
    """MockTransport serving the spiza.tommy.hr price-table listing and
    one CSV; the listing names one on-host table and one OFF-HOST table
    (never fetched) and one plain-HTTP table (never fetched)."""

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        requested.append(url)
        path = request.url.path
        if path == "/robots.txt":
            if request.url.host == "spiza.tommy.hr":
                return httpx.Response(200, text="User-agent: *\nDisallow:\n")
            return httpx.Response(200, text="User-agent: *\nDisallow: /\n")
        if path == PRICE_LISTING_PATH:
            if listing_fail:
                return httpx.Response(500, text="boom")
            return httpx.Response(
                200,
                json={
                    "hydra:totalItems": 1,
                    "hydra:member": [
                        {"@id": "/api/v2/shop/store-prices-tables/STORE1"},
                        {"@id": "https://other-host/evil.csv"},
                        {"@id": "http://internal.example/x.csv"},
                    ],
                },
            )
        if path == PRICE_CSV_PATH:
            return httpx.Response(
                200,
                text=(
                    "BARKOD_ARTIKLA;SIFRA_ARTIKLA;NAZIV_ARTIKLA\n"
                    f"{VALID_EAN};1001;Prvi artikl\n"
                    f"{SECOND_EAN};1002;Drugi artikl\n"
                    ";1003;Prazan barkod\n"
                ),
            )
        return httpx.Response(404, text="not found")

    return LocatorHttp(
        log_path=None, transport=httpx.MockTransport(handler), min_interval=0
    )


def test_load_trusted_barcodes_reads_price_tables():
    """The trusted register is the union of BARKOD_ARTIKLA values from
    the chain's own price-list CSVs; off-host and plain-HTTP table
    references in the listing are never fetched."""
    from scripts import tommy_photos

    requested: list[str] = []
    http = _price_api_http(requested)
    barcodes = tommy_photos.load_trusted_barcodes(http)
    assert barcodes == {VALID_EAN, SECOND_EAN}  # blank barkod dropped
    # Every request went to the price-API host over HTTPS.
    assert all(u.startswith("https://spiza.tommy.hr") for u in requested)
    assert all("other-host" not in u for u in requested)
    assert all("internal.example" not in u for u in requested)


def test_load_trusted_barcodes_fresh_cache_skips_network(tmp_path):
    """A cache younger than the TTL is returned without a single
    request (the register changes slowly; re-fetching it every run
    would burn bandwidth for identical data)."""
    from scripts import tommy_photos
    import datetime as dt

    cache = tmp_path / "trusted_barcodes.json"
    cache.write_text(
        json.dumps(
            {
                "built_at": dt.datetime.now(dt.timezone.utc).isoformat(),
                "barcodes": [VALID_EAN],
            }
        ),
        encoding="utf-8",
    )
    requested: list[str] = []
    http = _price_api_http(requested)
    barcodes = tommy_photos.load_trusted_barcodes(http, cache_path=cache)
    assert barcodes == {VALID_EAN}
    assert requested == []  # no network at all


def test_load_trusted_barcodes_stale_cache_used_on_fetch_failure(tmp_path):
    """When the register cannot be fetched and a stale cache exists,
    the stale (but still Tommy-published) register is used with a
    warning — fail-soft, never fail into a fabricated mapping."""
    from scripts import tommy_photos
    import datetime as dt

    cache = tmp_path / "trusted_barcodes.json"
    old = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=30)
    cache.write_text(
        json.dumps({"built_at": old.isoformat(), "barcodes": [VALID_EAN]}),
        encoding="utf-8",
    )
    requested: list[str] = []
    http = _price_api_http(requested, listing_fail=True)
    barcodes = tommy_photos.load_trusted_barcodes(http, cache_path=cache)
    assert barcodes == {VALID_EAN}  # stale cache served
    assert any(PRICE_LISTING_PATH in u for u in requested)  # fetch was tried


def test_load_trusted_barcodes_empty_set_when_source_unavailable():
    """No register, no cache: the result is the EMPTY set, which
    conservatively disables sku resolution (explicit-GTIN pages are
    unaffected) instead of inventing a mapping."""
    from scripts import tommy_photos

    requested: list[str] = []
    http = _price_api_http(requested, listing_fail=True)
    barcodes = tommy_photos.load_trusted_barcodes(http)
    assert barcodes == set()


# ---------------------------------------------------------------------------
# Luna fix round 3 (PR #484): SSRF gate on JSON-LD image URLs and redirects.
# A page response can make the crawler request arbitrary URLs through its
# ``image`` field and through HTTP redirects; only HTTPS on an approved
# Tommy host with a public address may ever be fetched.
# ---------------------------------------------------------------------------


def _ssrf_http(
    requested: list[str],
    pages: dict[str, str],
    images: dict[str, bytes],
    redirects: dict[str, tuple[int, str]] | None = None,
):
    """TommySafeHttp over a recording handler. Every request URL is
    appended to ``requested``; redirects are served as the given
    (status, Location). The bad image URLs ARE served here, so a
    regression that removed the gate would fetch and store them — the
    assertions below then fail, proving the test guards the finding."""
    from scripts import tommy_photos

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        requested.append(url)
        if request.url.path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\nDisallow:\n")
        if redirects and url in redirects:
            status, location = redirects[url]
            return httpx.Response(status, headers={"Location": location})
        if url in pages:
            return httpx.Response(200, text=pages[url])
        if url in images:
            return httpx.Response(200, content=images[url])
        return httpx.Response(404, text="not found")

    return tommy_photos.TommySafeHttp(
        log_path=None,
        transport=httpx.MockTransport(handler),
        min_interval=0,
    )


def test_public_host_and_approved_url_helpers():
    """Unit coverage for the SSRF address/allowlist helpers."""
    from scripts import tommy_photos as tp

    # Literal private / loopback / link-local / unspecified addresses
    # are rejected by the address check.
    for host in [
        "127.0.0.1",
        "127.5.5.5",
        "10.0.0.1",
        "192.168.1.5",
        "172.16.0.1",
        "169.254.1.1",
        "0.0.0.0",
        "::1",
        "fe80::1",
        "localhost",
    ]:
        assert tp._is_public_host(host) is False, host
    # Public DNS names and public IPs pass the address check.
    assert tp._is_public_host("www.tommy.hr") is True
    assert tp._is_public_host("spiza.tommy.hr") is True
    assert tp._is_public_host("8.8.8.8") is True

    # The URL gate requires HTTPS + an approved host + a public address.
    approved = tp.APPROVED_HOSTS
    assert tp._is_approved_url("https://www.tommy.hr/a.jpg", approved)
    assert tp._is_approved_url("https://spiza.tommy.hr/m/a.jpg", approved)
    assert not tp._is_approved_url("http://www.tommy.hr/a.jpg", approved)
    assert not tp._is_approved_url("https://other-host/a.jpg", approved)
    assert not tp._is_approved_url("https://cdn.example/a.jpg", approved)
    assert not tp._is_approved_url("http://127.0.0.1/x.jpg", approved)
    assert not tp._is_approved_url("https://192.168.1.5/y.jpg", approved)
    assert not tp._is_approved_url("https://169.254.1.1/z.jpg", approved)
    assert not tp._is_approved_url("https://localhost/x.jpg", approved)


def test_ssrf_private_loopback_link_local_images_rejected(tmp_path):
    """JSON-LD ``image`` URLs pointing at private/loopback/link-local
    addresses (or plain HTTP) are rejected and NEVER fetched — no
    download, no staging row, no wrong-EAN attachment."""
    from scripts import tommy_photos

    bad_urls = [
        "http://127.0.0.1/x.jpg",  # loopback over plain HTTP
        "https://192.168.1.5/y.jpg",  # RFC1918 private
        "https://169.254.1.1/z.jpg",  # link-local
    ]
    for i, bad in enumerate(bad_urls):
        requested: list[str] = []
        page_url = f"https://www.tommy.hr/proizvodi/ssrf{i}"
        payload = f'{{"@type":"Product","gtin13":"{VALID_EAN}","image":"{bad}"}}'
        # Serve the bad image so a regression (gate removed) would fetch
        # and store it; the gate must stop it before any request.
        http = _ssrf_http(
            requested, {page_url: _page_with_jsonld(payload)}, {bad: _jpeg_bytes()}
        )
        store = PhotoStore(root=tmp_path / f"ssrf{i}", http=http, allow_tmp_root=True)
        index = _RecordingIndex()
        counters = tommy_photos.crawl(http, store, [page_url], index=index)
        assert counters.pages == 1
        assert counters.stored == 0
        assert counters.store_errors == 1  # rejected, counted apart
        assert index.upserts == []
        assert bad not in requested  # never fetched, not even robots.txt
        store.close()


def test_ssrf_non_tommy_host_image_rejected(tmp_path):
    """A valid-HTTPS image on a host OUTSIDE the approved Tommy hosts
    (e.g. a CDN a page could name) is rejected and never fetched."""
    from scripts import tommy_photos

    requested: list[str] = []
    cdn_image = "https://cdn.example/img.jpg"
    page_url = "https://www.tommy.hr/proizvodi/cdn"
    payload = f'{{"@type":"Product","gtin13":"{VALID_EAN}","image":"{cdn_image}"}}'
    http = _ssrf_http(
        requested, {page_url: _page_with_jsonld(payload)}, {cdn_image: _jpeg_bytes()}
    )
    store = PhotoStore(root=tmp_path / "cdn", http=http, allow_tmp_root=True)
    index = _RecordingIndex()
    counters = tommy_photos.crawl(http, store, [page_url], index=index)
    assert counters.stored == 0
    assert index.upserts == []
    assert cdn_image not in requested
    store.close()


def test_ssrf_approved_host_image_is_fetched_and_stored(tmp_path):
    """The positive leg: a valid HTTPS image on an approved Tommy host
    (the real live image host) IS fetched and stored — the gate does not
    over-block legitimate images."""
    from scripts import tommy_photos

    requested: list[str] = []
    image = "https://spiza.tommy.hr/media/cache/ok.jpg"
    page_url = "https://www.tommy.hr/proizvodi/ok"
    payload = f'{{"@type":"Product","gtin13":"{VALID_EAN}","image":"{image}"}}'
    http = _ssrf_http(
        requested, {page_url: _page_with_jsonld(payload)}, {image: _jpeg_bytes()}
    )
    store = PhotoStore(root=tmp_path / "ok", http=http, allow_tmp_root=True)
    index = _RecordingIndex()
    counters = tommy_photos.crawl(http, store, [page_url], index=index)
    assert counters.stored == 1
    assert index.upserts == [(VALID_EAN, "tommy", image, CHAIN_LICENCE)]
    assert image in requested  # it WAS fetched
    store.close()


def test_ssrf_redirect_to_private_ip_is_blocked(tmp_path):
    """A redirect from an approved host to a private IP is validated hop
    by hop: the private target is blocked BEFORE it is fetched."""
    from scripts import tommy_photos

    requested: list[str] = []
    redir_from = "https://www.tommy.hr/redir.jpg"
    redir_to = "https://192.168.1.5/evil.jpg"
    page_url = "https://www.tommy.hr/proizvodi/redir"
    payload = f'{{"@type":"Product","gtin13":"{VALID_EAN}","image":"{redir_from}"}}'
    http = _ssrf_http(
        requested,
        {page_url: _page_with_jsonld(payload)},
        {redir_from: _jpeg_bytes(), redir_to: _jpeg_bytes()},
        redirects={redir_from: (302, redir_to)},
    )
    store = PhotoStore(root=tmp_path / "redir", http=http, allow_tmp_root=True)
    index = _RecordingIndex()
    counters = tommy_photos.crawl(http, store, [page_url], index=index)
    assert counters.stored == 0  # blocked at the hop
    assert index.upserts == []
    assert redir_to not in requested  # private target never fetched
    store.close()


def test_ssrf_redirect_to_off_host_is_blocked(tmp_path):
    """A redirect from an approved host to a NON-approved host is blocked
    before the off-host target is fetched."""
    from scripts import tommy_photos

    requested: list[str] = []
    redir_from = "https://www.tommy.hr/redir2.jpg"
    redir_to = "https://elsewhere.example/x.jpg"
    page_url = "https://www.tommy.hr/proizvodi/redir2"
    payload = f'{{"@type":"Product","gtin13":"{VALID_EAN}","image":"{redir_from}"}}'
    http = _ssrf_http(
        requested,
        {page_url: _page_with_jsonld(payload)},
        {redir_from: _jpeg_bytes(), redir_to: _jpeg_bytes()},
        redirects={redir_from: (302, redir_to)},
    )
    store = PhotoStore(root=tmp_path / "redir2", http=http, allow_tmp_root=True)
    index = _RecordingIndex()
    counters = tommy_photos.crawl(http, store, [page_url], index=index)
    assert counters.stored == 0
    assert index.upserts == []
    assert redir_to not in requested
    store.close()


def test_ssrf_legitimate_same_host_redirect_still_works(tmp_path):
    """An approved-host redirect to another approved-host URL is followed
    normally — the gate validates hops without over-blocking."""
    from scripts import tommy_photos

    requested: list[str] = []
    redir_from = "https://www.tommy.hr/redir3.jpg"
    redir_to = "https://www.tommy.hr/real3.jpg"
    page_url = "https://www.tommy.hr/proizvodi/redir3"
    payload = f'{{"@type":"Product","gtin13":"{VALID_EAN}","image":"{redir_from}"}}'
    http = _ssrf_http(
        requested,
        {page_url: _page_with_jsonld(payload)},
        {redir_from: _jpeg_bytes(), redir_to: _jpeg_bytes()},
        redirects={redir_from: (302, redir_to)},
    )
    store = PhotoStore(root=tmp_path / "redir3", http=http, allow_tmp_root=True)
    index = _RecordingIndex()
    counters = tommy_photos.crawl(http, store, [page_url], index=index)
    assert counters.stored == 1  # legitimate redirect followed
    # source_url records the URL the PAGE published (the JSON-LD image
    # URL), not the redirect target — consistent with round-1 behavior.
    assert index.upserts == [(VALID_EAN, "tommy", redir_from, CHAIN_LICENCE)]
    assert redir_to in requested  # the redirect target WAS fetched
    store.close()


def test_ssrf_userinfo_and_nondefault_port_rejected():
    """Luna FIX round 4 (cr#484, finding #1): the SSRF gate must also
    reject userinfo (``user[:pass]@``) and any non-default port on an
    approved host — otherwise the crawler connects to an unapproved
    service on an approved host (krapina/shibenik ``_is_chain_url``
    pattern). ``:443`` is the default HTTPS port and stays accepted,
    as does no port at all; a malformed port is rejected."""
    from scripts import tommy_photos as tp

    approved = tp.APPROVED_HOSTS
    # Userinfo on an approved host must be rejected.
    assert not tp._is_approved_url("https://user@www.tommy.hr/a.jpg", approved)
    assert not tp._is_approved_url("https://user:pass@www.tommy.hr/a.jpg", approved)
    assert not tp._is_approved_url("https://user:pass@spiza.tommy.hr/m/a.jpg", approved)
    # Non-default ports must be rejected.
    assert not tp._is_approved_url("https://www.tommy.hr:8080/a.jpg", approved)
    assert not tp._is_approved_url("https://spiza.tommy.hr:8443/m/a.jpg", approved)
    # A malformed port is not the default port: rejected.
    assert not tp._is_approved_url("https://www.tommy.hr:abc/a.jpg", approved)
    # Positive legs: the default HTTPS port and no port stay accepted.
    assert tp._is_approved_url("https://www.tommy.hr:443/a.jpg", approved)
    assert tp._is_approved_url("https://www.tommy.hr/a.jpg", approved)


def test_ssrf_userinfo_and_port_images_rejected(tmp_path):
    """End-to-end through the gate: an ``image`` URL on an approved
    Tommy host carrying userinfo or a non-default port is rejected and
    NEVER fetched — no download, no staging row (the bad URLs are
    served here, so a regression that removed the check would fetch
    and store them, failing the assertions below)."""
    from scripts import tommy_photos

    bad_urls = [
        "https://www.tommy.hr:8080/evil.jpg",  # non-default port
        "https://user:pass@www.tommy.hr/evil2.jpg",  # userinfo
    ]
    for i, bad in enumerate(bad_urls):
        requested: list[str] = []
        page_url = f"https://www.tommy.hr/proizvodi/ssrfport{i}"
        payload = f'{{"@type":"Product","gtin13":"{VALID_EAN}","image":"{bad}"}}'
        http = _ssrf_http(
            requested, {page_url: _page_with_jsonld(payload)}, {bad: _jpeg_bytes()}
        )
        store = PhotoStore(
            root=tmp_path / f"ssrfport{i}", http=http, allow_tmp_root=True
        )
        index = _RecordingIndex()
        counters = tommy_photos.crawl(http, store, [page_url], index=index)
        assert counters.pages == 1
        assert counters.stored == 0
        assert counters.store_errors == 1  # rejected, counted apart
        assert index.upserts == []
        assert bad not in requested  # never fetched, not even robots.txt
        store.close()


# ---------------------------------------------------------------------------
# Luna fix round 4 (PR #484), finding #2: the coverage-gate denominator.
# The recorded staging smoke (evidence/tommy-308/smoke-staging.log) stored 8
# of 30 fetched pages and exited 1. The 30 "fetched pages" included
# ineligible pages (no resolvable EAN) that can never hold a photo, so the
# gate must divide stored by ELIGIBLE pages, not every fetched page.
# ---------------------------------------------------------------------------


def test_coverage_gate_uses_eligible_pages_not_all_fetched():
    """Unit coverage of the corrected denominator (Luna fix round 4,
    finding #2): ``meets_coverage_gate`` divides ``stored`` by ``eligible``
    (pages that could hold a photo), NOT by every fetched page. A run that
    fetched many ineligible pages still passes when it stored every
    eligible one."""
    from scripts import tommy_photos

    # 30 pages fetched, but only 7 were eligible; all 7 eligible stored.
    # Old denominator (pages=30): 7/30 = 0.23 -> would FAIL.
    # New denominator (eligible=7): 7/7 = 1.0 -> PASS.
    assert tommy_photos.meets_coverage_gate(eligible=7, stored=7) is True
    assert tommy_photos.meets_coverage_gate(eligible=30, stored=7) is False
    # Zero eligible pages can never be green (nothing was attachable).
    assert tommy_photos.meets_coverage_gate(eligible=0, stored=0) is False


def test_coverage_gate_reproduces_recorded_smoke_denominator(tmp_path):
    """Regression for the RECORDED 8/30 staging smoke (Luna fix round 4,
    finding #2), reproduced deterministically with a mock — no fabricated
    live numbers.

    The smoke run fetched 30 pages, all with images, but the sitemap's
    leading fresh-produce block publishes internal article numbers (not
    GTINs); only the pages whose sku is corroborated by Tommy's register
    AND passes ``canonical_ean`` can hold a photo. This test builds that
    exact shape: 30 fetched pages, 7 eligible (register-corroborated sku),
    23 ineligible (internal sku the register does not know). It asserts:

    * ``pages`` still counts every successful fetch (30) — the contract;
    * ``eligible`` counts only the attachable pages (7);
    * ``stored`` == ``eligible`` (every eligible page stored);
    * the gate is green on the ELIGIBLE denominator (7/7) even though the
      raw stored/pages ratio (7/30) is below 0.80 — the exact situation
      that made the recorded run exit 1.
    """
    from scripts import tommy_photos

    def ean13(base12: str) -> str:
        """A 12-digit base with its correct GS1 check digit appended."""
        total = sum(int(d) * w for d, w in zip(base12, [1, 3] * 6))
        return base12 + str((10 - total % 10) % 10)

    # 7 eligible pages: sku present AND in the trusted register (each a
    # valid EAN-13, so canonical_ean accepts it).
    eligible_skus = [ean13(f"40{i:010d}") for i in range(7)]
    # 23 ineligible pages: internal article numbers NOT in the register.
    internal_skus = [str(1000 + i) for i in range(23)]
    assert len(eligible_skus) + len(internal_skus) == 30

    pages: dict[str, str] = {}
    images: dict[str, bytes] = {}
    urls: list[str] = []
    for i, sku in enumerate(eligible_skus + internal_skus):
        url = f"https://www.tommy.hr/proizvodi/smoke{i}"
        img = f"https://www.tommy.hr/media/smoke{i}.jpg"
        pages[url] = _page_with_jsonld(
            f'{{"@type":"Product","sku":"{sku}","image":"{img}"}}'
        )
        images[img] = _jpeg_bytes()
        urls.append(url)

    # The register knows exactly the 7 eligible skus (canonical_ean-valid,
    # so they pass the gate); the 23 internal skus are unknown to it.
    trusted = {s for s in eligible_skus if tommy_photos.canonical_ean(s)}
    assert len(trusted) == 7, "test setup: exactly 7 register-corroborated skus"

    http = _http(pages, images)
    store = _store(tmp_path, http, name="smoke")
    index = _RecordingIndex()
    counters = tommy_photos.crawl(
        http, store, urls, index=index, trusted_barcodes=trusted
    )

    # The contract: pages counts every successful fetch, ineligible or not.
    assert counters.pages == 30
    assert counters.fetch_errors == 0
    # Only the 7 register-corroborated pages are eligible / stored.
    assert counters.sku_resolved == 7
    assert counters.eligible == 7
    assert counters.stored == 7
    assert counters.store_errors == 0
    # The raw stored/pages ratio is below the gate (the recorded failure),
    # but the ELIGIBLE denominator is green — the corrected behaviour.
    assert counters.stored / counters.pages < tommy_photos.MIN_COVERAGE
    assert (
        tommy_photos.meets_coverage_gate(
            eligible=counters.eligible, stored=counters.stored
        )
        is True
    )
    store.close()
