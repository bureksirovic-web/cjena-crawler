"""
Parser tests for the Big Bang adapter.

These run against two real downloaded Big Bang national price-list files
(2026-12-06 and 2026-12-07), trimmed to representative excerpts under
tests/fixtures/bigbang/. The excerpts preserve the source encoding (UTF-8),
delimiter (";"), RFC-4180 quoting and CRLF line endings, and include one row
of each kind the chain publishes: an EAN-only barcode row, a BARKOD-only
barcode row, an on-sale (DA) row, a comma-in-name row, a double-quote-in-name
row, a row with an empty anchor price, and one product whose sale ended
between the two days.

No network is touched: parse_csv is called directly on the fixture text.
"""

import datetime
from decimal import Decimal
from pathlib import Path

import httpx
import pytest

from crawler.store.base import CrawlerBlocked
from crawler.store.bigbang import BigBangCrawler

FIXTURE_DIR = Path(__file__).resolve().parents[2] / "fixtures" / "bigbang"
FIXTURE_06 = FIXTURE_DIR / "roba-20261206-excerpt.csv"
FIXTURE_07 = FIXTURE_DIR / "roba-20261207-excerpt.csv"

HEADER = (
    "NAZIV;SIFRA;MARKA;NETO_KOLICINA;JEDINICA_MJERE;MALOPRODAJNA_CIJENA;"
    "POSEBNI_OBLIK_PRODAJE;CIJENA_ZA_JEDINICU_MJERE;BARKOD;EAN_BARKOD;"
    "BAZNA_CIJENA"
)


@pytest.fixture
def crawler() -> BigBangCrawler:
    return BigBangCrawler()


def parse_fixture(path: Path, crawler: BigBangCrawler):
    return crawler.parse_csv(path.read_text(encoding="utf-8"), delimiter=";")


@pytest.mark.parametrize("fixture", [FIXTURE_06, FIXTURE_07])
def test_every_row_parses(fixture, crawler):
    """No row is dropped: the excerpt's 7 data rows all become products."""
    products = parse_fixture(fixture, crawler)
    assert len(products) == 7


@pytest.mark.parametrize("fixture", [FIXTURE_06, FIXTURE_07])
def test_price_is_parsed_as_decimal(fixture, crawler):
    products = parse_fixture(fixture, crawler)
    garmin = next(p for p in products if p.product_id == "20494969")
    assert garmin.price == Decimal("211.03")
    assert isinstance(garmin.price, Decimal)


@pytest.mark.parametrize("fixture", [FIXTURE_06, FIXTURE_07])
def test_unit_price_falls_back_to_price_when_empty(fixture, crawler):
    """CIJENA_ZA_JEDINICU_MJERE is empty in every row; unit_price == price."""
    products = parse_fixture(fixture, crawler)
    for p in products:
        assert p.unit_price == p.price


@pytest.mark.parametrize("fixture", [FIXTURE_06, FIXTURE_07])
def test_ean_only_barcode_row(fixture, crawler):
    """A row with only EAN_BARKOD populated still yields a real barcode."""
    products = parse_fixture(fixture, crawler)
    garmin = next(p for p in products if p.product_id == "20494969")
    # BARKOD empty, EAN_BARKOD populated -> barcode comes from EAN_BARKOD
    assert garmin.barcode == "0753759279646"


@pytest.mark.parametrize("fixture", [FIXTURE_06, FIXTURE_07])
def test_barkod_only_barcode_row(fixture, crawler):
    """A row with only BARKOD populated yields that barcode, not the EAN."""
    products = parse_fixture(fixture, crawler)
    demo = next(p for p in products if p.product_id == "5000195166")
    assert demo.barcode == "2010030084718"


@pytest.mark.parametrize("fixture", [FIXTURE_06, FIXTURE_07])
def test_no_synthetic_barcode_when_source_has_one(fixture, crawler):
    """Every real row carries BARKOD or EAN_BARKOD, so none is synthetic."""
    products = parse_fixture(fixture, crawler)
    assert not any(p.barcode.startswith("bigbang:") for p in products)


def test_synthetic_barcode_when_both_empty(crawler):
    """A row with neither barcode column falls back to <chain>:<product_id>."""
    row = "Test Proizvod;999;TESTBRAND;;kom;10.00;NE;;;;"
    products = crawler.parse_csv(f"{HEADER}\n{row}\n", delimiter=";")
    assert products[0].barcode == "bigbang:999"


@pytest.mark.parametrize("fixture", [FIXTURE_06, FIXTURE_07])
def test_on_sale_rows_get_special_price(fixture, crawler):
    """POSEBNI_OBLIK_PRODAJE=DA rows carry special_price == price."""
    products = parse_fixture(fixture, crawler)
    sale = [p for p in products if p.special_price is not None]
    assert sale, "expected at least one on-sale row in the excerpt"
    for p in sale:
        assert p.special_price == p.price


@pytest.mark.parametrize("fixture", [FIXTURE_06, FIXTURE_07])
def test_not_on_sale_rows_have_no_special_price(fixture, crawler):
    products = parse_fixture(fixture, crawler)
    ninja = next(p for p in products if p.product_id == "20421194")  # NE row
    assert ninja.special_price is None


def test_sale_end_between_days_is_reflected(crawler):
    """Anno 117 is on sale (DA) on 12-06 and off (NE) on 12-07."""
    d06 = {p.product_id: p for p in parse_fixture(FIXTURE_06, crawler)}
    d07 = {p.product_id: p for p in parse_fixture(FIXTURE_07, crawler)}
    anno = "5000075563"
    assert d06[anno].special_price == Decimal("29.99")  # DA on 12-06
    assert d06[anno].price == Decimal("29.99")
    assert d07[anno].special_price is None  # NE on 12-07
    assert d07[anno].price == Decimal("59.99")


@pytest.mark.parametrize("fixture", [FIXTURE_06, FIXTURE_07])
def test_availability_is_none(fixture, crawler):
    """The national file publishes no availability, so available is None."""
    products = parse_fixture(fixture, crawler)
    assert all(p.available is None for p in products)


@pytest.mark.parametrize("fixture", [FIXTURE_06, FIXTURE_07])
def test_anchor_price_parsed(fixture, crawler):
    products = parse_fixture(fixture, crawler)
    ninja = next(p for p in products if p.product_id == "5000119006")
    assert ninja.anchor_price == Decimal("349.99")
    assert ninja.price == Decimal("329.99")  # sale price below anchor


@pytest.mark.parametrize("fixture", [FIXTURE_06, FIXTURE_07])
def test_empty_anchor_price_is_none(fixture, crawler):
    products = parse_fixture(fixture, crawler)
    trimmer = next(p for p in products if p.product_id == "21343955")
    assert trimmer.anchor_price is None


@pytest.mark.parametrize("fixture", [FIXTURE_06, FIXTURE_07])
def test_anchor_price_date_is_none(fixture, crawler):
    """The BAZNA_CIJENA header states no date, so no row carries one."""
    products = parse_fixture(fixture, crawler)
    assert all(p.anchor_price_date is None for p in products)


@pytest.mark.parametrize("fixture", [FIXTURE_06, FIXTURE_07])
def test_special_sale_type_is_none(fixture, crawler):
    """Big Bang publishes no name for the form of sale."""
    products = parse_fixture(fixture, crawler)
    assert all(p.special_sale_type is None for p in products)


@pytest.mark.parametrize("fixture", [FIXTURE_06, FIXTURE_07])
def test_quoted_name_with_embedded_quote_is_unescaped(fixture, crawler):
    """RFC-4180 doubles the quote; the parser must unescape it to one."""
    products = parse_fixture(fixture, crawler)
    sbox = next(p for p in products if p.product_id == "21894422")
    assert '"' in sbox.product
    assert (
        sbox.product == 'SBOX Budget zidni stalak BL-3744F (32-75"/45kg/VESA 400x400)'
    )


@pytest.mark.parametrize("fixture", [FIXTURE_06, FIXTURE_07])
def test_comma_in_name_is_preserved(fixture, crawler):
    products = parse_fixture(fixture, crawler)
    roline = next(p for p in products if p.product_id == "20421194")
    assert "," in roline.product


@pytest.mark.parametrize("fixture", [FIXTURE_06, FIXTURE_07])
def test_required_text_fields(fixture, crawler):
    products = parse_fixture(fixture, crawler)
    for p in products:
        assert p.product  # name
        assert p.product_id
        assert p.brand
        assert p.unit == "kom"
        assert p.category == ""


def test_required_columns_present(crawler):
    """The real header satisfies every required column."""
    crawler.check_columns(HEADER.split(";"))


def test_missing_required_column_raises(crawler):
    with pytest.raises(ValueError, match="Missing required column"):
        crawler.check_columns(["NAZIV", "SIFRA"])


def test_row_with_missing_required_field_is_skipped(crawler):
    """parse_csv drops a row that lacks a required field instead of raising."""
    bad = ";;MARKA;;kom;10.00;NE;;;;"  # NAZIV and SIFRA empty
    products = crawler.parse_csv(f"{HEADER}\n{bad}\n", delimiter=";")
    assert products == []


def test_national_single_store_shape(crawler, monkeypatch):
    """iter_stores yields exactly one national store ("all"), with items."""
    fixture_text = FIXTURE_07.read_text(encoding="utf-8")
    csv_url = (
        "https://www.bigbang.hr/cjenici/datoteke/2026-12-07/"
        "35409850545_ZA_SVA_PRODAJNA_MJESTA_ROBA_000008_20261207_0500.csv"
    )

    def fake_get_index_links():
        return [csv_url]

    monkeypatch.setattr(crawler, "get_index_links", fake_get_index_links)

    def fake_fetch_text(url, **kwargs):
        assert url == csv_url
        return fixture_text

    monkeypatch.setattr(crawler, "fetch_text", fake_fetch_text)

    stores = list(crawler.iter_stores(datetime.date(2026, 12, 7)))
    assert len(stores) == 1
    store = stores[0]
    assert store.chain == "bigbang"
    assert store.store_id == "all"
    assert store.name == "Big Bang"
    assert store.store_type == "store"
    assert store.city == ""
    assert store.street_address == ""
    assert store.zipcode == ""
    assert len(store.items) == 7


def test_user_agent_is_a_browser_ua(crawler):
    """Cloudflare 403s the index for httpx's default UA; a browser UA is set."""
    assert crawler.client.headers["User-Agent"] == crawler.USER_AGENT
    assert "Mozilla" in crawler.USER_AGENT


def test_request_delay_is_at_least_two_seconds(crawler):
    """Politeness: at least 2 s between requests to the retailer."""
    assert crawler.REQUEST_DELAY >= 2.0


def test_index_403_raises_blocked(crawler):
    """
    A Cloudflare 403 on the index ends the crawl as CrawlerBlocked, not a
    swallowed per-store error, so crawl_chain reports the chain as blocked.
    """

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/cjenici/":
            return httpx.Response(403, headers={"server": "cloudflare"})
        return httpx.Response(200, text="")

    crawler.client = httpx.Client(transport=httpx.MockTransport(handler))
    crawler.REQUEST_DELAY = 0.0

    with pytest.raises(CrawlerBlocked):
        crawler.get_index_links()
    assert crawler.blocked
