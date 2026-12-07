"""
Tests for the Gradska ljekarna Zagreb adapter.

The parser tests run against trimmed excerpts of the two REAL files
published on https://gljz.hr/cjenici (downloaded 2026-12-07, leading
contiguous prefixes ending at whole <Artikl> boundaries, wrapped in the
original root element, UTF-8 kept): 45 articles from the Anina 96 store
file and 584 from the Avenija Većeslava Holjevca 22 file. Both excerpts
were cut to include the file's first rows with each variant: an anchor
price below the retail price, an empty anchor price, a missing unit price
and a missing barcode. The full files are ~3 MB each; see
adapter-gljz-report.md for the trimming note.
"""

import datetime
import re
from decimal import Decimal
from pathlib import Path

import pytest

from crawler.store.gljz import GljzCrawler
from crawler.store.models import Store

FIXTURES = Path(__file__).resolve().parents[2] / "fixtures" / "gljz"
ANINA = FIXTURES / "gljz-anina-96-20261206-excerpt.xml"
AVENIJA = FIXTURES / "gljz-avenija-20261206-excerpt.xml"

# Real file names from the index page, 2026-12-06
REAL_URL = (
    "https://gljz.hr/cjenici/arhiva/"
    "37268254106_Ljekarna_Anina-96-Zagreb_62_Roba_001_20261206_0605.xml"
)
# The same store under the pre-2026-11-18 name form (no OIB, no "Roba",
# six-digit time), which the archive still links.
OLD_FORM_URL = (
    "https://gljz.hr/cjenici/arhiva/Ljekarna_Anina_Zagreb_62_001_20261116_060502.xml"
)


@pytest.fixture(scope="module")
def crawler():
    return GljzCrawler()


def _store(crawler) -> Store:
    return Store(
        chain="gljz",
        store_id="test",
        name="test",
        store_type="pharmacy",
        city="Zagreb",
        street_address="",
        items=[],
    )


@pytest.fixture(scope="module", params=[ANINA, AVENIJA], ids=lambda p: p.stem)
def real_products(request, crawler):
    parsed = crawler.parse_xml(request.param.read_bytes(), _store(crawler))
    assert parsed is not None, f"{request.param.name}: XML parse failed"
    return parsed, request.param


def test_real_files_parse_completely(real_products):
    store, path = real_products
    # The excerpts hold 45 and 584 articles; a partial parse means rows are
    # being dropped (bad prices, missing tags).
    expected = 45 if path.stem.startswith("gljz-anina") else 584
    assert len(store.items) == expected, (
        f"{path.name}: {len(store.items)} of {expected} articles parsed"
    )
    for product in store.items:
        assert product.product_id
        assert product.price is not None
        assert product.price > 0


def test_unit_price_and_anchor_date_wellformed(real_products):
    store, _ = real_products
    for product in store.items:
        # base.fix_product_data never leaves unit_price None: rows without
        # a published unit price fall back to the price.
        assert product.unit_price is not None
        # The per-row anchor date is either a parsed ISO date or absent;
        # it is never guessed.
        assert product.anchor_price_date is None or re.fullmatch(
            r"\d{4}-\d{2}-\d{2}", product.anchor_price_date
        )


def test_no_sale_flag_and_no_availability_published(real_products):
    store, _ = real_products
    # PosebanOblikProdaje is "Ne" on every row of these files, so no row is
    # a special-form-of-sale row and no special price is set. Availability
    # is not published by the chain, so it stays None rather than being read
    # as unavailable.
    assert all(p.special_price is None for p in store.items)
    assert all(p.available is None for p in store.items)


@pytest.fixture(scope="module")
def anina_products(crawler):
    parsed = crawler.parse_xml(ANINA.read_bytes(), _store(crawler))
    assert parsed is not None
    return {p.product_id: p for p in parsed.items}


@pytest.fixture(scope="module")
def avenija_products(crawler):
    parsed = crawler.parse_xml(AVENIJA.read_bytes(), _store(crawler))
    assert parsed is not None
    return {p.product_id: p for p in parsed.items}


def test_price_and_unit_price_suffix(anina_products):
    # "#ALMAGEA L-CARNITINE ACTIVE+ CAPS A50": price published as "25.10",
    # unit price as "0.50 €/KOM" - the suffix is stripped, the value kept.
    product = anina_products["0000009321"]
    assert product.price == Decimal("25.10")
    assert product.unit_price == Decimal("0.50")
    assert product.brand == "ALMAGEA D.O.O."
    assert product.unit == "KOM"


def test_barcode_kept_or_synthesized(anina_products, avenija_products):
    # A row with a published barcode keeps it (Barkod, leading zero kept)
    assert anina_products["0000009321"].barcode == "03859892681142"
    # Rows without a barcode get the chain:product_id fallback
    assert anina_products["0000012099"].barcode == "gljz:0000012099"
    assert avenija_products["0000000441"].barcode == "gljz:0000000441"


def test_anchor_price_below_retail_is_not_a_sale(anina_products):
    # "3M COBAN ZAVOJ EL. 7,5CMX4,5M 1583R CRVENI": the anchor price (5.63,
    # dated 10.09.2026) is below the retail price (7.86) - the price rose
    # since the anchor date. That is the anchor mapping, not a promotion,
    # so special_price stays None.
    product = anina_products["0000000335"]
    assert product.price == Decimal("7.86")
    assert product.anchor_price == Decimal("5.63")
    assert product.anchor_price_date == "2026-09-10"
    assert product.special_price is None


def test_anchor_price_and_date(anina_products, avenija_products):
    # "#ALMAGEA L-CARNITINE ACTIVE+ CAPS A50": anchor "25.10" dated
    # "10.09.2026", published per row
    assert anina_products["0000009321"].anchor_price == Decimal("25.10")
    assert anina_products["0000009321"].anchor_price_date == "2026-09-10"
    # An empty anchor price and date parse to None, not 0 and not a guessed
    # date ("#PHILIPS LT MASKA ZA OPTICHAMBER M", "AVOCLOD FOT 60 X 2,5 MG")
    assert anina_products["0000009186"].anchor_price is None
    assert anina_products["0000009186"].anchor_price_date is None
    assert avenija_products["0000012792"].anchor_price is None
    assert avenija_products["0000012792"].anchor_price_date is None


def test_missing_unit_price_falls_back_to_price(avenija_products):
    # "AVOCLOD FOT 60 X 2,5 MG ZENTIVA" publishes no unit price; the unit
    # price falls back to the price (base.fix_product_data).
    product = avenija_products["0000012792"]
    assert product.price == Decimal("23.89")
    assert product.unit_price == Decimal("23.89")
    assert product.barcode == "08594739319813"


def test_rows_without_unit_tags_keep_price_as_unit_price(
    anina_products, avenija_products
):
    # Per-piece goods (syringes, diapers) carry no JedinicaMjere /
    # CijenaZaJedinicuMjere tags at all; the unit falls back to the price.
    # This is why those two tags are OPTIONAL_COLUMNS: the first article of
    # 14 of 44 files lacks them, so a required-tag check would abandon
    # those files.
    for products, product_id in (
        (anina_products, "0000003782"),  # #IGLA CLICKFINE YPSOMED syringe
        (avenija_products, "0000000446"),  # #ABRI GAĆ.PELENE diaper
    ):
        product = products[product_id]
        assert product.unit == ""
        assert product.unit_price == product.price


def test_parse_store_from_filename(crawler):
    store = crawler.parse_store_from_filename(REAL_URL)
    assert store is not None
    assert store.chain == "gljz"
    assert store.store_id == "62"
    assert store.store_type == "pharmacy"
    assert store.city == "Zagreb"
    assert store.street_address == "Anina 96"

    # The pre-2026-11-18 name form parses to the same store
    old = crawler.parse_store_from_filename(OLD_FORM_URL)
    assert old is not None
    assert old.store_id == "62"

    # A name that is only a street number carries no city and falls back to
    # the chain's home city ("Ljekarna_79_19": name "79", store number 19)
    numberless = crawler.parse_store_from_filename(
        "https://gljz.hr/cjenici/arhiva/"
        "37268254106_Ljekarna_79_19_Roba_001_20261118_0600.xml"
    )
    assert numberless is not None
    assert numberless.store_id == "19"
    assert numberless.city == "Zagreb"

    # A name that doesn't match at all is rejected, not guessed
    assert crawler.parse_store_from_filename("https://gljz.hr/other.xml") is None


INDEX_HTML = """
<html><body>
<a href="https://gljz.hr/cjenici/arhiva/37268254106_Ljekarna_Ilica-43-Zagreb_05_Roba_001_20261206_0612.xml">a</a>
<a href="https://gljz.hr/cjenici/arhiva/37268254106_Ljekarna_Ilica-43-Zagreb_05_Roba_001_20261206_0730.xml">b</a>
<a href="https://gljz.hr/cjenici/arhiva/37268254106_Ljekarna_Ilica-43-Zagreb_05_Roba_001_20261205_0612.xml">c</a>
<a href="https://gljz.hr/cjenici/arhiva/Ljekarna_Ilica_Zagreb_05_001_20261206_061502.xml">d</a>
<a href="https://gljz.hr/cjenici/arhiva/37268254106_Ljekarna_Kamenita-9-Zagreb_13_Roba_001_20261206_0605.xml">e</a>
<a href="https://gljz.hr/slike/logo.xml">f</a>
</body></html>
"""


def test_parse_index_picks_latest_per_store(crawler):
    urls = crawler.parse_index(INDEX_HTML, datetime.date(2026, 12, 6))
    # One URL per store for the date: store 05 and store 13; files from
    # other dates and non-matching links are skipped.
    assert len(urls) == 2
    # Store 05 has three files for the date (two name forms, two times);
    # the last publication wins.
    assert any("20261206_0730" in url for url in urls)
    assert not any("20261205" in url for url in urls)
    assert not any("logo.xml" in url for url in urls)
    assert any("Kamenita-9-Zagreb_13" in url for url in urls)


def test_parse_index_no_files_for_date(crawler):
    with pytest.raises(ValueError, match="No price list found"):
        crawler.parse_index(INDEX_HTML, datetime.date(2026, 12, 7))
