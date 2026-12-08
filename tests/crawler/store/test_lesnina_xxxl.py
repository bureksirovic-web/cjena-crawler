"""
Parser tests for the Lesnina XXXL adapter (cjena-hr#542).

These run against two real downloaded Lesnina price-list files:
the 2026-12-07 store file (KC/Cakovec, "Bazna cijena" anchor column) and
the 2026-11-10 webshop file (XL/Ivanja Reka, "Sidrena cijena" anchor
column, the pre-2026-12-02 header). Both are trimmed to representative
excerpts under tests/fixtures/lesnina_xxxl/ (the full files are ~17 MB);
the excerpts preserve the source encoding (UTF-8, no BOM), the ";"
delimiter and the raw rows verbatim, and include one row of every kind the
chain publishes: a plain row, a DA sale row with anchor, a DA sale row with
empty anchor, an empty-barcode row, an all-zeros-barcode row, and rows with
non-empty unit values (m, l, KG, m², KPU).

No network is touched: parse_csv is called directly on the fixture text,
and the index/store tests use httpx MockTransport.
"""

import datetime
from decimal import Decimal
from pathlib import Path

import httpx
import pytest

from crawler.store.lesnina_xxxl import LesninaXxxlCrawler

FIXTURE_DIR = Path(__file__).resolve().parents[2] / "fixtures" / "lesnina_xxxl"
FIXTURE_NEW = FIXTURE_DIR / "lesnina-20261207-KC-excerpt.csv"
FIXTURE_OLD = FIXTURE_DIR / "lesnina-20261110-XL-webshop-excerpt.csv"

HEADER_NEW = (
    "Naziv proizvoda;Šifra;Marka;Jedinica mjere;"
    "Cijena za jedinicu mjere (ako je primjenjivo);Maloprodajna cijena;"
    "Poseban oblik prodaje (DA/NE);Naziv posebnog oblika prodaje;"
    "Bazna cijena;Barkod (ako ima);Dostupnost (dostupan ili nedostupan)"
)
HEADER_OLD = HEADER_NEW.replace("Bazna cijena", "Sidrena cijena")


@pytest.fixture
def crawler() -> LesninaXxxlCrawler:
    return LesninaXxxlCrawler()


def parse_fixture(path: Path, crawler: LesninaXxxlCrawler):
    # The published files are UTF-8 without BOM, semicolon-separated.
    return crawler.parse_csv(path.read_text(encoding="utf-8"), delimiter=";")


@pytest.mark.parametrize(
    "fixture,header",
    [(FIXTURE_NEW, HEADER_NEW), (FIXTURE_OLD, HEADER_OLD)],
    ids=["new-20261207", "old-20261110"],
)
def test_every_row_parses(fixture, header, crawler):
    """No row is dropped: the excerpt's data rows all become products."""
    text = fixture.read_text(encoding="utf-8")
    assert text.splitlines()[0] == header
    products = crawler.parse_csv(text, delimiter=";")
    assert len(products) == len(text.splitlines()) - 1
    for product in products:
        assert product.product_id
        assert product.product


@pytest.mark.parametrize("fixture", [FIXTURE_NEW, FIXTURE_OLD], ids=["new", "old"])
def test_price_and_unit_price(fixture, crawler):
    """Every row has a published price, parsed as a 2-decimal Decimal."""
    products = parse_fixture(fixture, crawler)
    for product in products:
        assert product.price is not None
        assert product.price > 0
        assert product.price == product.price.quantize(Decimal("0.01"))
        # The unit price column is published for every row; when it is
        # empty the base fallback sets unit_price = price.
        assert product.unit_price is not None


def test_unit_price_fallback_to_price(crawler):
    """A row whose unit price column is empty gets unit_price = price."""
    text = HEADER_NEW + "\nTEST ARTIKL;123;;;  ;45.00;NE;;45.00;111;nedostupno\n"
    products = crawler.parse_csv(text, delimiter=";")
    assert products[0].price == Decimal("45.00")
    assert products[0].unit_price == Decimal("45.00")


@pytest.mark.parametrize("fixture", [FIXTURE_NEW, FIXTURE_OLD], ids=["new", "old"])
def test_barcode_handling(fixture, crawler):
    """Published barcodes are kept; empty ones get the synthetic code.

    The all-zeros placeholder 0000000000000 is kept as published: the
    importer documents all-zeros as a degenerate code, not restricted.
    """
    products = parse_fixture(fixture, crawler)
    published = [p for p in products if not p.barcode.startswith("lesnina_xxxl:")]
    assert published, "the excerpt must contain rows with a real barcode"
    for product in published:
        assert product.barcode.isdigit()
    synthetic = [p for p in products if p.barcode.startswith("lesnina_xxxl:")]
    for product in synthetic:
        assert product.barcode == f"lesnina_xxxl:{product.product_id}"
    zeros = [p for p in products if p.barcode == "0" * 13]
    assert zeros, "the excerpt must contain an all-zeros-barcode row"


def test_zero_barcode_kept_as_published(crawler):
    """0000000000000 is kept verbatim, not replaced by a synthetic code."""
    text = (
        HEADER_NEW + "\nTEST ARTIKL;123;;;;45.00;NE;;45.00;0000000000000;nedostupno\n"
    )
    products = crawler.parse_csv(text, delimiter=";")
    assert products[0].barcode == "0" * 13


@pytest.mark.parametrize("fixture", [FIXTURE_NEW, FIXTURE_OLD], ids=["new", "old"])
def test_sale_flag_and_special_price(fixture, crawler):
    """DA rows get special_price = price and the published sale name."""
    products = parse_fixture(fixture, crawler)
    sale = [p for p in products if p.special_price is not None]
    assert sale, "the excerpt must contain DA rows"
    for product in sale:
        assert product.special_price == product.price
    # Every sale row of both measured full files names its sale form;
    # "Akcija" in every row measured.
    for product in sale:
        assert product.special_sale_type == "Akcija"
    nonsale = [p for p in products if p.special_price is None]
    for product in nonsale:
        assert product.special_sale_type is None


def test_anchor_price_and_date(crawler):
    """The anchor column is read under both names; no date is published."""
    new_text = HEADER_NEW + "\nA;1;;;10.00;10.00;NE;;20.00;111;nedostupno\n"
    old_text = HEADER_OLD + "\nA;1;;;10.00;10.00;NE;;20.00;111;nedostupno\n"
    for text in (new_text, old_text):
        products = crawler.parse_csv(text, delimiter=";")
        assert products[0].price == Decimal("10.00")
        assert products[0].anchor_price == Decimal("20.00")
        # Neither header states a date for the anchor price.
        assert products[0].anchor_price_date is None


def test_missing_anchor_column_is_fatal(crawler):
    """A file whose anchor column is gone is a breaking format change."""
    header = HEADER_NEW.replace(";Bazna cijena", "")
    text = header + "\nA;1;;;10.00;NE;;;111;nedostupno\n"
    with pytest.raises(ValueError, match="Missing required column"):
        crawler.parse_csv(text, delimiter=";")


@pytest.mark.parametrize("fixture", [FIXTURE_NEW, FIXTURE_OLD], ids=["new", "old"])
def test_availability_published(fixture, crawler):
    """Both files publish the availability flag for every row."""
    products = parse_fixture(fixture, crawler)
    assert all(p.available is True or p.available is False for p in products)
    assert any(p.available is True for p in products)
    assert any(p.available is False for p in products)


def test_unit_published_as_is(crawler):
    """Unit values pass through unchanged; an empty unit is kept empty."""
    text = (
        HEADER_NEW + "\nA;1;;m;1.00;1.00;NE;;1.00;111;nedostupno\n"
        "B;2;;;2.00;2.00;NE;;2.00;222;nedostupno\n"
    )
    products = crawler.parse_csv(text, delimiter=";")
    assert products[0].unit == "m"
    assert products[1].unit == ""


def test_chain_and_base_url():
    assert LesninaXxxlCrawler.CHAIN == "lesnina_xxxl"
    assert LesninaXxxlCrawler.BASE_URL == "https://www.xxxlesnina.hr"
    assert LesninaXxxlCrawler.INDEX_URL.endswith("/cjenici/")


# --- filename parsing -----------------------------------------------------


NEW_STYLE = (
    "36998794856_prodavaonica_Lesnina_Globetka_BB_40000_Cakovec_KC_"
    "0001_20261207_203008.csv"
)
OLD_STYLE = "prodavaonica_Lesnina_Jablanova_19_31000_Osijek_KI_0001_20261117_155541.csv"
WEBSHOP_STYLE = (
    "36998794856_webshop_Lesnina_Slavonska_avenija_106_10373_Ivanja_"
    "Reka_XL_0001_20261207_203008.csv"
)
SERVICES_STYLE = (
    "-36998794856_Lesnina_usluge_ZA_SVA_PRODAJNA_MJESTA_0001_20261130_0800.csv"
)


def test_store_info_new_style():
    store = LesninaXxxlCrawler.parse_store_info(NEW_STYLE)
    assert store is not None
    assert store.store_id == "KC"
    assert store.store_type == "store"
    assert store.street_address == "Globetka BB"
    assert store.zipcode == "40000"
    assert store.city == "Cakovec"
    assert store.chain == "lesnina_xxxl"


def test_store_info_old_style():
    store = LesninaXxxlCrawler.parse_store_info(OLD_STYLE)
    assert store is not None
    assert store.store_id == "KI"
    assert store.city == "Osijek"
    assert store.zipcode == "31000"


def test_store_info_webshop():
    store = LesninaXxxlCrawler.parse_store_info(WEBSHOP_STYLE)
    assert store is not None
    assert store.store_id == "XL"
    assert store.store_type == "webshop"


def test_services_files_excluded():
    """The services lists carry no product identity; the pattern skips them."""
    assert LesninaXxxlCrawler.parse_store_info(SERVICES_STYLE) is None


# --- index parsing (offline, MockTransport) --------------------------------


INDEX_HTML = """<html><body><h1>Index of /cjenici/</h1><hr><pre>
<a href="36998794856_prodavaonica_Lesnina_Globetka_BB_40000_Cakovec_KC_0001_20261207_203008.csv">..</a>
<a href="36998794856_prodavaonica_Lesnina_Globetka_BB_40000_Cakovec_KC_0001_20261206_203007.csv">..</a>
<a href="36998794856_prodavaonica_Lesnina_Globetka_BB_40000_Cakovec_KC_0001_20261207_203005.csv">..</a>
<a href="-36998794856_Lesnina_usluge_ZA_SVA_PRODAJNA_MJESTA_0001_20261130_0800.csv">..</a>
</pre></body></html>"""


def make_offline_crawler(crawler: LesninaXxxlCrawler) -> LesninaXxxlCrawler:
    crawler.client = httpx.Client(
        transport=httpx.MockTransport(
            lambda request: httpx.Response(200, text=INDEX_HTML, request=request)
        )
    )
    return crawler


def test_get_index_latest_upload_wins(crawler):
    """A store re-uploaded twice in one day contributes only the latest.

    The URL must keep the /cjenici/ directory: the same file name without
    it falls through to the webshop SPA (200 + HTML).
    """
    crawler = make_offline_crawler(crawler)
    urls = crawler.get_index(datetime.date(2026, 12, 7))
    assert urls == [
        "https://www.xxxlesnina.hr/cjenici/36998794856_prodavaonica_Lesnina_"
        "Globetka_BB_40000_Cakovec_KC_0001_20261207_203008.csv"
    ]


def test_get_index_no_file_for_date(crawler):
    crawler = make_offline_crawler(crawler)
    with pytest.raises(ValueError, match="No Lesnina price lists"):
        crawler.get_index(datetime.date(2026, 12, 1))


def test_get_store_prices_parses_and_builds_store(crawler):
    """The store identity comes from the file name; items are parsed."""
    csv_text = HEADER_NEW + "\nTEST ARTIKL;123;;;;10.00;NE;;10.00;111;dostupno\n"

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=csv_text, request=request)

    crawler.client = httpx.Client(transport=httpx.MockTransport(handler))
    url = (
        "https://www.xxxlesnina.hr/cjenici/36998794856_prodavaonica_Lesnina_"
        "Globetka_BB_40000_Cakovec_KC_0001_20261207_203008.csv"
    )
    store = crawler.get_store_prices(url)
    assert store is not None
    assert store.chain == "lesnina_xxxl"
    assert store.store_id == "KC"
    assert len(store.items) == 1
    assert store.items[0].price == Decimal("10.00")


def test_html_response_is_not_parsed_as_csv(crawler):
    """The SPA catch-all answers 200 + HTML for wrong URLs; skip it."""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, text="<!doctype html><html><head></head></html>", request=request
        )

    crawler.client = httpx.Client(transport=httpx.MockTransport(handler))
    url = (
        "https://www.xxxlesnina.hr/cjenici/36998794856_prodavaonica_Lesnina_"
        "Globetka_BB_40000_Cakovec_KC_0001_20261207_203008.csv"
    )
    assert crawler.get_store_prices(url) is None


def test_get_store_prices_403_retried_not_banned(crawler):
    """A Cloudflare challenge 403 is retried as a rate limit, not a ban.

    The per-store guard turns the exhausted retries into a None store (the
    chain keeps its other stores); what matters here is that the crawler is
    not flagged as blocked.
    """

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(403, request=request)

    crawler.client = httpx.Client(transport=httpx.MockTransport(handler))
    crawler.MAX_RETRIES = 1
    url = (
        "https://www.xxxlesnina.hr/36998794856_prodavaonica_Lesnina_"
        "Globetka_BB_40000_Cakovec_KC_0001_20261207_203008.csv"
    )
    assert crawler.get_store_prices(url) is None
    assert crawler.blocked is False


def test_browser_user_agent_set(crawler):
    assert crawler.client.headers["User-Agent"] == crawler.USER_AGENT
    assert "Mozilla" in crawler.client.headers["User-Agent"]


def test_request_delay_politeness(crawler):
    assert crawler.REQUEST_DELAY >= 2.0
