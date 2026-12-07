"""
Unit tests for the eKupi XML adapter.

The parser tests run against the two real published files (trimmed leading
excerpts, see tests/fixtures/ekupi/ and adapter-ekupi-report.md), so the
assertions are against what eKupi actually publishes, not a hand-made sample.
"""

import datetime
from decimal import Decimal
from pathlib import Path

import pytest
from lxml import etree  # type: ignore

from crawler.store.ekupi import EkupiCrawler

FIXTURES = Path(__file__).resolve().parents[2] / "fixtures" / "ekupi"

# The real file name the chain published on 2026-12-07; the store details
# come from it, not from the XML.
FILE_URL = (
    "https://www.ekupi.hr/medias/sys_master/price-list-reports/price-list-reports/"
    "h0f/h77/17059255648286/67567085531-ekupi-d.o.o-internetska-trgovina-"
    "Buzinski-prilaz-10-10010-Buzin-WEB01-CJENIK-ROBE-069-20261207-0700.xml"
    "?attachment=true"
)


@pytest.fixture(scope="module")
def crawler():
    return EkupiCrawler()


@pytest.fixture(scope="module")
def file_20261207(crawler):
    content = (FIXTURES / "20261207-excerpt.xml").read_text(encoding="utf-8")
    return crawler.parse_xml(content, FILE_URL)


@pytest.fixture(scope="module")
def file_20261206(crawler):
    content = (FIXTURES / "20261206-excerpt.xml").read_text(encoding="utf-8")
    return crawler.parse_xml(content, FILE_URL)


@pytest.fixture(scope="module")
def all_products(file_20261207, file_20261206):
    return list(file_20261207.items) + list(file_20261206.items)


def test_fixture_files_exist():
    assert (FIXTURES / "20261207-excerpt.xml").is_file()
    assert (FIXTURES / "20261206-excerpt.xml").is_file()


def test_store_from_file_name(crawler):
    store = crawler.parse_store(FILE_URL)
    assert store.chain == "ekupi"
    assert store.store_id == "WEB01"
    assert store.store_type == "webshop"
    assert store.city == "Buzin"
    assert store.zipcode == "10010"
    assert store.street_address == "Buzinski prilaz 10"


def test_whole_files_parse(file_20261207, file_20261206):
    # Both excerpts are complete, well-formed files; every row parses
    for store in (file_20261207, file_20261206):
        assert store.chain == "ekupi"
        assert store.items
        assert all(p.product_id for p in store.items)
        assert all(p.price is not None for p in store.items)


def test_prices_parse_with_decimal_point(all_products):
    # eKupi publishes decimal points ("14.99"); the base parser also accepts
    # a decimal comma, which is checked separately below.
    for p in all_products:
        assert p.price == p.price.quantize(Decimal("0.01"))
        assert p.price > 0


def test_parse_price_accepts_decimal_comma():
    # The chain doesn't use it today, but NN files may switch
    assert EkupiCrawler.parse_price("12,99") == Decimal("12.99")
    assert EkupiCrawler.parse_price("12.99") == Decimal("12.99")
    assert EkupiCrawler.parse_price("1.234,56") == Decimal("1234.56")


def test_unit_price(all_products):
    # Rows with a unit publish one; rows without it fall back to the price
    with_unit = [p for p in all_products if p.unit]
    assert with_unit, "the real files carry unit-priced rows"
    for p in with_unit:
        assert p.unit_price is not None
    for p in all_products:
        if not p.unit:
            assert p.unit_price == p.price


def test_unit_price_value(crawler):
    # A real row from the 2026-12-07 file: kg-priced item, 1.33 EUR/kg
    content = (FIXTURES / "20261207-excerpt.xml").read_text(encoding="utf-8")
    root = etree.fromstring(content.encode("utf-8"))
    elem = next(
        e
        for e in root.xpath("//product")
        if (e.findtext("jedinica_mjere") or "") == "kg"
        and (e.findtext("cijena_za_jedinicu_mjere") or "").strip()
    )
    product = crawler.parse_xml_product(elem)
    assert product.unit == "kg"
    assert product.unit_price < product.price


def test_barcode(all_products):
    # The chain leaves <barkod> empty for many rows; the base fills
    # "<chain>:<product_id>" so the barcode stays unique. Published barcodes
    # are alphanumeric, occasionally with separators: manufacturer part
    # numbers ("5727BKTU81"), several codes comma-separated
    # ("695929017545,0695929017545"), or a ".001" variant suffix.
    real = [p for p in all_products if not p.barcode.startswith("ekupi:")]
    synthetic = [p for p in all_products if p.barcode.startswith("ekupi:")]
    assert real and synthetic
    for p in real:
        assert p.barcode.replace("-", "").replace(",", "").replace(".", "").isalnum()
    for p in synthetic:
        # product_id is filled for every row, so the fallback is too
        assert p.barcode == f"ekupi:{p.product_id}"


def test_availability_mapping(all_products):
    # <dostupnost> DOSTUPNO/NEDOSTUPNO must map to True/False; the real
    # files carry both values.
    values = {p.available for p in all_products}
    assert values == {True, False}


def test_availability_against_source(all_products, file_20261207):
    content = (FIXTURES / "20261207-excerpt.xml").read_text(encoding="utf-8")
    root = etree.fromstring(content.encode("utf-8"))
    elems = root.xpath("//product")
    assert len(elems) == len(file_20261207.items)
    for elem, product in zip(elems, file_20261207.items):
        expected = elem.findtext("dostupnost") == "DOSTUPNO"
        assert product.available is expected


def test_sale_flag_mapping(all_products, file_20261207):
    # <poseban_oblik_prodaje> DA rows carry the sale name and the published
    # price is mirrored into special_price (issue #507 depends on this).
    da = [p for p in all_products if p.special_sale_type]
    assert da, "the real files carry sale rows"
    for p in da:
        assert p.special_price == p.price

    content = (FIXTURES / "20261207-excerpt.xml").read_text(encoding="utf-8")
    root = etree.fromstring(content.encode("utf-8"))
    for elem, product in zip(root.xpath("//product"), file_20261207.items):
        flag = elem.findtext("poseban_oblik_prodaje")
        if flag == "DA":
            assert product.special_sale_type == (
                elem.findtext("naziv_posebnog_oblika_prodaje") or ""
            )
            assert product.special_price == product.price
        else:
            assert product.special_sale_type is None
            assert product.special_price is None


def test_anchor_price(all_products, file_20261207):
    # <sidrena_cijena> and the per-row <sidreni_datum> must both arrive;
    # the date is ISO-formatted.
    anchored = [p for p in all_products if p.anchor_price is not None]
    assert anchored
    for p in anchored:
        assert p.anchor_price_date is not None
        datetime.date.fromisoformat(p.anchor_price_date)

    content = (FIXTURES / "20261207-excerpt.xml").read_text(encoding="utf-8")
    root = etree.fromstring(content.encode("utf-8"))
    for elem, product in zip(root.xpath("//product"), file_20261207.items):
        sidrena = (elem.findtext("sidrena_cijena") or "").strip()
        if sidrena:
            assert product.anchor_price == Decimal(sidrena)
            assert product.anchor_price_date == EkupiCrawler.parse_anchor_date(
                elem.findtext("sidreni_datum") or ""
            )
        else:
            assert product.anchor_price is None
            assert product.anchor_price_date is None


def test_row_filtering_skips_priceless_rows():
    # A row with all three price tags empty is not a product for sale.
    # A fresh crawler: the counter accumulates across parse_xml calls.
    crawler = EkupiCrawler()
    xml = (
        "<?xml version='1.0' encoding='UTF-8'?><priceList>"
        "<product><naziv>Testena artikl</naziv><sifra>T1</sifra><marka/>"
        "<jedinica_mjere/><cijena_za_jedinicu_mjere/><mpc/>"
        "<poseban_oblik_prodaje>NE</poseban_oblik_prodaje>"
        "<naziv_posebnog_oblika_prodaje/><sidrena_cijena/>"
        "<sidreni_datum/><barkod/><dostupnost>DOSTUPNO</dostupnost></product>"
        "</priceList>"
    )
    store = crawler.parse_xml(xml, FILE_URL)
    assert store.items == []
    assert crawler._skipped_no_price == 1


def test_missing_required_tag_abandons_file(crawler):
    # A breaking structure change must raise, not parse garbage
    xml = (
        "<?xml version='1.0' encoding='UTF-8'?><priceList>"
        "<product><naziv>Samo naziv</naziv></product>"
        "</priceList>"
    )
    with pytest.raises(ValueError, match="Missing required"):
        crawler.parse_xml(xml, FILE_URL)


def test_get_file_urls_matches_date(crawler):
    # The index page links are matched by the date in the file name; check
    # the date pattern against the real file names.
    assert (
        crawler.DATE_PATTERN.search(
            "67567085531-ekupi-d.o.o-...-WEB01-CJENIK-ROBE-069-20261207-0700.xml"
        ).group(1)
        == "20261207"
    )
    assert (
        crawler.DATE_PATTERN.search("...-CJENIK-ROBE-068-20261206-0700.xml").group(1)
        == "20261206"
    )
