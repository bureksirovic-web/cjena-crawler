"""
Tests for the Ljekarne Prima Pharme adapter (bureksirovic-web/cjena-hr#429).

The parser test runs against tests/fixtures/primapharme/brodarice.xml, the
first complete <Artikl> of the real Put Brodarice 6 file published on
https://primapharme.hr/sidrene_cijene/ (downloaded 2026-12-11), wrapped in
the original root element. The remaining articles are identical in shape;
the fixture keeps the file to one row so the assertions stay readable.
"""

import datetime
from decimal import Decimal
from pathlib import Path

import pytest

from crawler.store.base import CrawlerBlocked
from crawler.store.primapharme import PrimapharmeCrawler

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "primapharme" / "brodarice.xml"

# The real file name as linked from the index page (?prikazi=<file>)
FILE_NAME = "28285339387_Ljekarna_Put-Brodarice-6_10_Roba_001_20261211_0757.xml"
# The file itself is served at the plain path, not through ?prikazi=
FILE_URL = f"https://primapharme.hr/sidrene_cijene/{FILE_NAME}"

INDEX_HTML = f"""
<html><body>
<a class="button primary" href="?prikazi={FILE_NAME}">Prikaži cjenik</a>
</body></html>
"""


@pytest.fixture(scope="module")
def crawler():
    return PrimapharmeCrawler()


def test_brodarice_xml_branch_and_prices(monkeypatch):
    """The guide's end-to-end case: index link, direct file fetch, one store,
    and the published values of its first article."""
    crawler = PrimapharmeCrawler()
    fetched: list[str] = []

    def fake_fetch_text(url, *args, **kwargs):
        assert url == "https://primapharme.hr/sidrene_cijene/"
        return INDEX_HTML

    def fake_fetch_binary(url, fp, *args, **kwargs):
        fetched.append(url)
        fp.write(FIXTURE.read_bytes())

    monkeypatch.setattr(crawler, "fetch_text", fake_fetch_text)
    monkeypatch.setattr(crawler, "fetch_binary", fake_fetch_binary)

    stores = list(crawler.iter_stores(datetime.date(2026, 12, 11)))

    # One store, fetched directly (not through the ?prikazi= view link)
    assert len(stores) == 1
    assert fetched == [FILE_URL]

    store = stores[0]
    assert store.chain == "primapharme"
    assert store.store_id == "10"
    assert store.city == "Split"
    assert store.street_address == "Put Brodarice 6"
    assert store.zipcode == "21000"
    # The census carries no coordinates for this chain; none are invented
    assert store.lat is None
    assert store.lon is None

    assert len(store.items) == 1
    product = store.items[0]
    assert product.product == "*ACIDOSALUS vaginalete a7 (NF)"
    assert product.product_id == "1114913"
    assert product.brand == "MARINA LAB"
    # EanBarkod wins over the leading-zero Barkod variant
    assert product.barcode == "3859891468027"
    assert product.price == Decimal("14.16")
    assert product.unit_price == Decimal("2.02")
    assert product.unit == "kom"
    assert product.anchor_price == Decimal("14.16")
    assert product.anchor_price_date == "2025-05-02"
    # PosebanOblikProdaje is "Ne": no promotion, availability unpublished
    assert product.special_price is None
    assert product.available is None


def test_parse_store_from_filename(crawler):
    store = crawler.parse_store_from_filename(FILE_URL)
    assert store is not None
    assert store.chain == "primapharme"
    assert store.store_id == "10"
    assert store.store_type == "pharmacy"
    assert store.city == "Split"
    assert store.street_address == "Put Brodarice 6"
    assert store.zipcode == "21000"

    # An unknown branch keeps the city the file name publishes and leaves
    # the postal code empty rather than guessing one
    unknown = crawler.parse_store_from_filename(
        "https://primapharme.hr/sidrene_cijene/"
        "28285339387_Ljekarna_Neka-Ulica-99_999_Roba_001_20261211_0700.xml"
    )
    assert unknown is not None
    assert unknown.store_id == "999"
    assert unknown.street_address == "Neka Ulica 99"
    assert unknown.city == ""
    assert unknown.zipcode == ""

    # A name that doesn't match at all is rejected, not guessed
    assert crawler.parse_store_from_filename("https://primapharme.hr/other.xml") is None


INDEX_MULTI = """
<html><body>
<a href="?prikazi=111_Ljekarna_A-1_01_Roba_001_20261211_0600.xml">a</a>
<a href="?prikazi=111_Ljekarna_A-1_01_Roba_001_20261211_0730.xml">b</a>
<a href="?prikazi=111_Ljekarna_A-1_01_Roba_001_20261210_0600.xml">c</a>
<a href="?prikazi=222_Ljekarna_B-2_02_Roba_001_20261211_0650.xml">d</a>
<a href="?prikazi=Ljekarna_C-3_03_001_20261211_061502.xml">e</a>
<a href="?prikazi=222_Ljekarna_B-2_02_001_20261211_065811_Usluge.xml">f</a>
<a href="?prikazi=../../etc/passwd.xml">g</a>
<a href="?prikazi=https://evil.example/x.xml">h</a>
</body></html>
"""


def test_parse_index_picks_latest_per_branch(crawler):
    urls = crawler.parse_index(INDEX_MULTI, datetime.date(2026, 12, 11))
    # One URL per branch for the date: branches 01, 02 and 03 (the old-
    # format file name with the six-digit time is a goods list too). Branch
    # 01 has two files for the date; the later publication wins. The
    # previous day's file, the _Usluge service list, traversal links and
    # foreign hosts are out.
    assert len(urls) == 3
    assert any(url.endswith("20261211_0730.xml") for url in urls)
    assert any(url.endswith("Ljekarna_C-3_03_001_20261211_061502.xml") for url in urls)
    assert not any("20261210" in url for url in urls)
    assert not any("Usluge" in url for url in urls)
    assert all("evil.example" not in url for url in urls)
    assert all(".." not in url for url in urls)
    assert all(url.startswith("https://primapharme.hr/sidrene_cijene/") for url in urls)


def test_parse_index_no_files_for_date(crawler):
    with pytest.raises(ValueError, match="No price list found"):
        crawler.parse_index(INDEX_MULTI, datetime.date(2026, 12, 12))


def test_parse_index_same_minute_later_timestamp_wins(crawler):
    # Luna review round 1 on PR #457: two files of the same branch in the
    # same minute must be ordered by the full timestamp, not by HHMM alone.
    # The later-published link wins whether the times are six digits
    # (061502 vs 061545) or mixed (a four-digit 0615 normalizes to 061500
    # and loses to 061502).
    html = """
    <html><body>
    <a href="?prikazi=333_Ljekarna_D-4_04_001_20261211_061545.xml">later</a>
    <a href="?prikazi=333_Ljekarna_D-4_04_001_20261211_061502.xml">earlier</a>
    </body></html>
    """
    urls = crawler.parse_index(html, datetime.date(2026, 12, 11))
    assert urls == [
        "https://primapharme.hr/sidrene_cijene/"
        "333_Ljekarna_D-4_04_001_20261211_061545.xml"
    ]

    html_mixed = """
    <html><body>
    <a href="?prikazi=444_Ljekarna_E-5_05_Roba_001_20261211_0615.xml">four-digit</a>
    <a href="?prikazi=444_Ljekarna_E-5_05_Roba_001_20261211_061502.xml">six-digit</a>
    </body></html>
    """
    urls_mixed = crawler.parse_index(html_mixed, datetime.date(2026, 12, 11))
    assert urls_mixed == [
        "https://primapharme.hr/sidrene_cijene/"
        "444_Ljekarna_E-5_05_Roba_001_20261211_061502.xml"
    ]


def test_barcode_precedence_and_chain_fallback(crawler):
    # A row with a valid EanBarkod keeps it even though Barkod carries a
    # leading zero; a row with only an invalid Barkod gets the chain SKU
    # fallback, leading zeros of the product id preserved.
    xml = FIXTURE.read_bytes().replace(b"<EanBarkod>3859891468027</EanBarkod>", b"")
    assert xml.count(b"<EanBarkod>") == 0
    store = crawler.parse_store_from_filename(FILE_URL)
    parsed = crawler.parse_xml(xml, store)
    assert parsed is not None
    product = parsed.items[0]
    # Barkod "03859891468027" is a valid 14-digit code and is kept as published
    assert product.barcode == "03859891468027"

    xml2 = (
        FIXTURE.read_bytes()
        .replace(b"<Barkod>03859891468027</Barkod>", b"<Barkod>12345</Barkod>")
        .replace(b"<EanBarkod>3859891468027</EanBarkod>", b"")
    )
    parsed2 = crawler.parse_xml(xml2, store)
    assert parsed2 is not None
    assert parsed2.items[0].barcode == "primapharme:1114913"


def test_blocked_propagates(monkeypatch):
    crawler = PrimapharmeCrawler()

    def blocked(url, *args, **kwargs):
        raise CrawlerBlocked("403 from upstream")

    monkeypatch.setattr(crawler, "fetch_text", blocked)
    with pytest.raises(CrawlerBlocked):
        list(crawler.iter_stores(datetime.date(2026, 12, 11)))


def test_registered_everywhere():
    from crawler.crawl import CRAWLERS
    from service.chain_categories import CHAIN_CATEGORIES
    from service.chain_names import CHAIN_DISPLAY_NAMES

    assert CRAWLERS["primapharme"] is PrimapharmeCrawler
    assert CHAIN_CATEGORIES["primapharme"] == "pharmacy"
    assert CHAIN_DISPLAY_NAMES["primapharme"] == "Ljekarne Prima Pharme"
    # The pre-existing prima_pharme chain (ljekarne-prima-farmacia.hr) is a
    # different chain and keeps its own registration.
    assert "prima_pharme" in CRAWLERS
    assert CRAWLERS["prima_pharme"] is not PrimapharmeCrawler


def test_request_delay():
    # Be polite: at least 1s between requests (guide edge case)
    assert PrimapharmeCrawler.REQUEST_DELAY == 1.0
