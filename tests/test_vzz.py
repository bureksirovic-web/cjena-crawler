"""Tests for the Ljekarna Varaždinske županije adapter (issue #431).

Parser tests run against a REAL published file: the seven-row excerpt under
evidence/vzz/bednja.csv, copied byte-for-byte (minus the census tool's two
metadata comment lines) from the Bednja ROBA file of 2026-12-11. The index
pages are the real captures under evidence/vzz/ saved 2026-12-12, so the
maps and selectors are pinned to what the chain actually publishes: ";"
delimiter, UTF-8 without BOM, CRLF, dot decimal prices, the bazna_cijena
anchor column, and the poseban_oblik_prodaje sale flag (empty on every
measured row).

The network paths are mocked against the saved index pages; no test touches
the network.
"""

import datetime
import runpy
import warnings
from decimal import Decimal
from pathlib import Path

import pytest

from crawler.store.base import BaseCrawler, CrawlerBlocked
from crawler.store.vzz import VzzCrawler

FIXTURES = Path(__file__).resolve().parents[1] / "evidence" / "vzz"
INDEX_HTML_FILE = FIXTURES / "index.html"
INDEX_PAGE2_FILE = FIXTURES / "index-page2.html"

# The seven-row excerpt of the real 2026-12-11 Bednja ROBA file.
BEDNJA_CSV_FILE = FIXTURES / "bednja.csv"

# The real filenames of the captured index page (page 1, 2026-12-11).
BEDNJA_ROBA = (
    "43158005754_BEDNJA_TRG-SVETE-MARIJE-17-42253-BEDNJA_008"
    "_ROBA_001_20261211_0658_11.12.2026_07-00.CSV"
)
BEDNJA_USLUGA = (
    "43158005754_BEDNJA_TRG-SVETE-MARIJE-17-42253-BEDNJA_008"
    "_USLUGA_001_20261211_0658_11.12.2026_07-00.CSV"
)
CENTRALA_ROBA = (
    "43158005754_CENTRALA_KOLODVORSKA-18-42000-VARAZDIN_001"
    "_ROBA_001_20261211_0658_11.12.2026_07-00.CSV"
)
TRNOVEC_ROBA = (
    "770677061_TRNOVEC_BARTOLOVECKA-ULICA-53-42202-TRNOVEC-BARTOLOVECKI_015"
    "_ROBA_001_20261211_0658_11.12.2026_07-00.CSV"
)


def make_crawler():
    return VzzCrawler()


def test_bednja_real_csv():
    """The guide's exact contract, on the real seven-row Bednja excerpt."""
    crawler = make_crawler()
    content = BEDNJA_CSV_FILE.read_text(encoding="utf-8")
    products = crawler.parse_csv(content, delimiter=";")
    by_id = {p.product_id: p for p in products}
    assert len(by_id) == 7, f"expected 7 products, got {len(products)}"

    # C023370: price present, no unit price, no barcode column value ->
    # the chain SKU fallback and the base unit_price = price rule apply.
    p = by_id["C023370"]
    assert p.price == Decimal("30.86")
    assert p.unit_price == Decimal("30.86")
    assert p.anchor_price == Decimal("30.86")
    assert p.barcode == "vzz:C023370"

    # C002375: valid EAN in both barcode columns; no unit price published.
    p = by_id["C002375"]
    assert p.barcode == "5703538330094"
    assert p.price == Decimal("1.26")

    # C022956: no anchor price published on this row.
    p = by_id["C022956"]
    assert p.price == Decimal("205.82")
    assert p.anchor_price is None

    # The chain publishes no availability and no sale flag on any row.
    for p in products:
        assert p.available is None
        assert p.special_price is None


def test_store_metadata_from_filename():
    crawler = make_crawler()
    url = "https://cjenik.ljekarna-vzz.hr/cjenici/2026-12-11/" + BEDNJA_ROBA
    store = crawler.parse_store_from_filename(url)
    assert store is not None
    assert store.chain == "vzz"
    assert store.store_id == "008"  # branch code kept as a string
    assert store.name == "Ljekarna Varaždinske županije Bednja"
    # The filename slugs are ASCII-folded (SVETE-MARIJE, TRNOVEC-BARTOLOVECKI);
    # they are published as-is, diacritics never invented.
    assert store.city == "BEDNJA"
    assert store.street_address == "TRG-SVETE-MARIJE-17"
    assert store.zipcode == "42253"
    # The chain publishes no coordinates; none are invented.
    assert store.lat is None
    assert store.lon is None


def test_store_metadata_second_owner_oib():
    # A different OIB (770677061) is still the same chain; the branch code
    # and the filename address drive the store, not the OIB.
    crawler = make_crawler()
    url = "https://cjenik.ljekarna-vzz.hr/cjenici/2026-12-11/" + TRNOVEC_ROBA
    store = crawler.parse_store_from_filename(url)
    assert store is not None
    assert store.store_id == "015"
    assert store.city == "TRNOVEC-BARTOLOVECKI"
    assert store.zipcode == "42202"


def branch_codes(urls):
    """Branch codes extracted from the file names by the adapter."""
    crawler = make_crawler()
    return [crawler.parse_store_from_filename(url).store_id for url in urls]


def test_parse_index_filters_and_dedupes():
    crawler = make_crawler()
    html = INDEX_HTML_FILE.read_text(encoding="utf-8")
    urls = crawler.parse_index(html, datetime.date(2026, 12, 11))
    # USLUGA (services) files are not price lists; only ROBA files count.
    assert not any("_USLUGA_" in url for url in urls)
    assert all("/cjenici/2026-12-11/" in url for url in urls)
    # One file per branch.
    codes = branch_codes(urls)
    assert len(codes) == 20  # 19 branches of OIB 43158005754 + TRNOVEC
    assert len(codes) == len(set(codes))
    # The second owner's branch is included.
    assert any("770677061_" in url for url in urls)
    # The real Bednja and Centrala files are there under their exact names.
    assert any(url.endswith(BEDNJA_ROBA) for url in urls)
    assert any(url.endswith(CENTRALA_ROBA) for url in urls)


# Synthetic page that carries no date section at all but still offers a
# "Starije" link: a walk that fails to stop when the requested date
# disappears would keep fetching and the fetch assertions catch it.
PAGE_NO_DATE_HTML = """
<html><body>
<h3 id="d-2026-12-06">Subota</h3>
<nav aria-label="Stranice"><a href="https://cjenik.ljekarna-vzz.hr?page=4">
Starije</a></nav>
</body></html>
"""


def test_get_index_merges_date_across_pages(monkeypatch):
    # Regression (Luna review round 1 on PR #462): the 2026-12-09 section
    # straddles the page-1/page-2 boundary — 6 branches on page 1, 14 on
    # page 2 (measured on the 2026-12-12 captures). The walk must merge
    # the date's files across EVERY page carrying it and stop only at the
    # first page that no longer carries the date: all 20 branches, and
    # exactly three index fetches.
    crawler = make_crawler()
    page1 = INDEX_HTML_FILE.read_text(encoding="utf-8")
    page2 = INDEX_PAGE2_FILE.read_text(encoding="utf-8")
    pages = {1: page1, 2: page2}
    fetched = []

    def fake_fetch(url, *args, **kwargs):
        fetched.append(url)
        # URL carries the page number; page 1 has no ?page= suffix.
        page = int(url.split("page=")[1]) if "page=" in url else 1
        return pages.get(page, PAGE_NO_DATE_HTML)

    monkeypatch.setattr(crawler, "fetch_text", fake_fetch)
    urls = crawler.get_index(datetime.date(2026, 12, 9))
    assert fetched == [
        VzzCrawler.INDEX_URL,
        "https://cjenik.ljekarna-vzz.hr?page=2",
        "https://cjenik.ljekarna-vzz.hr?page=3",
    ]
    codes = branch_codes(urls)
    assert len(codes) == 20  # every branch of the split date
    assert len(codes) == len(set(codes))


def test_get_index_walks_pagination(monkeypatch):
    # 2026-12-08 is published on page 2 only, so the walk must fetch page
    # 1 (date absent), then page 2 (date found), then page 3 (date gone)
    # to know the section ended: exactly three index fetches.
    crawler = make_crawler()
    page1 = INDEX_HTML_FILE.read_text(encoding="utf-8")
    page2 = INDEX_PAGE2_FILE.read_text(encoding="utf-8")
    pages = {1: page1, 2: page2}
    fetched = []

    def fake_fetch(url, *args, **kwargs):
        fetched.append(url)
        # URL carries the page number; page 1 has no ?page= suffix.
        page = int(url.split("page=")[1]) if "page=" in url else 1
        return pages.get(page, PAGE_NO_DATE_HTML)

    monkeypatch.setattr(crawler, "fetch_text", fake_fetch)
    urls = crawler.get_index(datetime.date(2026, 12, 8))
    assert fetched == [
        VzzCrawler.INDEX_URL,
        "https://cjenik.ljekarna-vzz.hr?page=2",
        "https://cjenik.ljekarna-vzz.hr?page=3",
    ]
    codes = branch_codes(urls)
    assert len(codes) == 20  # page 2's ROBA branches for 2026-12-08
    assert len(codes) == len(set(codes))


def test_get_index_cap_exhausted_with_date_present_blocks(monkeypatch):
    # Regression (Luna review round 2 on PR #462): when the page cap is
    # exhausted while the date section is STILL present on the last
    # fetched page, the collected list is partial. Fail closed: blocked
    # flag + CrawlerBlocked, never a silently partial day.
    crawler = make_crawler()
    monkeypatch.setattr(crawler, "MAX_INDEX_PAGES", 2)
    # The 2026-12-09 date section straddles pages 1-2; with the cap at 2
    # the walk cannot reach the page that would end the section, so the
    # date is still present when the cap is hit.
    page1 = INDEX_HTML_FILE.read_text(encoding="utf-8")
    page2 = INDEX_PAGE2_FILE.read_text(encoding="utf-8")
    pages = {1: page1, 2: page2}
    fetched = []

    def fake_fetch(url, *args, **kwargs):
        fetched.append(url)
        page = int(url.split("page=")[1]) if "page=" in url else 1
        return pages.get(page, PAGE_NO_DATE_HTML)

    monkeypatch.setattr(crawler, "fetch_text", fake_fetch)
    with pytest.raises(CrawlerBlocked, match="page cap"):
        crawler.get_index(datetime.date(2026, 12, 9))
    assert crawler.blocked
    assert len(fetched) == 2  # exactly the cap's worth of fetches


def test_get_index_no_date_across_all_pages(monkeypatch):
    # A date on no page at all is a format break (blocked + CrawlerBlocked).
    crawler = make_crawler()
    page1 = INDEX_HTML_FILE.read_text(encoding="utf-8")
    monkeypatch.setattr(crawler, "fetch_text", lambda url, **kw: page1)
    with pytest.raises(CrawlerBlocked):
        crawler.get_index(datetime.date(2020, 1, 1))
    assert crawler.blocked


def test_parse_index_no_files_for_date():
    crawler = make_crawler()
    html = INDEX_HTML_FILE.read_text(encoding="utf-8")
    with pytest.raises(ValueError, match="No price list found"):
        crawler.parse_index(html, datetime.date(2026, 1, 1))


def test_index_rejects_offhost_and_traversal():
    crawler = make_crawler()
    html = """
    <html><body>
    <h3 id="d-2026-12-11">Petak</h3>
    <ul>
      <li><a href="https://cjenik.ljekarna-vzz.hr/cjenici/2026-12-11/OK.CSV">ok</a></li>
      <li><a href="https://evil.example/cjenici/2026-12-11/OK.CSV">evil</a></li>
      <li><a href="/cjenici/2026-12-11/../../etc/passwd.CSV">traversal</a></li>
      <li><a href="https://cjenik.ljekarna-vzz.hr/admin/OK.CSV">admin</a></li>
    </ul>
    </body></html>
    """
    urls = crawler.parse_index(html, datetime.date(2026, 12, 11))
    assert urls == ["https://cjenik.ljekarna-vzz.hr/cjenici/2026-12-11/OK.CSV"]


def test_robustness_edge_cases():
    # A lowercase .csv extension and a duplicate link are both handled:
    # the extension match is case-insensitive and duplicates dedupe.
    crawler = make_crawler()
    html = """
    <html><body>
    <h3 id="d-2026-12-11">Petak</h3>
    <ul>
      <li><a href="https://cjenik.ljekarna-vzz.hr/cjenici/2026-12-11/A_001_ROBA_001_20261211_0658_11.12.2026_07-00.CSV">a</a></li>
      <li><a href="https://cjenik.ljekarna-vzz.hr/cjenici/2026-12-11/A_001_ROBA_001_20261211_0658_11.12.2026_07-00.CSV">a dup</a></li>
      <li><a href="https://cjenik.ljekarna-vzz.hr/cjenici/2026-12-11/B_002_ROBA_001_20261211_0658_11.12.2026_07-00.csv">lowercase ext</a></li>
    </ul>
    </body></html>
    """
    urls = crawler.parse_index(html, datetime.date(2026, 12, 11))
    assert len(urls) == 2


def test_request_delay():
    # Be polite: at least 1s between requests (guide edge case).
    assert VzzCrawler.REQUEST_DELAY == 1.0


def test_blocked_propagates(monkeypatch):
    crawler = make_crawler()

    def blocked(url, *args, **kwargs):
        raise CrawlerBlocked("403 from upstream")

    monkeypatch.setattr(crawler, "fetch_text", blocked)
    with pytest.raises(CrawlerBlocked):
        list(crawler.iter_stores(datetime.date(2026, 12, 11)))


def test_branch_download_failure_blocks(monkeypatch):
    # A branch file that fails after retries marks the chain incomplete:
    # the blocked flag plus CrawlerBlocked (cakovec pattern).
    crawler = make_crawler()
    html = INDEX_HTML_FILE.read_text(encoding="utf-8")
    monkeypatch.setattr(crawler, "fetch_text", lambda url, **kw: html)

    def blocked_binary(url, fp, **kw):
        raise CrawlerBlocked("403 from upstream")

    monkeypatch.setattr(crawler, "fetch_binary", blocked_binary)
    with pytest.raises(CrawlerBlocked):
        list(crawler.iter_stores(datetime.date(2026, 12, 11)))
    assert crawler.blocked


def test_index_without_links_marks_blocked(monkeypatch):
    # An index with no recognized price-list links is a format break, not
    # a normal gap: blocked flag plus CrawlerBlocked (cakovec pattern).
    crawler = make_crawler()
    monkeypatch.setattr(
        crawler, "fetch_text", lambda url, **kw: "<html><body></body></html>"
    )
    with pytest.raises(CrawlerBlocked):
        list(crawler.iter_stores(datetime.date(2026, 12, 11)))
    assert crawler.blocked


def test_registered_everywhere():
    from crawler.crawl import CRAWLERS
    from service.chain_categories import CHAIN_CATEGORIES
    from service.chain_names import CHAIN_DISPLAY_NAMES

    assert CRAWLERS["vzz"] is VzzCrawler
    assert CHAIN_CATEGORIES["vzz"] == "pharmacy"
    assert CHAIN_DISPLAY_NAMES["vzz"] == "Ljekarna Varaždinske županije"


def test_main_block_runs(monkeypatch, capsys):
    # The __main__ block must survive a blocked upstream without crashing.
    # runpy re-executes the module in a fresh namespace, so the patch goes
    # on the shared BaseCrawler.fetch_text (the same pattern as cakovec).
    def fake_fetch(self, url, encodings=None, prefix=None, attempts=None):
        raise CrawlerBlocked("403")

    monkeypatch.setattr(BaseCrawler, "fetch_text", fake_fetch)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", RuntimeWarning)
        runpy.run_module("crawler.store.vzz", run_name="__main__")
    out = capsys.readouterr().out
    assert "Chain incomplete" in out
