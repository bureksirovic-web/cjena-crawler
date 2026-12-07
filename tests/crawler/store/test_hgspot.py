"""
Tests for the HGSpot price-list adapter.

The parser tests run against two real price lists downloaded from
https://www.hgspot.hr/cjenik on 2026-12-07 (the NN 132/2026 format, in force
since 2026-11-25): the webshop file and one store file (Split - Šućidar).
Both are kept whole in tests/fixtures/hgspot/.
"""

import csv
import datetime
from decimal import Decimal
from io import StringIO
from pathlib import Path

import pytest

from crawler.store.hgspot import HgspotCrawler

FIXTURES = Path(__file__).resolve().parents[2] / "fixtures" / "hgspot"

# Deterministic facts about the 2026-12-07 files, measured on download.
WEBSHOP_ROWS = 15715
WEBSHOP_FIRST = ("Toner ORINK za BROTHER, TN1090", "131594", "16.82")
STORE_ROWS = 16292
STORE_FIRST = ("Toner HP 12A, crni (Q2612A)", "006869", "111")

# One row published with AKCIJA=DA and a price below the anchor price:
# "Kontroler LOGITECH F310, USB (940-000135)", ŠIFRA 068768, MPC 49.9,
# BAZNA CIJENA 29.9. The chain publishes no separate sale price, so the
# adapter mirrors the price into special_price (issue #37 shape).
SALE_PRODUCT_ID = "068768"


@pytest.fixture(scope="module")
def crawler():
    return HgspotCrawler()


def _read(fixture: str) -> str:
    with open(FIXTURES / fixture, "rb") as fp:
        # utf-8-sig strips the BOM the chain publishes
        return fp.read().decode("utf-8-sig")


@pytest.fixture(scope="module")
def webshop_products(crawler):
    return crawler.parse_csv(_read("webshop_20261207.csv"), delimiter=";")


@pytest.fixture(scope="module")
def store_products(crawler):
    return crawler.parse_csv(_read("store_split_20261207.csv"), delimiter=";")


@pytest.mark.parametrize(
    "fixture, row_count, first",
    [
        ("webshop_20261207.csv", WEBSHOP_ROWS, WEBSHOP_FIRST),
        ("store_split_20261207.csv", STORE_ROWS, STORE_FIRST),
    ],
)
def test_parse_whole_real_file(crawler, fixture, row_count, first):
    """The whole real file parses; no row is dropped or invented."""
    products = crawler.parse_csv(_read(fixture), delimiter=";")
    assert len(products) == row_count
    assert products[0].product == first[0]
    assert products[0].product_id == first[1]
    assert products[0].price == Decimal(first[2])


def test_price_uses_dot_decimal_separators(crawler):
    """HGSpot publishes MPC with a dot decimal separator (no commas)."""
    products = crawler.parse_csv(_read("webshop_20261207.csv"), delimiter=";")
    for product in products:
        assert product.price == product.price.quantize(Decimal("0.01"))


def test_parse_price_handles_comma_separator():
    """parse_price accepts the decimal-comma spelling other chains use."""
    assert HgspotCrawler.parse_price("16,82") == Decimal("16.82")
    assert HgspotCrawler.parse_price("16.82") == Decimal("16.82")
    assert HgspotCrawler.parse_price("1.234,56") == Decimal("1234.56")


def test_unit_price_falls_back_to_price(crawler):
    """The chain publishes no unit price; it copies the price."""
    products = crawler.parse_csv(_read("webshop_20261207.csv"), delimiter=";")
    for product in products:
        assert product.unit_price == product.price


def test_barcode_kept_or_falls_back(crawler):
    """A real EAN is kept; an empty one becomes hgspot:<product_id>."""
    products = crawler.parse_csv(_read("webshop_20261207.csv"), delimiter=";")
    by_id = {p.product_id: p for p in products}

    # "Toner ORINK za BROTHER, TN1090" publishes a real EAN
    assert by_id["131594"].barcode == "1313006810900"

    # "A/V kabel APPLE USB-C na Lightning, 1.0 m (mx0k2zm/a)" (ŠIFRA 123674)
    # publishes an empty BARKOD
    assert by_id["123674"].barcode == "hgspot:123674"

    for product in products:
        assert product.barcode


def test_sale_flag_maps_to_special_price(crawler):
    """AKCIJA=DA mirrors the price into special_price; NE leaves it empty."""
    products = crawler.parse_csv(_read("webshop_20261207.csv"), delimiter=";")
    by_id = {p.product_id: p for p in products}

    sale = by_id[SALE_PRODUCT_ID]
    assert sale.special_price == sale.price == Decimal("49.9")
    assert sale.anchor_price == Decimal("29.9")

    regular = by_id["131594"]  # AKCIJA=NE
    assert regular.special_price is None

    # The DA rows are exactly the rows with a special_price
    da_count = sum(1 for p in products if p.special_price is not None)
    assert da_count == 768


def test_availability_is_not_published(crawler):
    """HGSpot publishes no availability column; it must stay None (#509)."""
    products = crawler.parse_csv(_read("webshop_20261207.csv"), delimiter=";")
    assert all(p.available is None for p in products)


def test_anchor_price_and_date(crawler):
    """BAZNA CIJENA maps to anchor_price with the NN 132/2026 reference date."""
    products = crawler.parse_csv(_read("webshop_20261207.csv"), delimiter=";")
    for product in products:
        assert product.anchor_price is not None
        assert product.anchor_price == product.anchor_price.quantize(Decimal("0.01"))
    # The header states no date; the crawler sets 2026-09-10 (ostala roba)
    assert HgspotCrawler.ANCHOR_PRICE_DATE == datetime.date(2026, 9, 10)
    assert all(p.anchor_price_date == "2026-09-10" for p in products)


def test_keep_row_keeps_every_published_row(crawler):
    """HGSpot publishes only products for sale; no row is filtered."""
    row = {"NAZIV PROIZVODA": "x", "ŠIFRA": "1"}
    assert crawler.keep_row(row)


def test_parse_missing_required_column_raises(crawler):
    """A breaking header change abandons the file with ValueError.

    Builds the real header minus the anchor column; a naive string split is
    not enough because 42 field values in the real files contain ";" inside
    quotes, so the rows are written with the csv module.
    """
    lines = _read("webshop_20261207.csv").splitlines()
    rows = list(csv.reader(lines, delimiter=";"))
    out = StringIO()
    writer = csv.writer(out, delimiter=";", lineterminator="\n")
    for row in rows:
        writer.writerow(row[:-1])  # drop the last column, BAZNA CIJENA
    with pytest.raises(ValueError, match="BAZNA CIJENA"):
        crawler.parse_csv(out.getvalue(), delimiter=";")


@pytest.mark.parametrize(
    "filename, store_type, store_id, name, city, street, zipcode",
    [
        (
            "65553879500_PRODAVAONICA_Avenija_Dubrava_35_10040_Zagreb_-_Dubrava"
            "_PJ_Zagreb_-_Dubrava_ROBA_1_20261207_1045.csv",
            "prodavaonica",
            "zagreb_dubrava",
            "HGSpot Zagreb - Dubrava",
            "Zagreb - Dubrava",
            "Avenija Dubrava 35",
            "10040",
        ),
        (
            "65553879500_SERVIS_Ulica_Kneza_Branimira_24_10040_Zagreb_PJ_Servis"
            "_ROBA_1_20261207_1045.csv",
            "servis",
            "servis",
            "HGSpot Servis",
            "Zagreb",
            "Ulica Kneza Branimira 24",
            "10040",
        ),
        (
            "65553879500_WEB_PRODAJA_Kneza_Branimira_24_10040_Zagreb_-_Dubrava"
            "_PJ_Webshop_ROBA_1_20261207_1045.csv",
            "webshop",
            "webshop",
            "HGSpot Webshop",
            "Zagreb - Dubrava",
            "Kneza Branimira 24",
            "10040",
        ),
        # Old format (until 2026-11-24)
        (
            "HGSPOT - Osijek - 20-11-2026 10-45.csv",
            "prodavaonica",
            "osijek",
            "HGSpot Osijek",
            "Osijek",
            "",
            "",
        ),
        (
            "HGSPOT - Zagreb Špansko - 20-11-2026 10-45.csv",
            "prodavaonica",
            "zagreb_spansko",
            "HGSpot Zagreb Špansko",
            "Zagreb Špansko",
            "",
            "",
        ),
        (
            "HGSPOT - webshop - 20-11-2026 10-45.csv",
            "webshop",
            "webshop",
            "HGSpot Webshop",
            "",
            "",
            "",
        ),
        (
            "HGSPOT - Servis - 20-11-2026 10-45.csv",
            "servis",
            "servis",
            "HGSpot Servis",
            "",
            "",
            "",
        ),
    ],
)
def test_parse_store_from_filename(
    crawler, filename, store_type, store_id, name, city, street, zipcode
):
    store = crawler.parse_store_from_filename(filename)
    assert store is not None
    assert store.chain == "hgspot"
    assert store.store_type == store_type
    assert store.store_id == store_id
    assert store.name == name
    assert store.city == city
    assert store.street_address == street
    assert store.zipcode == zipcode


def test_store_identity_stable_across_format_change(crawler):
    """The same store gets the same store_id under both filename formats.

    The old names carry the location only ("Split Sućidar"); the new names
    carry it in the PJ field ("Split_-_Sucidar", the chain drops the
    diacritic). The slug strips diacritics and separators, so both spellings
    must land on the same identity. Checked against all 12 locations the
    chain publishes: every old-format location slug equals its new-format
    PJ slug.
    """
    old = crawler.parse_store_from_filename(
        "HGSPOT - Split Sućidar - 20-11-2026 10-45.csv"
    )
    new = crawler.parse_store_from_filename(
        "65553879500_PRODAVAONICA_Velebitska_80_21000_Split_PJ_Split_-_Sucidar"
        "_ROBA_1_20261207_1045.csv"
    )
    assert old is not None and new is not None
    assert old.store_id == new.store_id == "split_sucidar"


def test_date_from_filename(crawler):
    assert crawler.date_from_filename(
        "65553879500_PRODAVAONICA_Avenija_Dubrava_35_10040_Zagreb_-_Dubrava"
        "_PJ_Zagreb_-_Dubrava_ROBA_1_20261207_1045.csv"
    ) == datetime.date(2026, 12, 7)
    assert crawler.date_from_filename("HGSPOT - Osijek - 20-11-2026 10-45.csv") == (
        datetime.date(2026, 11, 20)
    )
    assert crawler.date_from_filename("nonsense.csv") is None


def test_unknown_filename_returns_none(crawler):
    assert crawler.parse_store_from_filename("random.csv") is None
