"""Tests for the Ljekarne Dvoržak adapter (bureksirovic-web/necesrazbojnice-crawler#443).

The parser tests run against the REAL published XML sample saved by the
census verification on 2026-12-11
(verify/samples/ljekarne-dvorzak.hr.txt, a 2 KB range fetch of
https://www.ljekarne-dvorzak.hr/wp-content/uploads/ji-cjenici/3%20-%20Zagreb%20Pre%C4%8Dko/21981372220_003_SLAVENSKOG610000ZAGREBHRVATSKA_002_ROBA_0009_20261211_0700.xml).

The capture is truncated mid-element by the range fetch: the .txt ends at
"<N" and the verify.json head excerpt ends at "<SidrenaMPC>60.75000". The
fixture tests/fixtures/dvorzak/precko-20261211.xml closes the document
using only values from those two real captures (Naziv, Raspolozivo and the
SidrenaMPC prefix come from verify/verify.json); no price, EAN or date is
invented. The raw capture is kept at evidence/dvorzak/sample-raw-capture.txt.

The index-page and network paths are mocked; no test touches the network.
Index-link siblings in the parse-index tests are labelled test scaffolding:
they are derived from the real file-name grammar to exercise the selection
rules (stale editions, duplicate times, off-chain hosts), because the rig
cannot resolve ljekarne-dvorzak.hr to fetch the real archive page.
"""

import datetime
from decimal import Decimal
from pathlib import Path
from urllib.parse import unquote, urlsplit

import pytest

from common.barcodes import is_valid_ean
from crawler.cli.daily import EXPECTED
from crawler.crawl import CRAWLERS
from crawler.store.dvorzak import DvorzakCrawler
from service.chain_categories import CHAIN_CATEGORIES
from service.chain_names import CHAIN_DISPLAY_NAMES

FIXTURE = (
    Path(__file__).resolve().parent / "fixtures" / "dvorzak" / "precko-20261211.xml"
)

# The real file URL from the census (price_list_sources.csv), percent-encoded
# directory included.
REAL_URL = (
    "https://www.ljekarne-dvorzak.hr/wp-content/uploads/ji-cjenici/"
    "3%20-%20Zagreb%20Pre%C4%8Dko/"
    "21981372220_003_SLAVENSKOG610000ZAGREBHRVATSKA_002_ROBA_0009_"
    "20261211_0700.xml"
)


@pytest.fixture(scope="module")
def crawler():
    return DvorzakCrawler()


def test_chain_and_index_url():
    assert DvorzakCrawler.CHAIN == "dvorzak"
    assert DvorzakCrawler.INDEX_URL == "https://www.ljekarne-dvorzak.hr/arhiva-cjenika/"


def test_polite_throttle_and_chain_id_rules(crawler):
    # Edge case: throttle every request at least one second apart.
    assert crawler.REQUEST_DELAY >= 1.0
    # Edge case (#416): the feed's ID column feeds the barcode synthesis.
    assert crawler.USE_CHAIN_ID_FOR_INVALID_GTIN is True


# --- real-sample parsing --------------------------------------------------


def test_precko_xml_product(crawler):
    """The guide's required test: the closed Cjenik/Artikal fixture yields
    exactly one product with the values the chain publishes."""
    products = crawler.parse_xml_content(FIXTURE.read_bytes())
    assert len(products) == 1
    product = products[0]
    assert product.product_id == "5"
    assert product.barcode == "3838702109977"
    assert product.product == "KOP.KLOMPE 2202 br.37 BIJELE"
    assert product.unit == "par"
    assert product.price == Decimal("60.75")
    assert product.available is False


def test_anchor_price_and_iso_timestamp_normalized(crawler):
    """SidrenaMPC is the NN 132/2026 anchor price; DatumSidreneCijene is
    published as an ISO timestamp ("2026-09-10T00:00:00") and must be
    normalized to the date part before parsing (edge case)."""
    product = crawler.parse_xml_content(FIXTURE.read_bytes())[0]
    assert product.anchor_price == Decimal("60.75")
    assert product.anchor_price_date == "2026-09-10"


def test_unit_price_falls_back_to_price(crawler):
    # The feed publishes no unit price; the base contract fills it with the
    # retail price. The unit itself is published ("par").
    product = crawler.parse_xml_content(FIXTURE.read_bytes())[0]
    assert product.unit_price == product.price
    assert product.unit == "par"


def test_published_barcode_is_valid_ean_and_kept(crawler):
    product = crawler.parse_xml_content(FIXTURE.read_bytes())[0]
    assert is_valid_ean(product.barcode)


def test_invalid_barcode_synthesized_from_chain_id(crawler):
    # Scaffolding row (parser behavior, not published data): a non-GTIN
    # barcode is replaced by the dvorzak:<ID> synthesis (#416).
    element = (
        b"<Artikal><Barkod>INTERNAL-1</Barkod><ID>9</ID>"
        b"<Naziv>Sintetika</Naziv><MPC>1.00</MPC></Artikal>"
    )
    root = (
        b'<Cjenik xmlns:i="http://www.w3.org/2001/XMLSchema-instance">'
        + element
        + b"</Cjenik>"
    )
    products = crawler.parse_xml_content(root)
    assert len(products) == 1
    assert products[0].barcode == "dvorzak:9"


def test_missing_required_tag_abandons_file(crawler):
    # A file whose first article lacks the retail price tag is a format
    # break: check_xml_columns abandons it instead of raising per row.
    root = (
        b'<Cjenik xmlns:i="http://www.w3.org/2001/XMLSchema-instance">'
        b"<Artikal><ID>5</ID><Naziv>Bez cijene</Naziv></Artikal>"
        b"</Cjenik>"
    )
    with pytest.raises(ValueError):
        crawler.parse_xml_content(root)


# --- store metadata from the file name ------------------------------------


def test_parse_store_from_filename(crawler):
    store = crawler.parse_store_from_filename(REAL_URL)
    assert store is not None
    assert store.chain == "dvorzak"
    # The branch code is preserved as published, leading zeros included.
    assert store.store_id == "003"
    assert store.store_type == "pharmacy"
    assert "Dvoržak" in store.name
    # The address blob SLAVENSKOG610000ZAGREBHRVATSKA decodes to the census
    # address "Slavenskog 6, 10000 Zagreb" (pharmacies.csv).
    assert store.street_address == "Slavenskog 6"
    assert store.city == "Zagreb"
    assert store.zipcode == "10000"
    # No coordinate is invented from the file name (issue #93).
    assert store.lat is None
    assert store.lon is None


def test_percent_encoded_path_is_decodable(crawler):
    # Edge case: decode percent-encoded paths. The directory segment
    # "3%20-%20Zagreb%20Pre%C4%8Dko" is "3 - Zagreb Prečko".
    path = urlsplit(REAL_URL).path
    assert "Pre%C4%8Dko" in path
    assert unquote(path).endswith(
        "Zagreb Prečko/21981372220_003_SLAVENSKOG610000"
        "ZAGREBHRVATSKA_002_ROBA_0009_20261211_0700.xml"
    )
    # The store still parses from the encoded URL as published.
    assert crawler.parse_store_from_filename(REAL_URL) is not None


def test_parse_store_rejects_unknown_filename_shape(crawler):
    assert (
        crawler.parse_store_from_filename(
            "https://www.ljekarne-dvorzak.hr/x/cjenik.xml"
        )
        is None
    )


# --- index page: link selection -------------------------------------------


def test_parse_index_selects_requested_date_latest_per_branch(crawler):
    """Only ROBA files for the requested date are selected; a branch with
    several editions for the date keeps the one published last; stale
    editions and non-ROBA files are rejected (edge cases). The real link
    is the census URL; the siblings are labelled scaffolding derived from
    the real file-name grammar."""
    html = "\n".join(
        [
            # Real link (census URL), published 07:00 on 2026-12-11.
            f'<a href="{REAL_URL}">2026-12-11 07:00</a>',
            # Scaffolding: same branch, earlier edition of the same date.
            '<a href="https://www.ljekarne-dvorzak.hr/wp-content/uploads/'
            "ji-cjenici/3%20-%20Zagreb%20Pre%C4%8Dko/"
            "21981372220_003_SLAVENSKOG610000ZAGREBHRVATSKA_002_ROBA_0008_"
            '20261211_0600.xml">stale edition</a>',
            # Scaffolding: same branch, yesterday's list.
            '<a href="https://www.ljekarne-dvorzak.hr/wp-content/uploads/'
            "ji-cjenici/3%20-%20Zagreb%20Pre%C4%8Dko/"
            "21981372220_003_SLAVENSKOG610000ZAGREBHRVATSKA_002_ROBA_0007_"
            '20261210_0700.xml">yesterday</a>',
            # Scaffolding: non-ROBA goods list for the requested date.
            '<a href="https://www.ljekarne-dvorzak.hr/wp-content/uploads/'
            "ji-cjenici/3%20-%20Zagreb%20Pre%C4%8Dko/"
            "21981372220_003_SLAVENSKOG610000ZAGREBHRVATSKA_002_USLUGE_0007_"
            '20261211_0700.xml">services</a>',
            # Off-chain link: must be ignored even though the file name fits.
            '<a href="https://evil.example.com/x/'
            "21981372220_004_SOME_10000_SOMEHRVATSKA_002_ROBA_0001_"
            '20261211_0700.xml">off chain</a>',
        ]
    )
    entries = crawler.parse_index(html, datetime.date(2026, 12, 11))
    assert len(entries) == 1
    url, store = entries[0]
    assert url == REAL_URL
    assert store.store_id == "003"


def test_parse_index_raises_when_date_not_published(crawler):
    html = f'<a href="{REAL_URL}">list</a>'
    with pytest.raises(ValueError):
        crawler.parse_index(html, datetime.date(2026, 12, 10))


# --- end-to-end with mocked network ---------------------------------------


def test_iter_stores_yields_store_with_products_and_provenance(monkeypatch):
    crawler = DvorzakCrawler()
    index_html = f'<a href="{REAL_URL}">list</a>'
    fixture_bytes = FIXTURE.read_bytes()

    def fake_fetch_text(url, **kwargs):
        assert url == DvorzakCrawler.INDEX_URL
        return index_html

    def fake_fetch_binary(url, fp, **kwargs):
        assert url == REAL_URL
        fp.write(fixture_bytes)

    monkeypatch.setattr(crawler, "fetch_text", fake_fetch_text)
    monkeypatch.setattr(crawler, "fetch_binary", fake_fetch_binary)

    stores = list(crawler.iter_stores(datetime.date(2026, 12, 11)))
    assert len(stores) == 1
    store = stores[0]
    assert store.chain == "dvorzak"
    assert store.store_id == "003"
    assert len(store.items) == 1
    product = store.items[0]
    assert product.product_id == "5"
    # Per-price provenance (#581): the date in the file name, the URL and
    # the file name it was downloaded from. Never guessed.
    assert product.published_date == datetime.date(2026, 12, 11)
    assert product.source_url == REAL_URL
    assert product.source_file == REAL_URL.rsplit("/", 1)[-1]


def test_iter_stores_failed_download_skips_file_not_chain(monkeypatch, caplog):
    crawler = DvorzakCrawler()
    index_html = f'<a href="{REAL_URL}">list</a>'

    def fake_fetch_text(url, **kwargs):
        return index_html

    def broken_fetch_binary(url, fp, **kwargs):
        raise OSError("connection reset")

    monkeypatch.setattr(crawler, "fetch_text", fake_fetch_text)
    monkeypatch.setattr(crawler, "fetch_binary", broken_fetch_binary)

    stores = list(crawler.iter_stores(datetime.date(2026, 12, 11)))
    assert stores == []
    assert crawler.blocked is False


# --- registration ----------------------------------------------------------


def test_registration_and_service_entries():
    assert CRAWLERS["dvorzak"] is DvorzakCrawler
    assert CHAIN_DISPLAY_NAMES["dvorzak"] == "Ljekarne Dvoržak"
    assert CHAIN_CATEGORIES["dvorzak"] == "pharmacy"
    # Every chain in CRAWLERS needs an EXPECTED entry; this lane adds it as
    # a documented lower bound until a full run measures the counts.
    assert "dvorzak" in EXPECTED
    assert len(EXPECTED["dvorzak"]) == 3
