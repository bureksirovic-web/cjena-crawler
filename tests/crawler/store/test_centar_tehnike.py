"""Tests for the Centar tehnike adapter (issue #516).

Parser tests run against both REAL published files under
tests/fixtures/centar_tehnike/ (downloaded 2026-12-07 from
https://www.centar-tehnike.hr/cjenik-proizvoda/), so the maps are pinned
to what the chain actually publishes: UTF-8 with BOM, ";" delimiter, dot
decimal prices, and the NN 132/2026 shape (one price column plus a DA/NE
sale flag and an availability column, no separate sale price).

The index-page and network paths are mocked; no test touches the network.
"""

import datetime
from decimal import Decimal
from pathlib import Path

import pytest

from crawler.store.centar_tehnike import CentarTehnikeCrawler

FIXTURES = Path(__file__).resolve().parents[2] / "fixtures" / "centar_tehnike"
FIXTURE_FILES = [
    "proizvodi-web-webshop-web1-82-20261207T012205.csv",
    "proizvodi-web-webshop-web1-79-20261206T012205.csv",
]

INDEX_HTML = """
<html><body>
<a href="/upload_data/digital_pricelists/public/web1/aaa/proizvodi-web-webshop-web1-82-20261207T012205.csv">dan 1</a>
<a href="/upload_data/digital_pricelists/public/web1/bbb/proizvodi-web-webshop-web1-79-20261206T012205.csv">dan 2</a>
<a href="/upload_data/digital_pricelists/public/web1/ccc/proizvodi-web-shop-web2-83-20261208T012205.csv">dan 3</a>
</body></html>
"""


@pytest.fixture(scope="module")
def crawler():
    return CentarTehnikeCrawler()


@pytest.fixture(scope="module")
def fixture_texts():
    """The raw text of both real files, as utf-8-sig (BOM stripped)."""
    return {
        name: (FIXTURES / name).read_text(encoding="utf-8-sig")
        for name in FIXTURE_FILES
    }


def test_chain_and_index_url():
    assert CentarTehnikeCrawler.CHAIN == "centar_tehnike"
    assert CentarTehnikeCrawler.INDEX_URL == (
        "https://www.centar-tehnike.hr/cjenik-proizvoda/"
    )


@pytest.mark.parametrize("name", FIXTURE_FILES)
def test_real_file_parses_every_row(crawler, fixture_texts, name):
    """No row of either real file is dropped by the parser."""
    text = fixture_texts[name]
    products = crawler.parse_csv(text, delimiter=";")
    n_lines = len(text.splitlines()) - 1  # minus the header
    assert len(products) == n_lines


@pytest.mark.parametrize("name", FIXTURE_FILES)
def test_price_matches_the_published_value(crawler, fixture_texts, name):
    """Prices parse with the dot decimal separator as published."""
    import csv
    from io import StringIO

    rows = list(csv.DictReader(StringIO(fixture_texts[name]), delimiter=";"))
    products = crawler.parse_csv(fixture_texts[name], delimiter=";")
    assert len(products) == len(rows)
    for row, product in zip(rows, products):
        assert product.price == Decimal(row["maloprodajna_cijena"])
        assert product.price > 0


def test_unit_price_falls_back_to_price(crawler):
    """The chain publishes cijena_za_jedinicu_mjere empty; unit price then
    equals the price (base.fix_product_data)."""
    row = {
        "naziv": "TEST",
        "sifra": "T1",
        "marka": "T",
        "jedinica_mjere": "kom",
        "cijena_za_jedinicu_mjere": "",
        "maloprodajna_cijena": "99.99",
        "poseban_oblik_prodaje": "ne",
        "naziv_posebnog_oblika_prodaje": "",
        "sidrena_cijena": "109.99",
        "barkod": "1234567890123",
        "dostupnost": "dostupno",
    }
    product = crawler.parse_csv_row(row)
    assert product.unit_price == Decimal("99.99")


def test_barcode_from_file(crawler):
    row = {
        "naziv": "TEST",
        "sifra": "T1",
        "marka": "T",
        "jedinica_mjere": "kom",
        "cijena_za_jedinicu_mjere": "",
        "maloprodajna_cijena": "10.00",
        "poseban_oblik_prodaje": "ne",
        "naziv_posebnog_oblika_prodaje": "",
        "sidrena_cijena": "12.00",
        "barkod": "4242002802558",
        "dostupnost": "dostupno",
    }
    assert crawler.parse_csv_row(row).barcode == "4242002802558"


def test_empty_barcode_falls_back_to_chain_id(crawler):
    """2822 rows of the 2026-12-07 file have no EAN; the fallback barcode
    is centar_tehnike:<sifra>."""
    row = {
        "naziv": "TEST",
        "sifra": "alfCom15Ant",
        "marka": "T",
        "jedinica_mjere": "kom",
        "cijena_za_jedinicu_mjere": "",
        "maloprodajna_cijena": "10.00",
        "poseban_oblik_prodaje": "ne",
        "naziv_posebnog_oblika_prodaje": "",
        "sidrena_cijena": "12.00",
        "barkod": "",
        "dostupnost": "dostupno",
    }
    assert crawler.parse_csv_row(row).barcode == "centar_tehnike:alfCom15Ant"


def test_long_synthetic_barcode_is_truncated(crawler):
    """products.ean is VARCHAR(50); the importer drops longer barcodes. One
    real row has a 37-character sifra and no EAN, so the fallback is
    truncated to 50 characters instead of losing the row."""
    row = {
        "naziv": "Maska HONOR Choice 200 Pro TPU Bijela",
        "sifra": "Maska HONOR Choice 200 Pro TPU Bijela",
        "marka": "Honor",
        "jedinica_mjere": "kom",
        "cijena_za_jedinicu_mjere": "",
        "maloprodajna_cijena": "14.99",
        "poseban_oblik_prodaje": "ne",
        "naziv_posebnog_oblika_prodaje": "",
        "sidrena_cijena": "14.99",
        "barkod": "",
        "dostupnost": "dostupno",
    }
    barcode = crawler.parse_csv_row(row).barcode
    assert len(barcode) == 50
    assert barcode == "centar_tehnike:Maska HONOR Choice 200 Pro TPU Bije"


def test_availability_mapping(crawler):
    assert (
        crawler.parse_csv_row(
            {
                "naziv": "A",
                "sifra": "1",
                "marka": "M",
                "jedinica_mjere": "kom",
                "cijena_za_jedinicu_mjere": "",
                "maloprodajna_cijena": "1.00",
                "poseban_oblik_prodaje": "ne",
                "naziv_posebnog_oblika_prodaje": "",
                "sidrena_cijena": "1.00",
                "barkod": "1",
                "dostupnost": "dostupno",
            }
        ).available
        is True
    )
    assert (
        crawler.parse_csv_row(
            {
                "naziv": "A",
                "sifra": "1",
                "marka": "M",
                "jedinica_mjere": "kom",
                "cijena_za_jedinicu_mjere": "",
                "maloprodajna_cijena": "1.00",
                "poseban_oblik_prodaje": "ne",
                "naziv_posebnog_oblika_prodaje": "",
                "sidrena_cijena": "1.00",
                "barkod": "1",
                "dostupnost": "nedostupno",
            }
        ).available
        is False
    )


def test_sale_flag_and_special_price(crawler):
    """The DA/NE sale flag (poseban_oblik_prodaje) with no separate sale
    price column: on sale rows the published price is stored as both the
    regular and the special price (issue #37 shape); off-sale rows keep
    special_price None."""
    base = {
        "naziv": "A",
        "sifra": "1",
        "marka": "M",
        "jedinica_mjere": "kom",
        "cijena_za_jedinicu_mjere": "",
        "maloprodajna_cijena": "50.00",
        "naziv_posebnog_oblika_prodaje": "",
        "sidrena_cijena": "60.00",
        "barkod": "1",
        "dostupnost": "dostupno",
    }

    off = crawler.parse_csv_row({**base, "poseban_oblik_prodaje": "ne"})
    assert off.special_price is None
    assert off.special_sale_type is None

    on = crawler.parse_csv_row({**base, "poseban_oblik_prodaje": "da"})
    assert on.special_price == Decimal("50.00")
    assert on.price == Decimal("50.00")

    named = crawler.parse_csv_row(
        {
            **base,
            "poseban_oblik_prodaje": "ne",
            "naziv_posebnog_oblika_prodaje": "AKCIJA",
        }
    )
    assert named.special_sale_type == "AKCIJA"
    assert named.special_price == Decimal("50.00")


def test_anchor_price_and_no_date(crawler):
    """sidrena_cijena parses as a price; the header states no reference
    date, so anchor_price_date stays None."""
    product = crawler.parse_csv_row(
        {
            "naziv": "A",
            "sifra": "1",
            "marka": "M",
            "jedinica_mjere": "kom",
            "cijena_za_jedinicu_mjere": "",
            "maloprodajna_cijena": "396.00",
            "poseban_oblik_prodaje": "ne",
            "naziv_posebnog_oblika_prodaje": "",
            "sidrena_cijena": "398.00",
            "barkod": "1",
            "dostupnost": "dostupno",
        }
    )
    assert product.anchor_price == Decimal("398.00")
    assert product.anchor_price_date is None


def test_zero_anchor_price_is_none(crawler):
    """A 0 anchor price means the chain publishes none (base contract)."""
    product = crawler.parse_csv_row(
        {
            "naziv": "A",
            "sifra": "1",
            "marka": "M",
            "jedinica_mjere": "kom",
            "cijena_za_jedinicu_mjere": "",
            "maloprodajna_cijena": "10.00",
            "poseban_oblik_prodaje": "ne",
            "naziv_posebnog_oblika_prodaje": "",
            "sidrena_cijena": "0.00",
            "barkod": "1",
            "dostupnost": "dostupno",
        }
    )
    assert product.anchor_price is None


@pytest.mark.parametrize("name", FIXTURE_FILES)
def test_real_files_have_the_expected_shape(crawler, fixture_texts, name):
    """Pin the published shape: availability and sale flags are populated
    on every row of both real files."""
    products = crawler.parse_csv(fixture_texts[name], delimiter=";")
    assert products
    assert all(p.available is not None for p in products)
    # Every row of both files is off-sale on the DA/NE flag.
    assert all(p.special_price is None for p in products)
    assert all(p.anchor_price is not None for p in products)
    assert all(p.anchor_price_date is None for p in products)


def test_missing_required_column_raises(crawler):
    text = "naziv;sifra;marka\nA;1;M\n"
    with pytest.raises(ValueError, match="Missing required column"):
        crawler.parse_csv(text, delimiter=";")


def test_get_index_picks_the_latest_export_for_the_date(monkeypatch):
    crawler = CentarTehnikeCrawler()
    monkeypatch.setattr(crawler, "fetch_text", lambda url, **kw: INDEX_HTML)
    url = crawler.get_index(datetime.date(2026, 12, 7))
    assert url.endswith("web1-82-20261207T012205.csv")


def test_get_index_without_file_for_the_date_raises(monkeypatch):
    crawler = CentarTehnikeCrawler()
    monkeypatch.setattr(crawler, "fetch_text", lambda url, **kw: INDEX_HTML)
    with pytest.raises(ValueError, match="No price list found"):
        crawler.get_index(datetime.date(2026, 1, 1))


def test_get_all_products_returns_the_webshop_store(monkeypatch, fixture_texts):
    """End to end over a mocked index and a real fixture CSV."""
    crawler = CentarTehnikeCrawler()

    def fake_fetch(url, **kw):
        if url == CentarTehnikeCrawler.INDEX_URL:
            return INDEX_HTML
        return fixture_texts[FIXTURE_FILES[0]]

    monkeypatch.setattr(crawler, "fetch_text", fake_fetch)
    stores = crawler.get_all_products(datetime.date(2026, 12, 7))
    assert len(stores) == 1
    store = stores[0]
    assert store.chain == "centar_tehnike"
    assert store.store_id == "webshop"
    assert store.store_type == "webshop"
    assert store.city == "Osijek"
    assert len(store.items) == 16523


def test_get_all_products_without_file_for_the_date(monkeypatch):
    """A missing daily file is a normal gap: no stores, no error."""
    crawler = CentarTehnikeCrawler()
    monkeypatch.setattr(crawler, "fetch_text", lambda url, **kw: INDEX_HTML)
    assert crawler.get_all_products(datetime.date(2026, 1, 1)) == []
