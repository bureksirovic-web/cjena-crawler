"""
Tests for the Instar informatika adapter.

The parser tests run against the two REAL files published on
https://www.instar-informatika.hr/Cjenik/ (downloaded 2026-12-07, whole
files, no trimming), so the format assumptions are pinned against the
retailer's actual export, including its quirks: semicolon delimiter, UTF-8
BOM, decimal commas, and records the export broke in two.
"""

import datetime
from decimal import Decimal
from pathlib import Path

import pytest

from crawler.store.instar import InstarCrawler

FIXTURES = Path(__file__).resolve().parents[2] / "fixtures" / "instar"
REAL_FILES = sorted(FIXTURES.glob("instar-*.csv"))

# The real filename from the index page, 2026-12-07
REAL_FILENAME = (
    "64308723629,INTERNET_TRGOVINA,Andrije_Kacica_Miosica_22C_"
    "10410_Velika_Gorica,0001,ROBA,21,20261207_0730.csv"
)


@pytest.fixture(scope="module")
def crawler():
    return InstarCrawler()


@pytest.fixture(scope="module", params=REAL_FILES, ids=lambda p: p.stem)
def real_products(request, crawler):
    text = request.param.read_text(encoding="utf-8-sig")
    return crawler.parse_csv(text, delimiter=";"), request.param


def test_real_files_parse_completely(real_products):
    products, path = real_products
    # The files hold ~13,900 records each; a partial parse means rows are
    # being dropped (broken records, missing columns, bad prices).
    assert len(products) > 13000, f"{path.name}: only {len(products)} products parsed"
    for product in products:
        assert product.product_id
        assert product.price is not None
        assert product.price > 0


def test_price_uses_decimal_comma(real_products):
    products, _ = real_products
    by_id = {p.product_id: p for p in products}
    # "Kabel Philips SWA2533W/10, 3.5mm, 3.0m, Black", published as "6,99"
    product = by_id["932701"]
    assert product.price == Decimal("6.99")


def test_unit_price_falls_back_to_price(real_products):
    products, _ = real_products
    # Instar publishes CijenaJedinice empty on every row of these files, so
    # the unit price falls back to the price (base.fix_product_data).
    assert all(p.unit_price == p.price for p in products)


def test_barcode_kept_or_synthesized(real_products):
    products, _ = real_products
    by_id = {p.product_id: p for p in products}
    # A row with a published barcode keeps it
    assert by_id["932701"].barcode == "8712581382988"
    # A row without one gets the chain:product_id fallback
    missing = [p for p in products if p.product_id == "0001142806"]
    assert missing and missing[0].barcode == "instar:0001142806"


def test_availability_mapping(real_products):
    products, _ = real_products
    by_id = {p.product_id: p for p in products}
    # "Memorija Kingston KVR56U46BD8-48" is published Nedostupno
    assert by_id["KVR56U46BD8-48"].available is False
    available = [p for p in products if p.available is True]
    unavailable = [p for p in products if p.available is False]
    assert available and unavailable
    assert len(available) + len(unavailable) == len(products)


def test_sale_flag_and_type_mapping(real_products):
    products, _ = real_products
    sale = [p for p in products if p.special_sale_type]
    regular = [p for p in products if p.special_sale_type is None]
    assert sale and regular
    for product in sale:
        # On sale the published price is the sale price
        assert product.special_price == product.price
    for product in regular:
        assert product.special_price is None


def test_anchor_price_and_date(real_products):
    products, _ = real_products
    with_anchor = [p for p in products if p.anchor_price is not None]
    # Nearly every row publishes an anchor price (one row in the 2026-12-02
    # file has it empty); every row with an anchor also has its date.
    assert len(with_anchor) > len(products) * 0.99
    for product in with_anchor:
        assert product.anchor_price > 0
        assert product.anchor_price_date is not None
        datetime.date.fromisoformat(product.anchor_price_date)
    # A sample row: anchor 152,99 on 10.09.2026, sale price 140,80
    by_id = {p.product_id: p for p in products}
    product = by_id["0001142806"]
    assert product.anchor_price == Decimal("152.99")
    assert product.anchor_price_date == "2026-09-10"


def test_keep_row_filters_priceless_rows(crawler):
    base = {
        "Naziv": "Nek thing",
        "Sifra": "1",
        "MaloprodajnaCijena": "10,00",
        "CijenaJedinice": "",
        "SidrenaCijena": "",
    }
    assert crawler.keep_row(base) is True
    empty = dict(base, MaloprodajnaCijena="", CijenaJedinice="", SidrenaCijena="")
    assert crawler.keep_row(empty) is False
    # An anchor-only row still carries information and is kept
    anchor_only = dict(base, MaloprodajnaCijena="", SidrenaCijena="12,00")
    assert crawler.keep_row(anchor_only) is True


def test_split_records_are_rejoined(crawler):
    # The real export broke two records in two with a bare line feed; the
    # continuation starts with the delimiter. A mini file with the same shape
    # must parse as one complete product.
    header = "Naziv;Sifra;Marka;JedinicaMjere;CijenaJedinice;MaloprodajnaCijena;PosebniOblikProdaje;NazivPosebnogOblika;SidrenaCijena;DatumSidreneCijene;Barkod;Dostupnost"
    text = (
        header
        + "\n"
        + "Filter za kamenac;8710103818694;PHILIPS;Kom;;34,00;NE;;34,00;10.09.2026;8720389000720\n"
        + ";Dostupno\n"
        + "Normalan proizvod;2;TEST;Kom;;1,00;NE;;1,00;10.09.2026;;Dostupno\n"
    )
    products = crawler.parse_csv(text, delimiter=";")
    assert len(products) == 2
    broken = products[0]
    assert broken.barcode == "8720389000720"
    assert broken.available is True
    assert broken.price == Decimal("34.00")
    assert broken.anchor_price == Decimal("34.00")


def test_parse_store_from_filename(crawler):
    store = crawler.parse_store_from_filename(REAL_FILENAME)
    assert store is not None
    assert store.chain == "instar"
    assert store.store_id == "64308723629"
    assert store.store_type == "webshop"
    assert store.city == "Velika Gorica"
    assert store.zipcode == "10410"
    assert store.street_address == "Andrije Kacica Miosica 22C"


def test_date_from_csv_filename(crawler):
    assert crawler.date_from_csv_filename(REAL_FILENAME) == datetime.date(2026, 12, 7)
    assert crawler.date_from_csv_filename("no_date_here.csv") is None
