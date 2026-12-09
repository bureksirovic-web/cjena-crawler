"""Fixture tests for the Farmacia price-list adapter (cjena-hr#965).

Farmacia publishes one CSV price list per branch and one for its webshop on
https://farmacia.hr/cjenik. The branch and specialty shape is
semicolon-delimited; the webshop shape is comma-delimited with a different
column set. These tests lock the parsing of both shapes, the store metadata
(name, address, store type) the index page carries, and the row filters
(service rows, zero-price rows) the adapter applies.

The lane owns only the adapter and its test file, so the fixtures are inline
rather than files under tests/fixtures/ (the same constraint the iNovine and
Tisak lanes worked under). The fixture rows are real rows the chain publishes,
quoted from the files saved under evidence/farmacia-965/ on 2026-12-09.

No network: the index page and the CSV files are served by a fake fetch_text,
so the full iter_stores path runs offline.
"""

import datetime
from decimal import Decimal

import pytest

from crawler.store.farmacia import FarmaciaCrawler
from crawler.store.models import Product

# A real branch CSV header and rows (branch001-latest.csv). The third row is a
# service ("usluga") and must be skipped; the first two are products. The
# second row has no unit or unit price, so the unit price falls back to the
# price. None of the rows carry a barkod, so the barcode is synthesized from
# the chain product ID.
BRANCH_CSV = (
    "sifra;naziv;vrsta;maloprodajna_cijena;jedinica_mjere;"
    "cijena_za_jedinicu_mjere;sidrena_cijena;sidrena_cijena_datum;"
    "barkod;dostupnost\n"
    "C052676;A CERUMEN SPREJ ZA UHO 40ml;proizvod;12.05;1L;301.25;"
    "12.05;2026-09-10;;dostupno\n"
    "C055103;ABASAGLAR KWIKPEN 100iu/ml5X3ML**LILLY;proizvod;45.96;;;"
    "45.96;2026-09-10;;nedostupno\n"
    "C080901;IZDAVANJE POTVRDE BROD.LJEKARNA;usluga;50.00;;;50.00;"
    "2026-09-10;;nedostupno\n"
)

# A real webshop CSV header and rows (webshop-latest.csv). The first row is a
# product with a quoted name containing a comma; the second row carries price
# 0.00 (a "nedostupno" item) and must be skipped.
WEBSHOP_CSV = (
    "naziv,sifra,brend,mjerna_jedinica,cijena_po_mjernoj_jedinici,"
    "maloprodajna_cijena,poseban_oblik_prodaje,"
    "naziv_posebnog_oblika_prodaje,sidrena_cijena,barkod,dostupnost\n"
    '"Melilax Pediatric, mikroklizma za djecu",C067942,MARIFARM,,,14.82,'
    "NE,,14.82,,dostupno\n"
    '"Proculin® Tears",C037905,"ALKALOID OSTALO",,,0.00,NE,,6.87,,'
    "nedostupno\n"
)

# A synthetic index page with one branch block and one webshop block, matching
# the structure the chain publishes (a block title, an address subtitle, a
# "latest.csv" link and a dated archive).
INDEX_HTML = (
    '<div class="block pricelist-section" id="pricelist-001">'
    '<div class="block-title">'
    "<strong>Farmacia 23 Bjelovar Mihanoviceva 8 001</strong>"
    "<span>&middot; Mihanoviceva 8 43000 Bjelovar</span>"
    "</div>"
    '<a class="action primary" '
    'href="https://farmacia.hr/cjenik/001/latest.csv">Preuzmi CSV</a>'
    "<details><a "
    'href="https://farmacia.hr/cjenik/001/x_001_1_2026-11-25_080013.csv">'
    "25. stu 2026.</a></details>"
    "</div>"
    '<div class="block pricelist-section" id="pricelist-webshop">'
    '<div class="block-title">'
    "<strong>FARMACIA-SPEC 938</strong>"
    "<span>&middot; WEB-SHOP</span>"
    "</div>"
    '<a class="action primary" '
    'href="https://farmacia.hr/cjenik/latest.csv">Preuzmi CSV</a>'
    "<details><a "
    'href="https://farmacia.hr/cjenik/farmacia-spec_web-shop_938_22_'
    '2026-12-08_050004.csv">08. pro 2026.</a></details>'
    "</div>"
)


@pytest.fixture(scope="module")
def crawler() -> FarmaciaCrawler:
    return FarmaciaCrawler()


def test_parse_index_finds_branch_and_webshop(crawler):
    """The index yields one descriptor per block, branch and webshop alike."""
    descriptors = crawler.parse_index(INDEX_HTML)

    assert len(descriptors) == 2
    by_id = {d[0].store_id: d for d in descriptors}

    branch = by_id["001"][0]
    assert branch.chain == "farmacia"
    assert branch.store_type == "pharmacy"
    assert branch.name == "Farmacia 23 Bjelovar Mihanoviceva 8 001"
    assert branch.street_address == "Mihanoviceva 8"
    assert branch.zipcode == "43000"
    assert branch.city == "Bjelovar"
    assert by_id["001"][1] == "https://farmacia.hr/cjenik/001/latest.csv"
    assert by_id["001"][2] == {
        "2026-11-25": "https://farmacia.hr/cjenik/001/x_001_1_2026-11-25_080013.csv"
    }

    webshop = by_id["webshop"][0]
    assert webshop.store_type == "webshop"
    assert webshop.name == "FARMACIA-SPEC 938"
    assert webshop.city == ""
    assert by_id["webshop"][1] == "https://farmacia.hr/cjenik/latest.csv"
    assert by_id["webshop"][2] == {
        "2026-12-08": "https://farmacia.hr/cjenik/farmacia-spec_web-shop_938_22_2026-12-08_050004.csv"
    }


def test_parse_index_without_blocks_raises(crawler):
    """A page with no price-list blocks means the structure changed."""
    with pytest.raises(ValueError, match="No price-list sections"):
        crawler.parse_index("<html><body><p>nothing here</p></body></html>")


def test_parse_address_splits_street_city_zip():
    """The subtitle carries street, postcode and city in that order."""
    assert FarmaciaCrawler._parse_address("Mihanoviceva 8 43000 Bjelovar") == (
        "Mihanoviceva 8",
        "Bjelovar",
        "43000",
    )


def test_parse_address_without_postcode(crawler):
    """A subtitle with no five-digit token splits on its last token."""
    assert FarmaciaCrawler._parse_address("Some Street 21") == ("Some Street", "21", "")


def test_branch_csv_parses_products(crawler):
    """The branch shape parses into Products with the NN 132/2026 fields."""
    items = crawler.parse_csv(BRANCH_CSV, delimiter=";")

    # The service row is skipped; the two product rows are kept.
    assert len(items) == 2
    assert all(isinstance(item, Product) for item in items)

    first = items[0]
    assert first.product_id == "C052676"
    assert first.product == "A CERUMEN SPREJ ZA UHO 40ml"
    assert first.price == Decimal("12.05")
    assert first.unit_price == Decimal("301.25")
    assert first.unit == "1L"
    assert first.anchor_price == Decimal("12.05")
    assert first.anchor_price_date == "2026-09-10"
    assert first.available is True
    # No barkod in the file, so the barcode is synthesized from the chain ID.
    assert first.barcode == "farmacia:C052676"

    second = items[1]
    assert second.price == Decimal("45.96")
    # No unit price published, so it falls back to the price.
    assert second.unit_price == Decimal("45.96")
    assert second.available is False


def test_webshop_csv_parses_products(crawler):
    """The webshop shape parses with its own column names."""
    items = crawler.parse_csv(WEBSHOP_CSV, delimiter=",")

    # The zero-price "nedostupno" row is skipped; the product row is kept.
    assert len(items) == 1
    item = items[0]
    assert item.product_id == "C067942"
    assert item.product == "Melilax Pediatric, mikroklizma za djecu"
    assert item.brand == "MARIFARM"
    assert item.price == Decimal("14.82")
    assert item.anchor_price == Decimal("14.82")
    # The webshop shape states no anchor date, so it stays empty.
    assert item.anchor_price_date is None
    assert item.available is True


def test_fix_product_data_marks_sale(crawler):
    """A DA sale flag stores the price as both regular and special (#37)."""
    data = {
        "product": "Test",
        "product_id": "X1",
        "brand": "",
        "quantity": "",
        "unit": "",
        "price": Decimal("9.99"),
        "unit_price": None,
        "barcode": "",
        "category": "",
        "special_sale_type": "Akcija",
        "anchor_price": None,
        "anchor_price_date": None,
        "on_special": True,
        "available": True,
    }
    fixed = crawler.fix_product_data(data)
    assert fixed["special_price"] == Decimal("9.99")
    assert fixed["price"] == Decimal("9.99")


def test_iter_stores_end_to_end_offline(crawler, monkeypatch):
    """The whole iter_stores path runs offline against a fake fetch_text."""
    fetched: list[str] = []

    def fake_fetch_text(url, encodings=None, prefix=None, attempts=None):
        fetched.append(url)
        if url == FarmaciaCrawler.INDEX_URL:
            return INDEX_HTML
        if url == "https://farmacia.hr/cjenik/001/latest.csv":
            return BRANCH_CSV
        if url == "https://farmacia.hr/cjenik/latest.csv":
            return WEBSHOP_CSV
        raise AssertionError(f"unexpected fetch: {url}")

    monkeypatch.setattr(crawler, "fetch_text", fake_fetch_text)

    stores = list(crawler.iter_stores(datetime.date(2026, 12, 9)))

    assert len(stores) == 2
    by_id = {store.store_id: store for store in stores}
    assert len(by_id["001"].items) == 2
    assert len(by_id["webshop"].items) == 1
    # The branch date has no archive file, so latest.csv is read; the webshop
    # date matches its archive, so the dated file is read instead.
    assert "https://farmacia.hr/cjenik/001/latest.csv" in fetched
    assert (
        "https://farmacia.hr/cjenik/farmacia-spec_web-shop_938_22_2026-12-08_050004.csv"
        not in fetched
    )


def test_iter_stores_prefers_dated_archive(crawler, monkeypatch):
    """A store with an archive file for the date reads it, not latest.csv."""
    fetched: list[str] = []

    def fake_fetch_text(url, encodings=None, prefix=None, attempts=None):
        fetched.append(url)
        if url == FarmaciaCrawler.INDEX_URL:
            return INDEX_HTML
        if url == "https://farmacia.hr/cjenik/001/x_001_1_2026-11-25_080013.csv":
            return BRANCH_CSV
        if url == "https://farmacia.hr/cjenik/latest.csv":
            return WEBSHOP_CSV
        raise AssertionError(f"unexpected fetch: {url}")

    monkeypatch.setattr(crawler, "fetch_text", fake_fetch_text)

    stores = list(crawler.iter_stores(datetime.date(2026, 11, 25)))

    by_id = {store.store_id: store for store in stores}
    assert len(by_id["001"].items) == 2
    assert "https://farmacia.hr/cjenik/001/x_001_1_2026-11-25_080013.csv" in fetched
    assert "https://farmacia.hr/cjenik/001/latest.csv" not in fetched
