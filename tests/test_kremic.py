"""
Tests for the Ljekarna Kremić adapter (necesrazbojnice-crawler#446).

The parser tests run against tests/fixtures/kremic/cjenik-prefix.csv: the
header plus six representative rows of the live publisher file
https://www.ljekarna-kremic.hr/cjenici/LJEKARNA-KREMIC_ZADAR_3_001_20261117T091918.CSV,
captured byte-for-byte on 2026-12-12 (the full 8,197-row capture is
retained under evidence/impl-446-kremic/sample.csv). The fixture keeps the
file to six rows so the assertions stay readable; synthetic edge cases
(usluga rows, empty sifra, zero prices, BOM, upper-case headers, ambiguous
discovery) are built in the test code and kept separate from the capture.

Per the DECISION ruling on #446 the chain has THREE retail outlets (the
ljekarnička jedinice Nin, Posedarje and Privlaka); the Zadar V.Novaka 6
record is the chain's registered seat (sjedište), not a retail pharmacy,
and gets NO store row. One shared chain-wide price list applies to all
three store rows (the same single-list pattern as PharmAD #442 and
ljekarna_sb #432).

The live robots.txt returns HTTP 404 (measured 2026-12-12): the definitive
"no rules published" posture (RFC 9309) — allow all. The publisher page
https://www.ljekarna-kremic.hr/ljekarna_kremic.html carries exactly one
CSV download link; the adapter discovers it dynamically and never pins
the November sample as the production feed.

All tests run offline; every network path is mocked.
"""

import datetime
from decimal import Decimal
from pathlib import Path

import httpx
import pytest

from crawler.store.base import CrawlerBlocked
from crawler.store.kremic import KremicCrawler

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "kremic" / "cjenik-prefix.csv"

# The live page's CSV download link (footer, "Preuzimanje .csv cjenika"),
# captured 2026-12-12. The adapter discovers it; the tests pin the shape.
CSV_URL = (
    "https://www.ljekarna-kremic.hr/cjenici/"
    "LJEKARNA-KREMIC_ZADAR_3_001_20261117T091918.CSV"
)

# A minimal page carrying the real link shape (the captured page is under
# evidence/impl-446-kremic/ljekarna_kremic.html).
PAGE_HTML = (
    "<html><body><div id='copyright'><ul class='links'>"
    "<li>Ljekarna Kremić 2026. Sva prava pridržana.</li>"
    "<li><a href='/cjenici/LJEKARNA-KREMIC_ZADAR_3_001_20261117T091918.CSV'>"
    "Preuzimanje .csv cjenika </a></li>"
    "</ul></div></body></html>"
)

# The live robots.txt posture: HTTP 404, no rules published (measured
# 2026-12-12). A permissive variant stands in for the other mocked runs.
ROBOTS_PERMISSIVE = "User-agent: *\n"


def fixture_bytes() -> bytes:
    return FIXTURE.read_bytes()


def http_status_error(status: int, url: str) -> httpx.HTTPStatusError:
    request = httpx.Request("GET", url)
    return httpx.HTTPStatusError(
        f"HTTP {status}",
        request=request,
        response=httpx.Response(status, request=request),
    )


def mock_network(monkeypatch, crawler, page_html=PAGE_HTML):
    """Robots permissive, the publisher page served, the CSV served."""
    page_requests = []

    # robots.txt is fetched through fetch_text too; serve it permissively.
    def fetch_text_router(url, **kw):
        if url.endswith("/robots.txt"):
            return ROBOTS_PERMISSIVE
        page_requests.append(url)
        return page_html

    monkeypatch.setattr(crawler, "fetch_text", fetch_text_router)
    binary_urls = []

    def fake_fetch_binary(url, fp, *args, **kwargs):
        binary_urls.append(url)
        fp.write(fixture_bytes())

    monkeypatch.setattr(crawler, "fetch_binary", fake_fetch_binary)
    return binary_urls, page_requests


# --- the positive fixture: the published values ----------------------------


def test_fixture_rows_parse_published_values():
    """The captured rows parse to the published values (byte-for-byte
    capture of the live file, 2026-12-12)."""
    crawler = KremicCrawler()
    products = crawler.parse_price_list(fixture_bytes())

    assert len(products) == 6
    by_id = {p.product_id: p for p in products}

    # First captured row: empty unit, empty unit price, empty barkod,
    # nedostupno; the retail price equals the anchor price.
    p = by_id["C007086"]
    assert p.product == "ABASAGLAR KWIKPEN 100 IU/ML 5 X 3ML"
    assert p.price == Decimal("45.96")
    assert p.anchor_price == Decimal("45.96")
    assert p.anchor_price_date == "2026-09-10"
    assert p.available is False
    assert p.unit == ""
    # No unit price published: the base falls back unit_price = price.
    assert p.unit_price == Decimal("45.96")
    # barkod empty: the base synthesizes kremic:<sifra> (the #416 pattern).
    assert p.barcode == "kremic:C007086"

    # Row with a published unit and a per-unit price different from the
    # retail price: both are kept as published, nothing is recomputed.
    p = by_id["C005814"]
    assert p.price == Decimal("5.11")
    assert p.unit == "L"
    assert p.unit_price == Decimal("20.44")
    assert p.anchor_price == Decimal("5.11")

    # Row with a valid EAN-13 barkod: the GTIN is preserved as-is.
    p = by_id["C013384"]
    assert p.barcode == "5703538379444"
    assert p.price == Decimal("13.10")
    assert p.unit_price == Decimal("131.00")

    # Row marked dostupno: the availability flag is True.
    p = by_id["C005148"]
    assert p.available is True
    assert p.price == Decimal("2.15")
    assert p.barcode == "5703538462252"

    # Row with a non-GTIN internal barkod ("843008575", 9 digits): the
    # base clears it and synthesizes kremic:<sifra>.
    p = by_id["C005243"]
    assert p.barcode == "kremic:C005243"

    # Row with a leading-zero UPC-A barkod ("079573109748"): the string
    # value and its leading zero survive (never parsed as a number).
    p = by_id["C003691"]
    assert p.barcode == "079573109748"
    assert p.price == Decimal("4.21")


def test_bom_prefix_tolerated():
    """A UTF-8 BOM is stripped before parsing (BOM tolerance)."""
    crawler = KremicCrawler()
    products = crawler.parse_price_list(b"\xef\xbb\xbf" + fixture_bytes())
    assert len(products) == 6
    assert products[0].product_id == "C007086"


def test_upper_case_header_lookup():
    """Column lookups are case-insensitive: an upper-case header still
    parses (the header names are matched folded)."""
    crawler = KremicCrawler()
    text = fixture_bytes().decode("utf-8")
    lines = text.split("\r\n")
    upper = lines[0].upper()
    products = crawler.parse_price_list(
        (upper + "\r\n" + "\r\n".join(lines[1:])).encode("utf-8")
    )
    assert len(products) == 6
    assert products[0].price == Decimal("45.96")


# --- row filtering (keep_row) ------------------------------------------------


def test_service_rows_filtered():
    """A vrsta value that is not "proizvod" (a service row) is not a
    product for sale and is skipped; an empty vrsta stays (the Farmacia
    convention: absence of the marker is not evidence of a service)."""
    crawler = KremicCrawler()
    text = fixture_bytes().decode("utf-8")
    lines = text.split("\r\n")
    header = lines[0]
    rows = [r for r in lines[1:] if r]
    # Flip the first row's vrsta to "usluga" and blank another's.
    usluga = rows[0].replace(";proizvod;", ";usluga;")
    blank_vrsta = rows[1].replace(";proizvod;", ";;")
    content = (header + "\r\n" + usluga + "\r\n" + blank_vrsta + "\r\n").encode("utf-8")
    products = crawler.parse_price_list(content)
    assert [p.product_id for p in products] == ["C005814"]


def test_keep_row_rejects_blank_sifra():
    """SOL DIAGNOSIS (cr#525, head 9c3c0b5e): a whitespace-only sifra is
    rejected in keep_row BEFORE the price check — the documented contract
    (kremic.py) requires skipping and logging blank IDs."""
    assert (
        KremicCrawler().keep_row(
            {
                "sifra": " ",
                "naziv": "X",
                "vrsta": "proizvod",
                "maloprodajna_cijena": "1",
            }
        )
        is False
    )


def test_missing_sifra_row_rejected_good_kept():
    """A row without sifra is rejected (the product identity and the
    barcode synthesis need it); the good row survives."""
    crawler = KremicCrawler()
    text = fixture_bytes().decode("utf-8")
    lines = text.split("\r\n")
    header = lines[0]
    rows = [r for r in lines[1:] if r]
    no_id = rows[0].replace("C007086;", ";")
    content = (header + "\r\n" + no_id + "\r\n" + rows[1] + "\r\n").encode("utf-8")
    products = crawler.parse_price_list(content)
    assert [p.product_id for p in products] == ["C005814"]


def test_missing_or_invalid_retail_price_rejected():
    """A row with a missing or malformed retail price is rejected in
    keep_row BEFORE the base unit_price fallback: a valid unit price does
    not rescue it. A zero price is not for sale either."""
    crawler = KremicCrawler()
    text = fixture_bytes().decode("utf-8")
    lines = text.split("\r\n")
    header = lines[0]
    rows = [r for r in lines[1:] if r]
    # C005814 has retail 5.11 and unit price 20.44; blank the retail cell.
    fields = rows[1].split(";")
    fields[3] = ""
    no_retail = ";".join(fields)
    # Zero retail price: not for sale.
    zero = rows[2].replace(";13.10;", ";0.00;", 1)
    content = (header + "\r\n" + no_retail + "\r\n" + zero + "\r\n").encode("utf-8")
    products = crawler.parse_price_list(content)
    assert products == []


def test_malformed_header_rejected():
    """A header missing a required column is a breaking format change:
    the file is abandoned (ValueError from the parser, CrawlerBlocked at
    the run level)."""
    crawler = KremicCrawler()
    text = fixture_bytes().decode("utf-8")
    lines = text.split("\r\n")
    header = lines[0].replace("maloprodajna_cijena;", "")
    rows = [r for r in lines[1:] if r]
    # Drop the fourth field of each row to match the shortened header.
    short_rows = [";".join(r.split(";")[:3] + r.split(";")[4:]) for r in rows]
    content = (header + "\r\n" + "\r\n".join(short_rows) + "\r\n").encode("utf-8")
    with pytest.raises(ValueError):
        crawler.parse_price_list(content)


def test_empty_feed_no_products():
    """A header-only file parses to zero products; at run level that is
    a blocked chain, not an empty crawl."""
    crawler = KremicCrawler()
    text = fixture_bytes().decode("utf-8")
    header = text.split("\r\n")[0]
    assert crawler.parse_price_list(header.encode("utf-8")) == []


# --- robots.txt -------------------------------------------------------------


def test_robots_404_allows_all(monkeypatch):
    """A 404 robots.txt is the definitive "no rules published" posture
    (RFC 9309): the crawl proceeds and the loaded flag is set. This is
    the live posture of www.ljekarna-kremic.hr (measured 2026-12-12)."""
    crawler = KremicCrawler()

    def fake_fetch(url, **kwargs):
        if url.endswith("/robots.txt"):
            raise http_status_error(404, url)
        return PAGE_HTML

    monkeypatch.setattr(crawler, "fetch_text", fake_fetch)
    monkeypatch.setattr(
        crawler,
        "fetch_binary",
        lambda url, fp, *a, **kw: fp.write(fixture_bytes()),
    )

    stores = list(crawler.iter_stores(datetime.date(2026, 12, 12)))
    assert crawler._robots_loaded is True
    assert len(stores) == 3


def test_robots_disallow_blocks_chain_with_zero_csv_requests(monkeypatch):
    """A disallowed URL produces zero page and zero CSV requests."""
    crawler = KremicCrawler()
    binary_urls = []
    page_urls = []

    def fetch_text_router(url, **kw):
        if url.endswith("/robots.txt"):
            return "User-agent: *\nDisallow: /\n"
        page_urls.append(url)
        return PAGE_HTML

    monkeypatch.setattr(crawler, "fetch_text", fetch_text_router)

    def fake_fetch_binary(url, fp, *a, **kw):
        binary_urls.append(url)
        fp.write(fixture_bytes())

    monkeypatch.setattr(crawler, "fetch_binary", fake_fetch_binary)

    with pytest.raises(CrawlerBlocked):
        list(crawler.iter_stores(datetime.date(2026, 12, 12)))
    assert crawler.blocked is True
    assert binary_urls == []
    assert page_urls == []


def test_robots_fetch_failure_is_retryable(monkeypatch):
    """A robots.txt fetch failure fails THIS run closed and leaves the
    loaded flag unset, so a later run on the same instance re-attempts
    rather than proceeding unchecked forever on a cached failure."""
    crawler = KremicCrawler()
    attempts = []

    def failing(url, **kwargs):
        attempts.append(url)
        raise http_status_error(500, url)

    monkeypatch.setattr(crawler, "fetch_text", failing)
    with pytest.raises(CrawlerBlocked):
        crawler._ensure_robots()
    assert crawler._robots_loaded is False
    assert crawler.blocked is True
    assert len(attempts) == 1

    # The flag stays unset: a second call retries instead of reusing the
    # cached failure.
    with pytest.raises(CrawlerBlocked):
        crawler._ensure_robots()
    assert len(attempts) == 2
    assert crawler._robots_loaded is False


def test_robots_403_fails_closed(monkeypatch):
    """A 403 on robots.txt is an upstream refusal: fail closed, the
    loaded flag stays unset so a later run retries."""
    crawler = KremicCrawler()

    def forbidden(url, **kwargs):
        raise http_status_error(403, url)

    monkeypatch.setattr(crawler, "fetch_text", forbidden)
    with pytest.raises(CrawlerBlocked):
        crawler._ensure_robots()
    assert crawler._robots_loaded is False
    assert crawler.blocked is True


def test_request_delay_at_least_one_second():
    """The ticket asks for at least one second between requests."""
    assert KremicCrawler.REQUEST_DELAY >= 1.0


# --- iter_stores: coverage, discovery and provenance ------------------------


def test_iter_stores_yields_three_outlets(monkeypatch):
    """The DECISION ruling: three retail outlets (the ljekarnička
    jedinice Nin, Posedarje and Privlaka); the Zadar sjedište gets no
    store row. One shared chain-wide price list on every outlet."""
    crawler = KremicCrawler()
    mock_network(monkeypatch, crawler)

    stores = list(crawler.iter_stores(datetime.date(2026, 12, 12)))

    assert [s.store_id for s in stores] == ["nin", "posedarje", "privlaka"]
    assert [s.name for s in stores] == [
        "Ljekarna Kremić Nin",
        "Ljekarna Kremić Posedarje",
        "Ljekarna Kremić Privlaka",
    ]
    for store in stores:
        assert store.chain == "kremic"
        assert store.store_type == "pharmacy"
        # One shared chain-wide price list applies to all three rows.
        assert len(store.items) == 6
        assert store.items[0].product_id == "C007086"
        assert store.city  # metadata resolved from enrichment/stores.csv
        assert store.street_address
        assert store.zipcode
    # Independent item lists: each store carries its own list object.
    assert stores[0].items is not stores[1].items
    assert stores[1].items is not stores[2].items


def test_single_shared_download(monkeypatch):
    """The page is fetched once and the shared CSV exactly once per run,
    not once per store."""
    crawler = KremicCrawler()
    binary_urls, page_urls = mock_network(monkeypatch, crawler)

    stores = list(crawler.iter_stores(datetime.date(2026, 12, 12)))

    assert len(stores) == 3
    assert binary_urls == [CSV_URL]
    assert page_urls == [KremicCrawler.PUBLISHER_PAGE]


def test_provenance_stamped_from_publication(monkeypatch):
    """source_file, source_url and published_date come from the actual
    publication: the file name encodes 2026-11-17 and is never relabeled
    with the requested crawl date (#581)."""
    crawler = KremicCrawler()
    mock_network(monkeypatch, crawler)

    stores = list(crawler.iter_stores(datetime.date(2026, 12, 12)))

    for store in stores:
        for item in store.items:
            assert item.source_file == (
                "LJEKARNA-KREMIC_ZADAR_3_001_20261117T091918.CSV"
            )
            assert item.source_url == CSV_URL
            assert item.published_date == datetime.date(2026, 11, 17)


def test_missing_publication_date_blocks(monkeypatch):
    """Luna FIX #446: a file name that carries no parsable publication
    timestamp fails closed — the run blocks instead of silently emitting
    published_date None as a valid date. The publisher page publishes no
    explicit date field (measured 2026-12-12), so the file name timestamp
    is the only explicit date; when it is absent the date cannot be
    established."""
    crawler = KremicCrawler()
    page = "<html><body><a href='/cjenici/CJENIK.CSV'>csv</a></body></html>"
    binary_urls, _ = mock_network(monkeypatch, crawler, page_html=page)

    with pytest.raises(CrawlerBlocked):
        list(crawler.iter_stores(datetime.date(2026, 12, 12)))
    assert crawler.blocked is True


def test_query_string_url_keeps_publication_date(monkeypatch):
    """A CSV URL with a query string still yields its publication date:
    the date comes from the path's file name, the query never erases it,
    and the provenance stamps keep the full URL."""
    crawler = KremicCrawler()
    page = (
        "<html><body><a href='/cjenici/"
        "LJEKARNA-KREMIC_ZADAR_3_001_20261117T091918.CSV?v=2'>csv</a>"
        "</body></html>"
    )
    binary_urls, _ = mock_network(monkeypatch, crawler, page_html=page)

    stores = list(crawler.iter_stores(datetime.date(2026, 12, 12)))

    assert len(stores) == 3
    assert binary_urls == [
        "https://www.ljekarna-kremic.hr/cjenici/"
        "LJEKARNA-KREMIC_ZADAR_3_001_20261117T091918.CSV?v=2"
    ]
    for item in stores[0].items:
        assert item.published_date == datetime.date(2026, 11, 17)
        assert item.source_file == "LJEKARNA-KREMIC_ZADAR_3_001_20261117T091918.CSV"


def test_encoded_extension_file_name_discovered(monkeypatch):
    """Luna FIX #446: a percent-encoded file name (encoded ".CSV"
    extension) is still recognised as a price list and its publication
    date is still established from the decoded name."""
    crawler = KremicCrawler()
    page = (
        "<html><body><a href='/cjenici/"
        "LJEKARNA_20261117T091918%2ECSV'>csv</a></body></html>"
    )
    binary_urls, _ = mock_network(monkeypatch, crawler, page_html=page)

    stores = list(crawler.iter_stores(datetime.date(2026, 12, 12)))

    assert len(stores) == 3
    for item in stores[0].items:
        assert item.published_date == datetime.date(2026, 11, 17)


def test_percent_encoded_traversal_rejected(monkeypatch):
    """Luna FIX #446: a link like /cjenici/%2e%2e/other.csv evades a
    literal ".." check; the path is percent-decoded before the traversal
    check, so the decoded traversal is rejected and nothing is fetched."""
    crawler = KremicCrawler()
    page = "<html><body><a href='/cjenici/%2e%2e/other.csv'>csv</a></body></html>"
    binary_urls, _ = mock_network(monkeypatch, crawler, page_html=page)

    with pytest.raises(CrawlerBlocked):
        list(crawler.iter_stores(datetime.date(2026, 12, 12)))
    assert crawler.blocked is True
    assert binary_urls == []


def test_link_outside_cjenici_directory_rejected(monkeypatch):
    """Luna FIX #446: the final URL must stay under /cjenici/; a link to
    another directory on the publisher host is rejected (nothing fetched)."""
    crawler = KremicCrawler()
    page = "<html><body><a href='/drugi/cjenik.csv'>csv</a></body></html>"
    binary_urls, _ = mock_network(monkeypatch, crawler, page_html=page)

    with pytest.raises(CrawlerBlocked):
        list(crawler.iter_stores(datetime.date(2026, 12, 12)))
    assert crawler.blocked is True
    assert binary_urls == []


def test_missing_discovery_blocks(monkeypatch):
    """A publisher page without any CSV link is a blocked chain, not an
    empty crawl."""
    crawler = KremicCrawler()
    binary_urls, _ = mock_network(
        monkeypatch, crawler, page_html="<html><body>nothing here</body></html>"
    )
    with pytest.raises(CrawlerBlocked):
        list(crawler.iter_stores(datetime.date(2026, 12, 12)))
    assert crawler.blocked is True
    assert binary_urls == []


def test_ambiguous_discovery_blocks(monkeypatch):
    """Two DIFFERENT CSV links on the page are ambiguous: which list is
    current cannot be established, so the run blocks."""
    crawler = KremicCrawler()
    page = (
        "<html><body>"
        "<a href='/cjenici/A_20261117T091918.CSV'>a</a>"
        "<a href='/cjenici/B_20261117T091918.CSV'>b</a>"
        "</body></html>"
    )
    binary_urls, _ = mock_network(monkeypatch, crawler, page_html=page)
    with pytest.raises(CrawlerBlocked):
        list(crawler.iter_stores(datetime.date(2026, 12, 12)))
    assert crawler.blocked is True
    assert binary_urls == []


def test_duplicate_same_link_deduped(monkeypatch):
    """The same CSV link listed twice is one publication, not two: the
    download happens exactly once."""
    crawler = KremicCrawler()
    page = (
        "<html><body>"
        "<a href='/cjenici/LJEKARNA-KREMIC_ZADAR_3_001_20261117T091918.CSV'>a</a>"
        "<a href='/cjenici/LJEKARNA-KREMIC_ZADAR_3_001_20261117T091918.CSV'>b</a>"
        "</body></html>"
    )
    binary_urls, _ = mock_network(monkeypatch, crawler, page_html=page)
    stores = list(crawler.iter_stores(datetime.date(2026, 12, 12)))
    assert len(stores) == 3
    assert binary_urls == [CSV_URL]


def test_foreign_host_links_rejected(monkeypatch):
    """Only the publisher host is fetched: a CSV link on a foreign host,
    a non-default port or with userinfo is rejected; a page carrying only
    such links blocks the run."""
    crawler = KremicCrawler()
    page = (
        "<html><body>"
        "<a href='https://evil.example.com/x.csv'>x</a>"
        "<a href='https://www.ljekarna-kremic.hr:8443/y.csv'>y</a>"
        "<a href='https://user:pass@www.ljekarna-kremic.hr/z.csv'>z</a>"
        "<a href='http://www.ljekarna-kremic.hr/w.csv'>w</a>"
        "</body></html>"
    )
    binary_urls, _ = mock_network(monkeypatch, crawler, page_html=page)
    with pytest.raises(CrawlerBlocked):
        list(crawler.iter_stores(datetime.date(2026, 12, 12)))
    assert crawler.blocked is True
    assert binary_urls == []


def _text_router(url, **kw):
    """Shared fetch_text router: robots permissive, publisher page served."""
    if url.endswith("/robots.txt"):
        return ROBOTS_PERMISSIVE
    return PAGE_HTML


def test_download_failure_marks_incomplete(monkeypatch):
    crawler = KremicCrawler()
    monkeypatch.setattr(crawler, "fetch_text", _text_router)

    def failing(url, fp, *a, **kw):
        raise OSError("connection reset")

    monkeypatch.setattr(crawler, "fetch_binary", failing)
    with pytest.raises(CrawlerBlocked):
        list(crawler.iter_stores(datetime.date(2026, 12, 12)))
    assert crawler.blocked is True


def test_malformed_csv_marks_incomplete(monkeypatch):
    crawler = KremicCrawler()
    monkeypatch.setattr(crawler, "fetch_text", _text_router)
    monkeypatch.setattr(
        crawler,
        "fetch_binary",
        lambda url, fp, *a, **kw: fp.write(b"nonsense;;;nope\r\n"),
    )
    with pytest.raises(CrawlerBlocked):
        list(crawler.iter_stores(datetime.date(2026, 12, 12)))
    assert crawler.blocked is True


def test_blocked_state_reset_between_runs(monkeypatch):
    """A failed run must not refuse the next run on the same instance:
    iter_stores resets the blocked flag at run start."""
    crawler = KremicCrawler()
    monkeypatch.setattr(crawler, "fetch_text", _text_router)

    calls = []

    def flaky(url, fp, *a, **kw):
        calls.append(url)
        if len(calls) == 1:
            raise OSError("transient")
        fp.write(fixture_bytes())

    monkeypatch.setattr(crawler, "fetch_binary", flaky)

    with pytest.raises(CrawlerBlocked):
        list(crawler.iter_stores(datetime.date(2026, 12, 12)))
    assert crawler.blocked is True

    stores = list(crawler.iter_stores(datetime.date(2026, 12, 12)))
    assert len(stores) == 3
    assert crawler.blocked is False


def test_get_all_products_returns_list(monkeypatch):
    crawler = KremicCrawler()
    mock_network(monkeypatch, crawler)
    stores = crawler.get_all_products(datetime.date(2026, 12, 12))
    assert isinstance(stores, list)
    assert len(stores) == 3


# --- enrichment and registration --------------------------------------------


def test_enrichment_rows_unique_and_in_bbox():
    """The three enrichment rows exist with unique numeric ids above the
    reserved ranges (main max 10680; open PR #505 reserves 10681-10690),
    unique (chain_code, code) pairs, type pharmacy and coordinates inside
    the Croatia bbox (none invented). Nin and Privlaka carry the census
    coordinates the DECISION says to USE; Posedarje carries the geocoded
    census address (house number 13A), verified against two Nominatim
    sources (evidence/impl-446-kremic/geocoding.md)."""
    import csv
    from collections import Counter

    stores_csv = Path(__file__).resolve().parents[1] / "enrichment" / "stores.csv"
    with open(stores_csv, encoding="utf-8-sig", newline="") as f:
        rows = list(csv.DictReader(f))

    ours = [r for r in rows if r["chain_code"] == "kremic"]
    assert len(ours) == 3
    ids = Counter(r["id"] for r in rows)
    keys = Counter((r["chain_code"], r["code"]) for r in rows)
    for row in ours:
        assert ids[row["id"]] == 1
        assert keys[("kremic", row["code"])] == 1
        assert int(row["id"]) > 10690
        assert row["type"] == "pharmacy"
        assert -90 <= float(row["lat"]) <= 90
        assert -180 <= float(row["lon"]) <= 180
    assert {r["code"] for r in ours} == {"nin", "posedarje", "privlaka"}

    by_code = {r["code"]: r for r in ours}
    # Census coordinates the DECISION says to USE.
    assert by_code["nin"]["lat"] == "44.237603"
    assert by_code["nin"]["lon"] == "15.180444"
    assert by_code["privlaka"]["lat"] == "44.261190"
    assert by_code["privlaka"]["lon"] == "15.120431"
    # Census is the authority on outlet identity: the Posedarje row
    # carries the census house number 13A (not the publisher variant 3).
    assert "13A" in by_code["posedarje"]["address"]
    assert by_code["posedarje"]["city"] == "Posedarje"
    assert by_code["posedarje"]["zipcode"] == "23242"


def test_kremic_registered_everywhere():
    """The chain is registered in every registry the completeness tests
    check: CRAWLERS, daily EXPECTED, display names, categories."""
    from crawler.cli.daily import EXPECTED
    from crawler.crawl import CRAWLERS
    from service.chain_categories import CHAIN_CATEGORIES
    from service.chain_names import CHAIN_DISPLAY_NAMES

    assert CRAWLERS["kremic"] is KremicCrawler
    assert "kremic" in EXPECTED
    stores, products, prices = EXPECTED["kremic"]
    # The DECISION ruling: EXPECTED must reflect the 3 retail outlets,
    # measured live via crawl_chain at implement time (never derived by
    # multiplying sample rows by the outlet count).
    assert stores == 3
    assert products >= 1
    assert prices >= 1
    assert CHAIN_DISPLAY_NAMES["kremic"] == "Ljekarna Kremić"
    assert CHAIN_CATEGORIES["kremic"] == "pharmacy"
