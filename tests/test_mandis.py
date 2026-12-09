"""Tests for the Mandis Pharm Ljekarne adapter (issue #970).

Parser tests run against REAL published files saved under
evidence/mandis-970/ (downloaded 2026-12-09 from
https://mandispharmljekarne.hr/cjenici-poslovnica/?pricelist_date=2026-12-08),
so the maps are pinned to what the chain actually publishes: UTF-8
without BOM, CRLF, ";" delimiter, dot decimal prices, the bazna_cijena
anchor column and the poseban_oblik_prodaje sale flag (published empty
on every measured row). The services fixture documents why the adapter
filters kind=products: the file lacks the required product columns.

The index-page and network paths are mocked; no test touches the
network. The index fixture is the verbatim page of 2026-12-08 (31 goods
links + 8 services links); the second index fixture is the page of a
date with no files (the chain only knows the last 30 days).
"""

import csv
import datetime
import re
import runpy
from decimal import Decimal
from io import StringIO
from pathlib import Path
from unittest.mock import patch

import pytest

from crawler.store.base import BaseCrawler
from crawler.store.mandis import MandisPharmCrawler
from crawler.store.models import Store

EVIDENCE = Path(__file__).resolve().parents[1] / "evidence" / "mandis-970"

INDEX_HTML = (EVIDENCE / "index-20261208.html").read_text(encoding="utf-8")
INDEX_NOFILES_HTML = (EVIDENCE / "index-nofiles-20261220.html").read_text(
    encoding="utf-8"
)

BRANCH_002_CSV = (EVIDENCE / "branch-002-products-20261208.csv").read_text(
    encoding="utf-8-sig"
)
WEB_090_CSV = (EVIDENCE / "branch-090-web-products-20261208.csv").read_text(
    encoding="utf-8-sig"
)
SERVICES_016_CSV = (EVIDENCE / "branch-016-services-20261208.csv").read_text(
    encoding="utf-8-sig"
)

# The published file name of branch 002, from the index fixture.
FILE_002 = (
    "07406857929_S-GAJ_SAVSKI-GAJ-IX-PUT-2A-10000-ZAGREB_002_ROBA_001_20261208_0800.CSV"
)
# The WEB entry's file name carries no address slug.
FILE_WEB = "07406857929_WEB_090_ROBA_001_20261208_0800.CSV"

# Minimal product row with a synthetic EAN (repo convention), used to
# prove which links get downloaded without parsing a real price file.
SYNTHETIC_CSV = (
    "naziv;sifra;marka;neto_kolicina;jedinica_mjere;maloprodajna_cijena;"
    "poseban_oblik_prodaje;cijena_za_jedinicu_mjere;barkod;ean_barkod;"
    "bazna_cijena\r\n"
    "Testni Artikal;T001;Testmarka;1.0;KOM;9.99;;9.99;9999999999991;;9.99\r\n"
)


@pytest.fixture(scope="module")
def crawler():
    return MandisPharmCrawler()


def raw_rows(text):
    return list(csv.DictReader(StringIO(text), delimiter=";"))


def test_chain_and_index_url():
    assert MandisPharmCrawler.CHAIN == "mandis"
    assert MandisPharmCrawler.INDEX_URL == (
        "https://mandispharmljekarne.hr/cjenici-poslovnica/"
    )


def test_parse_products_fixture_002(crawler):
    # Measured 2026-12-09 on the verbatim file: 8,865 data rows, one of
    # them a 0.00 price (not for sale), so 8,864 products are kept.
    products = crawler.parse_csv(BRANCH_002_CSV, delimiter=";")
    assert len(products) == 8_864

    for product in products:
        assert product.product
        assert product.product_id
        # Every kept row has a positive price; the unit price is published
        # on most rows, and the base fallback covers the empty ones.
        assert product.price is not None and product.price > 0
        assert product.unit_price is not None and product.unit_price > 0
        # Rows without a published barcode get the chain-ID fallback.
        assert product.barcode
        # No column states the anchor date (issue #507/#509 mapping).
        assert product.anchor_price_date is None
        # The file publishes no availability column: absence must not be
        # read as "unavailable" (NN 101/2026, issue #509).
        assert product.available is None
        # "poseban_oblik_prodaje" is empty on every measured row.
        assert product.special_price is None
        assert product.special_sale_type is None

    # The first data row, verbatim: name, code, brand, quantity, unit,
    # price, unit price, barcode, anchor price.
    first = products[0]
    assert first.product == "*CERAVE ADVANCE REPAIR MAST 50ML -30%"
    assert first.product_id == "C055754"
    assert first.brand == "Loreal"
    assert first.quantity == "0.05"
    assert first.unit == "L"
    assert first.price == Decimal("10.64")
    assert first.unit_price == Decimal("212.80")
    assert first.barcode == "5905076892687"
    assert first.anchor_price == Decimal("10.64")


def test_parse_web_fixture_090(crawler):
    # The WEB entry is the chain's online assortment list: 14 rows, all
    # with a price, no address in the file name.
    products = crawler.parse_csv(WEB_090_CSV, delimiter=";")
    assert len(products) == 14
    assert all(product.price > 0 for product in products)


def test_services_fixture_lacks_product_columns(crawler):
    # The services file publishes a four-column shape without a product
    # code; parsing it as a product list must fail loudly (the adapter
    # never requests kind=services).
    with pytest.raises(ValueError, match="Missing required column"):
        crawler.parse_csv(SERVICES_016_CSV, delimiter=";")


def test_keep_row_skips_zero_price():
    # The one 0.00 row of the 002 file is a free item, not for sale;
    # an empty price is no price information at all.
    crawler = MandisPharmCrawler()
    assert crawler.keep_row({"maloprodajna_cijena": "0.00"}) is False
    assert crawler.keep_row({"maloprodajna_cijena": ""}) is False
    assert crawler.keep_row({"maloprodajna_cijena": "10.64"}) is True


def test_parse_index_real_page(crawler):
    # The verbatim page of 2026-12-08 links 31 goods files; the 8
    # services sections are skipped.
    entries = crawler.parse_index(INDEX_HTML, datetime.date(2026, 12, 8))
    assert len(entries) == 31

    stores = [store for _url, store in entries]
    codes = [store.store_id for store in stores]
    assert codes == sorted(codes)
    assert "090" in codes  # the WEB entry is included

    # Branch 002: name as displayed, address from the file-name slug.
    s = next(store for store in stores if store.store_id == "002")
    assert s.name == "S.GAJ"
    assert s.chain == "mandis"
    assert s.store_type == "pharmacy"
    assert s.street_address == "SAVSKI GAJ IX PUT 2A"
    assert s.zipcode == "10000"
    assert s.city == "ZAGREB"

    # The WEB entry carries no address at all.
    web = next(store for store in stores if store.store_id == "090")
    assert web.name == "WEB"
    assert web.street_address == ""
    assert web.city == ""
    assert web.zipcode == ""

    # Every entry URL is the checksum'd API link of its section.
    for url, store in entries:
        assert url.startswith(
            "https://mandispharmljekarne.hr/api/pricelistfile/?date=2026-12-08"
        )
        assert f"branch_code={store.store_id}" in url
        assert "kind=products" in url
        assert "checksum=" in url


def test_parse_index_date_mismatch_skipped(crawler):
    # The page is authoritative for its date, but a link for another
    # date must not be imported as the requested one; with no link for
    # the date, the gap is reported as a ValueError.
    with pytest.raises(ValueError, match="No price list found"):
        crawler.parse_index(INDEX_HTML, datetime.date(2026, 12, 7))


def test_parse_index_no_files_for_date(crawler):
    # A date outside the last 30 days: the page links no files, and the
    # caller logs the gap instead of importing nothing.
    with pytest.raises(ValueError, match="No price list found"):
        crawler.parse_index(INDEX_NOFILES_HTML, datetime.date(2026, 12, 20))


# --- Luna review fixes (PR #214): filename validation ---------------------


def test_parse_index_accepts_matching_filename_and_date(crawler):
    # The verbatim page of 2026-12-08: every published file name matches
    # FILE_PATTERN and carries the requested date, so all 31 goods links
    # are accepted — branch 002 included.
    entries = crawler.parse_index(INDEX_HTML, datetime.date(2026, 12, 8))
    assert len(entries) == 31
    assert any(store.store_id == "002" for _url, store in entries)
    # Pin the acceptance condition on the fixture itself: every goods
    # file name on the page matches the pattern with the requested date.
    goods_names = [
        name
        for name in re.findall(r'<p class="pl-branch-name">([^<]*)</p>', INDEX_HTML)
        if "_ROBA_" in name
    ]
    assert len(goods_names) == 31
    for name in goods_names:
        m = MandisPharmCrawler.FILE_PATTERN.match(name)
        assert m is not None, f"file name does not match: {name!r}"
        assert m["date"] == "20261208"


def test_parse_index_rejects_malformed_filename(crawler):
    # A malformed or unrelated file name skips the date check and would
    # let parse_store fall back to the link's branch code, importing the
    # prices of an unrelated file (Luna finding). The link is rejected:
    # branch 002 disappears even though its link's query date matches.
    html = INDEX_HTML.replace(FILE_002, "nepoznata-datoteka.csv")
    entries = crawler.parse_index(html, datetime.date(2026, 12, 8))
    assert len(entries) == 30
    assert all(store.store_id != "002" for _url, store in entries)


def test_parse_index_rejects_filename_date_mismatch(crawler):
    # The link's query date is the requested one, but the file name
    # carries another date: yesterday's file must not be imported as
    # today's (Luna finding).
    stale = FILE_002.replace("20261208", "20261207")
    html = INDEX_HTML.replace(FILE_002, stale)
    entries = crawler.parse_index(html, datetime.date(2026, 12, 8))
    assert len(entries) == 30
    assert all(store.store_id != "002" for _url, store in entries)


def test_parse_index_rejects_branch_code_mismatch(crawler):
    # The link's branch_code and the file name's code disagree: the
    # store ID is taken from the file name, so the prices would be
    # assigned to the wrong branch. The file is rejected (Luna
    # finding). The link still carries branch_code=002, so no entry
    # keeps it; the real branch 003 section (its own code matches its
    # link) is still accepted.
    mismatched = FILE_002.replace("ZAGREB_002_ROBA_", "ZAGREB_003_ROBA_")
    html = INDEX_HTML.replace(FILE_002, mismatched)
    entries = crawler.parse_index(html, datetime.date(2026, 12, 8))
    assert len(entries) == 30
    assert all("branch_code=002" not in url for url, _store in entries)


def test_branch_code_mismatch_file_is_never_downloaded(crawler):
    # End to end through iter_stores: the mismatched file is never
    # fetched, so its prices never enter the crawl under any branch.
    mismatched = FILE_002.replace("ZAGREB_002_ROBA_", "ZAGREB_003_ROBA_")
    html = INDEX_HTML.replace(FILE_002, mismatched)
    downloaded: list[str] = []

    def fake_fetch(url, **kwargs):
        if "pricelistfile" in url:
            downloaded.append(url)
            return SYNTHETIC_CSV
        return html

    with patch.object(crawler, "fetch_text", side_effect=fake_fetch):
        stores = list(crawler.iter_stores(datetime.date(2026, 12, 8)))

    # 31 goods sections, one with a disagreeing branch code: 30
    # downloads, and none of them is the mismatched file's link.
    assert len(downloaded) == 30
    assert len(stores) == 30
    assert all("branch_code=002" not in url for url in downloaded)


def test_malformed_filename_link_is_never_downloaded(crawler):
    # End to end through iter_stores: the rejected link's CSV is never
    # fetched, so its prices never enter the crawl. The download returns
    # a minimal synthetic row (synthetic EAN per repo convention) so the
    # assertion is about which files were fetched, not about prices.
    html = INDEX_HTML.replace(FILE_002, "nepoznata-datoteka.csv")
    downloaded: list[str] = []

    def fake_fetch(url, **kwargs):
        if "pricelistfile" in url:
            downloaded.append(url)
            return SYNTHETIC_CSV
        return html

    with patch.object(crawler, "fetch_text", side_effect=fake_fetch):
        stores = list(crawler.iter_stores(datetime.date(2026, 12, 8)))

    # 31 goods sections, one with a malformed file name: 30 downloads.
    assert len(downloaded) == 30
    assert len(stores) == 30
    assert all(store.store_id != "002" for store in stores)
    for store in stores:
        assert len(store.items) == 1
        assert store.items[0].barcode == "9999999999991"


def test_parse_index_accepts_non_zero001_export_counter(crawler):
    # The export counter is any three digits; a file published with a
    # counter other than 001 is valid and must not silently disappear,
    # or its prices are lost (Luna review finding, PR #214).
    other = FILE_002.replace("_ROBA_001_", "_ROBA_002_")
    html = INDEX_HTML.replace(FILE_002, other)
    entries = crawler.parse_index(html, datetime.date(2026, 12, 8))
    assert len(entries) == 31
    assert any(store.store_id == "002" for _url, store in entries)
    # The counter is captured but does not gate acceptance.
    m = MandisPharmCrawler.FILE_PATTERN.match(other)
    assert m is not None
    assert m["counter"] == "002"


def test_non_zero001_counter_with_bad_date_still_rejected(crawler):
    # The date is validated independently of the counter: a stale file
    # keeps being rejected even when its counter is not 001.
    stale = FILE_002.replace("_ROBA_001_", "_ROBA_002_").replace("20261208", "20261207")
    html = INDEX_HTML.replace(FILE_002, stale)
    entries = crawler.parse_index(html, datetime.date(2026, 12, 8))
    assert len(entries) == 30
    assert all(store.store_id != "002" for _url, store in entries)


def test_non_zero001_counter_file_is_downloaded_and_parsed(crawler):
    # End to end: a file with a non-001 counter is fetched and its
    # prices parsed like any other file.
    other = FILE_002.replace("_ROBA_001_", "_ROBA_002_")
    html = INDEX_HTML.replace(FILE_002, other)
    downloaded: list[str] = []

    def fake_fetch(url, **kwargs):
        if "pricelistfile" in url:
            downloaded.append(url)
            return SYNTHETIC_CSV
        return html

    with patch.object(crawler, "fetch_text", side_effect=fake_fetch):
        stores = list(crawler.iter_stores(datetime.date(2026, 12, 8)))

    assert len(downloaded) == 31
    assert len(stores) == 31
    branch = next(store for store in stores if store.store_id == "002")
    assert len(branch.items) == 1
    assert branch.items[0].price == Decimal("9.99")


def test_parse_store_from_file_name(crawler):
    store = crawler.parse_store("S.GAJ", "002", FILE_002)
    assert store is not None
    assert store.store_id == "002"
    assert store.name == "S.GAJ"
    assert store.street_address == "SAVSKI GAJ IX PUT 2A"
    assert store.zipcode == "10000"
    assert store.city == "ZAGREB"

    # The WEB file name has no address slug; the prices are still kept.
    web = crawler.parse_store("WEB", "090", FILE_WEB)
    assert web is not None
    assert web.store_id == "090"
    assert web.street_address == ""


def test_parse_address():
    parse = MandisPharmCrawler.parse_address
    assert parse("SAVSKI-GAJ-IX-PUT-2A-10000-ZAGREB") == (
        "SAVSKI GAJ IX PUT 2A",
        "ZAGREB",
        "10000",
    )
    assert parse("JANKOMIR-33-10000-ZAGREB") == ("JANKOMIR 33", "ZAGREB", "10000")
    # No postcode: the last alphabetic part is the city.
    assert parse("SOME-PLACE") == ("SOME", "PLACE", "")
    # Empty slug (the WEB entry): empty parts, never invented.
    assert parse("") == ("", "", "")


def test_iter_stores_downloads_and_yields(crawler):
    # The network path is mocked: the index fetch and the file download
    # are replaced, and the store comes out with its products.
    entries = [
        (
            "https://example.invalid/file.csv",
            Store(
                chain="mandis",
                store_id="002",
                name="S.GAJ",
                store_type="pharmacy",
                city="ZAGREB",
                street_address="SAVSKI GAJ IX PUT 2A",
                zipcode="10000",
            ),
        )
    ]
    with (
        patch.object(crawler, "get_index", return_value=entries),
        patch.object(crawler, "fetch_text", return_value=BRANCH_002_CSV),
    ):
        stores = list(crawler.iter_stores(datetime.date(2026, 12, 8)))

    assert len(stores) == 1
    assert len(stores[0].items) == 8_864
    assert stores[0].items[0].barcode == "5905076892687"


def test_iter_stores_no_files_is_a_gap_not_an_error(crawler):
    with patch.object(crawler, "get_index", side_effect=ValueError("no files")):
        assert list(crawler.iter_stores(datetime.date(2026, 12, 20))) == []


def test_registered():
    from crawler.crawl import CRAWLERS
    from service.chain_categories import CHAIN_CATEGORIES, get_chain_category
    from service.chain_names import chain_display_name

    assert CRAWLERS["mandis"] is MandisPharmCrawler
    assert CHAIN_CATEGORIES["mandis"] == "pharmacy"
    assert get_chain_category("mandis") == "pharmacy"
    assert chain_display_name("mandis") == "Mandis Pharm Ljekarne"

    from crawler.cli.daily import EXPECTED

    assert "mandis" in EXPECTED


# --- Luna review fix (PR #214, luna5): row-level price error handling ------


def test_malformed_price_does_not_abort_file(crawler, monkeypatch):
    # Luna review finding (PR #214): keep_row parses the price before
    # parse_csv's per-row handler, so a parse error there aborts the
    # whole store file. keep_row catches parse errors and lets the
    # row-level parser handle the row: the malformed row is logged and
    # skipped, the other rows are kept.
    #
    # base.parse_price(required=False) swallows parse errors today
    # (returns None), so the raising path is forced here for one
    # malformed value; every other value passes through to the real
    # parser.
    original_parse_price = MandisPharmCrawler.parse_price

    def flaky_parse_price(price_str, required=True):
        if price_str == "abc":
            raise ValueError("Invalid price format: abc")
        return original_parse_price(price_str, required)

    monkeypatch.setattr(crawler, "parse_price", flaky_parse_price)

    # keep_row must not raise: it delegates the row to the parser.
    assert crawler.keep_row({"maloprodajna_cijena": "abc"}) is True

    # The file is not aborted: the malformed row is skipped at row
    # level, the well-formed rows are kept.
    csv_text = (
        "naziv;sifra;marka;neto_kolicina;jedinica_mjere;maloprodajna_cijena;"
        "poseban_oblik_prodaje;cijena_za_jedinicu_mjere;barkod;ean_barkod;"
        "bazna_cijena\r\n"
        "Dobar Artikal;D001;Testmarka;1.0;KOM;9.99;;9.99;9999999999991;;9.99\r\n"
        "Pokvarjen Artikal;P001;Testmarka;1.0;KOM;abc;;9.99;9999999999992;;9.99\r\n"
        "Jos Jedan;J001;Testmarka;1.0;KOM;10.00;;10.00;9999999999993;;10.00\r\n"
    )
    products = crawler.parse_csv(csv_text, delimiter=";")
    assert [product.product_id for product in products] == ["D001", "J001"]


# --- Luna review fixes (PR #214, luna6): link validation -------------------

# Branch 002's checksum on the 2026-12-08 index fixture (unique there,
# like every published checksum: all 39 links carry a 64-hex sha256).
CHECKSUM_002 = "13ae9530c01b58c626864e74b7a163c12c0f8c528d9efcbee7a88f966dfbacc6"


def test_parse_index_rejects_link_without_checksum(crawler):
    # The endpoint requires the checksum parameter; without it the API
    # answers 404 "Cjenik nije dostupan" (Luna finding). A link with no
    # checksum is rejected before the entry is added: branch 002
    # disappears, the other 30 goods links are kept.
    html = INDEX_HTML.replace(f"&amp;checksum={CHECKSUM_002}", "")
    entries = crawler.parse_index(html, datetime.date(2026, 12, 8))
    assert len(entries) == 30
    assert all(store.store_id != "002" for _url, store in entries)
    assert all("checksum=" in url for url, _store in entries)


def test_parse_index_rejects_malformed_checksum(crawler):
    # A checksum that is not a sha256 hex digest fails the same way:
    # the link is rejected instead of fetched and 404ing (Luna finding).
    html = INDEX_HTML.replace(f"&amp;checksum={CHECKSUM_002}", "&amp;checksum=xyz")
    entries = crawler.parse_index(html, datetime.date(2026, 12, 8))
    assert len(entries) == 30
    assert all(store.store_id != "002" for _url, store in entries)


def test_parse_index_rejects_empty_checksum(crawler):
    # "checksum=" with no value: parse_qs drops the blank value, so the
    # link carries no checksum at all and is rejected (Luna finding).
    html = INDEX_HTML.replace(f"&amp;checksum={CHECKSUM_002}", "&amp;checksum=")
    entries = crawler.parse_index(html, datetime.date(2026, 12, 8))
    assert len(entries) == 30
    assert all(store.store_id != "002" for _url, store in entries)


def test_parse_index_rejects_malformed_branch_code(crawler):
    # A branch_code that is not a branch code (digits, the file name's
    # code format) is rejected before the entry is added, even though
    # the file name itself is well formed (Luna finding).
    html = INDEX_HTML.replace("branch_code=002&amp;", "branch_code=abc&amp;")
    entries = crawler.parse_index(html, datetime.date(2026, 12, 8))
    assert len(entries) == 30
    assert all(store.store_id != "002" for _url, store in entries)


def test_invalid_link_is_never_downloaded(crawler):
    # End to end through iter_stores: a link without the required
    # checksum is never fetched, so no download 404s (Luna finding).
    html = INDEX_HTML.replace(f"&amp;checksum={CHECKSUM_002}", "")
    downloaded: list[str] = []

    def fake_fetch(url, **kwargs):
        if "pricelistfile" in url:
            downloaded.append(url)
            return SYNTHETIC_CSV
        return html

    with patch.object(crawler, "fetch_text", side_effect=fake_fetch):
        stores = list(crawler.iter_stores(datetime.date(2026, 12, 8)))

    # 31 goods sections, one without a checksum: 30 downloads, and none
    # of them is the checksum-less link.
    assert len(downloaded) == 30
    assert len(stores) == 30
    assert all(store.store_id != "002" for store in stores)
    assert all("branch_code=002" not in url for url in downloaded)


# --- Luna review fixes (PR #214, luna6): special-price state ----------------

SALE_ROW_BASE = {
    "naziv": "A",
    "sifra": "1",
    "marka": "M",
    "neto_kolicina": "",
    "jedinica_mjere": "",
    "maloprodajna_cijena": "50.00",
    "cijena_za_jedinicu_mjere": "",
    "barkod": "1",
    "ean_barkod": "",
}


def test_sale_flag_without_distinct_regular_price_stays_neutral(crawler):
    """Luna finding (PR #214): on_special must not set special_price ==
    price when no distinct regular price is available — the row keeps the
    neutral no-discount state (special_price None) instead of claiming a
    sale the regular price cannot support. bazna_cijena empty, equal to
    the price, or below it: no distinct regular price."""
    no_anchor = crawler.parse_csv_row({**SALE_ROW_BASE, "poseban_oblik_prodaje": "da"})
    assert no_anchor.special_price is None
    assert no_anchor.price == Decimal("50.00")

    equal_anchor = crawler.parse_csv_row(
        {**SALE_ROW_BASE, "poseban_oblik_prodaje": "da", "bazna_cijena": "50.00"}
    )
    assert equal_anchor.special_price is None

    lower_anchor = crawler.parse_csv_row(
        {**SALE_ROW_BASE, "poseban_oblik_prodaje": "da", "bazna_cijena": "40.00"}
    )
    assert lower_anchor.special_price is None


def test_sale_flag_with_distinct_regular_price_sets_special(crawler):
    """A DA row whose bazna_cijena (the NN 132/2026 anchor) is strictly
    above the sale price carries a distinct regular price: the special
    price is stored, and it is a real discount against that regular
    price, so the fake-sale check (#507) sees a genuine promotion."""
    row = crawler.parse_csv_row(
        {**SALE_ROW_BASE, "poseban_oblik_prodaje": "da", "bazna_cijena": "60.00"}
    )
    assert row.price == Decimal("50.00")
    assert row.anchor_price == Decimal("60.00")
    # The published price is the sale price; the distinct regular (anchor)
    # price is strictly above it, so the stored special price is a real
    # discount against that regular price.
    assert row.special_price == Decimal("50.00")
    assert row.special_price < row.anchor_price


def test_off_sale_row_never_gets_special_price(crawler):
    # The flag off (or empty): no special price, whatever the anchor is.
    off = crawler.parse_csv_row(
        {**SALE_ROW_BASE, "poseban_oblik_prodaje": "ne", "bazna_cijena": "60.00"}
    )
    assert off.special_price is None
    empty = crawler.parse_csv_row(
        {**SALE_ROW_BASE, "poseban_oblik_prodaje": "", "bazna_cijena": "60.00"}
    )
    assert empty.special_price is None


# --- Luna review fix (PR #214, luna6): barcode column fallback --------------

NO_BARKOD_HEADER = (
    "naziv;sifra;marka;neto_kolicina;jedinica_mjere;maloprodajna_cijena;"
    "poseban_oblik_prodaje;cijena_za_jedinicu_mjere;ean_barkod;bazna_cijena"
)
NO_BARKOD_ROW = "Test;T1;M;1.0;KOM;9.99;;9.99;9999999999991;9.99"

NO_BARCODE_HEADER = (
    "naziv;sifra;marka;neto_kolicina;jedinica_mjere;maloprodajna_cijena;"
    "poseban_oblik_prodaje;cijena_za_jedinicu_mjere;bazna_cijena"
)
NO_BARCODE_ROW = "Test;T1;M;1.0;KOM;9.99;;9.99;9.99"


def test_file_without_barkod_keeps_ean_barkod(crawler):
    # Luna finding (PR #214): "barkod" is required by the column
    # validation while "ean_barkod" is documented as the alternative
    # spelling used if the chain drops "barkod" — such a file was
    # rejected, losing the whole branch's prices. A file carrying
    # "ean_barkod" but no "barkod" now parses, and the barcode comes
    # from "ean_barkod".
    products = crawler.parse_csv(
        NO_BARKOD_HEADER + "\r\n" + NO_BARKOD_ROW, delimiter=";"
    )
    assert len(products) == 1
    assert products[0].barcode == "9999999999991"


def test_file_without_any_barcode_column_is_rejected(crawler):
    # A file carrying neither barcode column is rejected: the barcode
    # would have to be invented, and a silently synthesized code is not
    # a published one.
    with pytest.raises(ValueError, match="barkod/ean_barkod"):
        crawler.parse_csv(NO_BARCODE_HEADER + "\r\n" + NO_BARCODE_ROW, delimiter=";")


# --- Luna review fix (PR #214): __main__ guard for empty price lists ------


@pytest.mark.filterwarnings("ignore::RuntimeWarning")
def test_main_no_price_lists_exits_cleanly(monkeypatch, capsys):
    # Luna review finding (PR #214): __main__ indexed stores[0]
    # unconditionally; a date with no published price lists made
    # get_all_products() return [] and the module crashed with
    # IndexError instead of exiting cleanly. The guarded __main__ now
    # prints an honest "no price lists" message and exits with 0.
    # fetch_text lives on BaseCrawler, which the fresh module run
    # imported by runpy still uses, so patching it here reaches the
    # __main__ path offline; the no-files index fixture makes
    # get_index raise the documented ValueError("No price list found").
    monkeypatch.setattr(
        BaseCrawler, "fetch_text", lambda self, url, **kwargs: INDEX_NOFILES_HTML
    )
    with pytest.raises(SystemExit) as excinfo:
        runpy.run_module("crawler.store.mandis", run_name="__main__")
    assert excinfo.value.code == 0
    out = capsys.readouterr().out
    assert "No Mandis Pharm price lists" in out


# --- Luna BLOCK findings (PR #214, head 87774de): off-host links and
#     invalid special prices --------------------------------------------------

# The branch 002 goods link prefix on the 2026-12-08 index fixture. Its
# date, branch_code, kind and checksum query parameters stay untouched
# when the tests below rewrite the link's host or scheme, so the link
# fails ONLY the new host/scheme validation.
GOODS_LINK_002_PREFIX = 'href="/api/pricelistfile/?date=2026-12-08&amp;branch_code=002'


def test_parse_index_rejects_absolute_offhost_link(crawler):
    # Luna BLOCK finding (PR #214): urljoin accepts absolute href
    # values, so a malformed index link could send the crawler's
    # request to another host. An absolute link to another host is
    # rejected before the entry is added: branch 002 disappears, the
    # other 30 goods links are kept, and every kept URL stays on the
    # chain's HTTPS host.
    html = INDEX_HTML.replace(
        GOODS_LINK_002_PREFIX,
        'href="https://evil.example.org/api/pricelistfile/?date=2026-12-08'
        "&amp;branch_code=002",
    )
    entries = crawler.parse_index(html, datetime.date(2026, 12, 8))
    assert len(entries) == 30
    assert all(store.store_id != "002" for _url, store in entries)
    assert all(
        url.startswith("https://mandispharmljekarne.hr/") for url, _store in entries
    )


def test_parse_index_rejects_scheme_relative_offhost_link(crawler):
    # A scheme-relative href to another host inherits the index's
    # https scheme under urljoin, so it looks scheme-valid but still
    # leaves the chain's host: rejected the same way (Luna BLOCK
    # finding, PR #214).
    html = INDEX_HTML.replace(
        GOODS_LINK_002_PREFIX,
        'href="//evil.example.org/api/pricelistfile/?date=2026-12-08'
        "&amp;branch_code=002",
    )
    entries = crawler.parse_index(html, datetime.date(2026, 12, 8))
    assert len(entries) == 30
    assert all(store.store_id != "002" for _url, store in entries)
    assert all(
        url.startswith("https://mandispharmljekarne.hr/") for url, _store in entries
    )


def test_parse_index_rejects_http_link_on_chain_host(crawler):
    # "Require HTTPS": a plain-http link on the chain's own host is
    # rejected too — the download must not downgrade to http (Luna
    # BLOCK finding, PR #214).
    html = INDEX_HTML.replace(
        GOODS_LINK_002_PREFIX,
        'href="http://mandispharmljekarne.hr/api/pricelistfile/?date=2026-12-08'
        "&amp;branch_code=002",
    )
    entries = crawler.parse_index(html, datetime.date(2026, 12, 8))
    assert len(entries) == 30
    assert all(store.store_id != "002" for _url, store in entries)


def test_offhost_link_is_never_downloaded(crawler):
    # End to end through iter_stores: the off-host link is never
    # fetched — no request leaves for another host (Luna BLOCK
    # finding, PR #214).
    html = INDEX_HTML.replace(
        GOODS_LINK_002_PREFIX,
        'href="https://evil.example.org/api/pricelistfile/?date=2026-12-08'
        "&amp;branch_code=002",
    )
    downloaded: list[str] = []

    def fake_fetch(url, **kwargs):
        if "pricelistfile" in url:
            downloaded.append(url)
            return SYNTHETIC_CSV
        return html

    with patch.object(crawler, "fetch_text", side_effect=fake_fetch):
        stores = list(crawler.iter_stores(datetime.date(2026, 12, 8)))

    # 31 goods sections, one off-host: 30 downloads, and none of them
    # goes to the other host.
    assert len(downloaded) == 30
    assert len(stores) == 30
    assert all(store.store_id != "002" for store in stores)
    assert all("evil.example.org" not in url for url in downloaded)


def test_sale_flag_with_zero_price_stays_honest(crawler):
    # Luna BLOCK finding (PR #214): a special price is stored only
    # when a VALID lower price exists. 0.00 is the chain's "not
    # published" placeholder — the honest-zero pattern base.py applies
    # to the other price fields — so a DA row with a 0.00 price and an
    # anchor above it must not store special_price=0.00: the row keeps
    # the honest neutral state (special_price None) instead of showing
    # a sale without a discount price.
    row = crawler.parse_csv_row(
        {
            **SALE_ROW_BASE,
            "maloprodajna_cijena": "0.00",
            "cijena_za_jedinicu_mjere": "0.00",
            "poseban_oblik_prodaje": "DA",
            "bazna_cijena": "10.00",
        }
    )
    assert row.special_price is None


def test_sale_flag_with_negative_price_stays_honest(crawler):
    # A negative price is not a valid discount price either: the row
    # keeps the honest neutral state (Luna BLOCK finding, PR #214).
    row = crawler.parse_csv_row(
        {
            **SALE_ROW_BASE,
            "maloprodajna_cijena": "-5.00",
            "cijena_za_jedinicu_mjere": "0.00",
            "poseban_oblik_prodaje": "DA",
            "bazna_cijena": "10.00",
        }
    )
    assert row.special_price is None


# --- Luna BLOCK findings (PR #214): __main__ empty item list guard ----------

# A product file that carries only its header row parses to zero items:
# keep_row has nothing to keep and parse_csv returns []. The day is still
# valid — get_all_products() returns a NON-empty list of stores whose
# first store's items list is empty — so the old unguarded
# ``stores[0].items[0]`` in __main__ crashed with IndexError.
HEADER_ONLY_CSV = (
    "naziv;sifra;marka;neto_kolicina;jedinica_mjere;maloprodajna_cijena;"
    "poseban_oblik_prodaje;cijena_za_jedinicu_mjere;barkod;ean_barkod;"
    "bazna_cijena\r\n"
)


@pytest.mark.filterwarnings("ignore::RuntimeWarning")
def test_main_empty_first_store_prints_honestly(monkeypatch, capsys):
    # Luna BLOCK finding (PR #214): __main__ printed stores[0].items[0]
    # unguarded. A valid day whose first product file parses to zero
    # items (header-only CSV) made get_all_products() return a list whose
    # first store has an empty items list, and the module crashed with
    # IndexError instead of exiting cleanly. The guarded __main__ now
    # prints an honest "no products published" message.
    #
    # The index fixture is dated 2026-12-08 and parse_index requires the
    # requested date to match the date embedded in each link, so we pin
    # datetime.date (a module attribute; the fresh module run by runpy
    # imports the same datetime module) to that date, and route
    # fetch_text to the index fixture for the index URL and the
    # header-only CSV for every product file. Everything stays offline.
    class FixedDate(datetime.date):
        @classmethod
        def today(cls):
            return cls(2026, 12, 8)

    monkeypatch.setattr(datetime, "date", FixedDate)

    def fake_fetch(self, url, **kwargs):
        if "pricelist_date=" in url:
            return INDEX_HTML
        return HEADER_ONLY_CSV

    monkeypatch.setattr(BaseCrawler, "fetch_text", fake_fetch)
    runpy.run_module("crawler.store.mandis", run_name="__main__")
    out = capsys.readouterr().out
    assert "no products published" in out
