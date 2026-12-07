"""Tests for the Prima Pharme adapter (issue #530).

Parser tests run against both REAL published files under
tests/fixtures/prima_pharme/ (downloaded 2026-12-07 from
https://ljekarne-prima-farmacia.hr/cjenik-proizvoda/), so the maps are
pinned to what the chain actually publishes: UTF-8 with BOM, ";"
delimiter, dot decimal prices, and the NN 132/2026 shape (one price
column plus a DA/NE sale flag and an availability column, no separate
sale price).

The index-page and network paths are mocked; no test touches the network.
"""

import csv
import datetime
from decimal import Decimal
from io import StringIO
from pathlib import Path

import pytest

from crawler.store.prima_pharme import PrimaPharmeCrawler

FIXTURES = Path(__file__).resolve().parents[2] / "fixtures" / "prima_pharme"
FIXTURE_FILES = [
    "proizvodi-webshop-hrvatskih-velikana-19-21276-vrgorac-web-44-20261202T011617.csv",
    "proizvodi-webshop-hrvatskih-velikana-19-21276-vrgorac-web-59-20261207T011617.csv",
]

INDEX_HTML = """
<html><body>
<a href="/upload_data/digital_pricelists/public/web/aaa/proizvodi-webshop-hrvatskih-velikana-19-21276-vrgorac-web-59-20261207T011617.csv">dan 1</a>
<a href="/upload_data/digital_pricelists/public/web/aaa/usluge-webshop-hrvatskih-velikana-19-21276-vrgorac-web-59-20261207T011617.csv">usluge 1</a>
<a href="/upload_data/digital_pricelists/public/web/bbb/proizvodi-webshop-hrvatskih-velikana-19-21276-vrgorac-web-44-20261202T011617.csv">dan 2</a>
<a href="/upload_data/digital_pricelists/public/web/ccc/proizvodi-webshop-some-other-street-7-10000-zagreb-web-40-20261201T011617.csv">dan 3</a>
</body></html>
"""


@pytest.fixture(scope="module")
def crawler():
    return PrimaPharmeCrawler()


@pytest.fixture(scope="module")
def fixture_texts():
    """The raw text of both real files, as utf-8-sig (BOM stripped)."""
    return {
        name: (FIXTURES / name).read_text(encoding="utf-8-sig")
        for name in FIXTURE_FILES
    }


def raw_rows(text):
    return list(csv.DictReader(StringIO(text), delimiter=";"))


def test_chain_and_index_url():
    assert PrimaPharmeCrawler.CHAIN == "prima_pharme"
    assert PrimaPharmeCrawler.INDEX_URL == (
        "https://ljekarne-prima-farmacia.hr/cjenik-proizvoda/"
    )


@pytest.mark.parametrize("name", FIXTURE_FILES)
def test_real_file_parses_every_non_gift_row(crawler, fixture_texts, name):
    """No row of either real file is dropped except the price-0 free
    items, counted independently from the raw CSV."""
    text = fixture_texts[name]
    products = crawler.parse_csv(text, delimiter=";")
    rows = raw_rows(text)
    n_gift = sum(1 for r in rows if Decimal(r["maloprodajna_cijena"]) == 0)
    assert len(products) == len(rows) - n_gift
    assert n_gift > 0  # the gift rows really exist in both files


@pytest.mark.parametrize("name", FIXTURE_FILES)
def test_price_matches_the_published_value(crawler, fixture_texts, name):
    """Prices parse with the dot decimal separator as published."""
    text = fixture_texts[name]
    rows = [r for r in raw_rows(text) if Decimal(r["maloprodajna_cijena"]) != 0]
    products = crawler.parse_csv(text, delimiter=";")
    assert len(products) == len(rows)
    for row, product in zip(rows, products):
        assert product.price == Decimal(row["maloprodajna_cijena"])
        assert product.price > 0


@pytest.mark.parametrize("name", FIXTURE_FILES)
def test_product_id_and_name_from_file(crawler, fixture_texts, name):
    text = fixture_texts[name]
    rows = [r for r in raw_rows(text) if Decimal(r["maloprodajna_cijena"]) != 0]
    products = crawler.parse_csv(text, delimiter=";")
    assert [p.product_id for p in products] == [r["sifra"] for r in rows]
    # Text fields are whitespace-stripped by the parser (base contract);
    # some raw names carry a trailing non-breaking space.
    assert [p.product for p in products] == [r["naziv"].strip() for r in rows]


def test_unit_price_kept_when_published(crawler):
    row = {
        "naziv": "TEST",
        "sifra": "T1",
        "marka": "T",
        "jedinica_mjere": "kom",
        "cijena_za_jedinicu_mjere": "173.70",
        "maloprodajna_cijena": "17.37",
        "poseban_oblik_prodaje": "ne",
        "naziv_posebnog_oblika_prodaje": "",
        "sidrena_cijena": "17.37",
        "barkod": "1234567890123",
        "dostupnost": "dostupno",
    }
    assert crawler.parse_csv_row(row).unit_price == Decimal("173.70")


def test_unit_price_falls_back_to_price(crawler):
    """The chain publishes cijena_za_jedinicu_mjere empty on many rows
    (3031 of 6739 in the 2026-12-02 file); the unit price then equals the
    price (base.fix_product_data)."""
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
    assert crawler.parse_csv_row(row).unit_price == Decimal("99.99")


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
        "barkod": "3858882910613",
        "dostupnost": "dostupno",
    }
    assert crawler.parse_csv_row(row).barcode == "3858882910613"


def test_empty_barcode_falls_back_to_chain_id(crawler):
    """1300 rows of the 2026-12-07 file have no EAN; the fallback barcode
    is prima_pharme:<sifra>."""
    row = {
        "naziv": "TEST",
        "sifra": "0600446",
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
    assert crawler.parse_csv_row(row).barcode == "prima_pharme:0600446"


def test_availability_mapping(crawler):
    base = {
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
    }
    assert crawler.parse_csv_row({**base, "dostupnost": "dostupno"}).available is True
    assert (
        crawler.parse_csv_row({**base, "dostupnost": "nedostupno"}).available is False
    )


def test_sale_flag_and_special_price(crawler):
    """The DA/NE sale flag (poseban_oblik_prodaje) with no separate sale
    price column: on sale rows the published price is stored as both the
    regular and the special price (issue #37 shape); off-sale rows keep
    special_price None. The sale name comes from
    naziv_posebnog_oblika_prodaje ("Snižena cijena")."""
    base = {
        "naziv": "A",
        "sifra": "1",
        "marka": "M",
        "jedinica_mjere": "kom",
        "cijena_za_jedinicu_mjere": "",
        "maloprodajna_cijena": "50.00",
        "sidrena_cijena": "60.00",
        "barkod": "1",
        "dostupnost": "dostupno",
    }

    off = crawler.parse_csv_row(
        {**base, "poseban_oblik_prodaje": "ne", "naziv_posebnog_oblika_prodaje": ""}
    )
    assert off.special_price is None
    assert off.special_sale_type is None

    on = crawler.parse_csv_row(
        {
            **base,
            "poseban_oblik_prodaje": "da",
            "naziv_posebnog_oblika_prodaje": "Snižena cijena",
        }
    )
    assert on.special_price == Decimal("50.00")
    assert on.price == Decimal("50.00")
    assert on.special_sale_type == "Snižena cijena"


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
            "maloprodajna_cijena": "22.74",
            "poseban_oblik_prodaje": "ne",
            "naziv_posebnog_oblika_prodaje": "",
            "sidrena_cijena": "28.42",
            "barkod": "1",
            "dostupnost": "dostupno",
        }
    )
    assert product.anchor_price == Decimal("28.42")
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


def test_zero_price_gift_row_is_skipped(crawler):
    """Price-0 rows are free items bundled with a purchase and are not
    for sale; keep_row skips them."""
    crawler._skipped_zero_price = 0
    gift = {
        "naziv": "GRATIS",
        "sifra": "G1",
        "marka": "M",
        "jedinica_mjere": "kom",
        "cijena_za_jedinicu_mjere": "0.00",
        "maloprodajna_cijena": "0.00",
        "poseban_oblik_prodaje": "ne",
        "naziv_posebnog_oblika_prodaje": "",
        "sidrena_cijena": "",
        "barkod": "1",
        "dostupnost": "nedostupno",
    }
    assert crawler.keep_row(gift) is False
    assert crawler._skipped_zero_price == 1
    assert crawler.keep_row({**gift, "maloprodajna_cijena": "1.00"}) is True


def test_missing_required_column_raises(crawler):
    text = "naziv;sifra;marka\nA;1;M\n"
    with pytest.raises(ValueError, match="Missing required column"):
        crawler.parse_csv(text, delimiter=";")


def test_parse_store_from_filename(crawler):
    store = crawler.parse_store_from_filename(
        "proizvodi-webshop-hrvatskih-velikana-19-21276-vrgorac"
        "-web-59-20261207T011617.csv"
    )
    assert store is not None
    assert store.chain == "prima_pharme"
    assert store.store_id == "hrvatskih-velikana-19-21276-vrgorac"
    assert store.store_type == "webshop"
    assert store.city == "Vrgorac"
    assert store.street_address == "Hrvatskih Velikana 19"
    assert store.zipcode == "21276"


def test_parse_store_from_unparseable_filename(crawler):
    assert crawler.parse_store_from_filename("neki-oblik.csv") is None


def test_get_index_returns_only_products_files_for_the_date(monkeypatch):
    crawler = PrimaPharmeCrawler()
    monkeypatch.setattr(crawler, "fetch_text", lambda url, **kw: INDEX_HTML)
    urls = crawler.get_index(datetime.date(2026, 12, 7))
    # Only the 2026-12-07 products file; the usluge file and the 2026-12-02
    # and 2026-12-01 files are excluded.
    assert urls == [
        "https://ljekarne-prima-farmacia.hr/upload_data/digital_pricelists/"
        "public/web/aaa/proizvodi-webshop-hrvatskih-velikana-19-21276-vrgorac"
        "-web-59-20261207T011617.csv"
    ]


def test_get_index_paginates_to_older_dates(monkeypatch):
    """The wanted date is on page 2; page 1 holds only newer dates."""
    crawler = PrimaPharmeCrawler()
    pages = {
        1: '<a href="/x/proizvodi-a-web-1-20261207T011617.csv">nov</a>',
        2: '<a href="/x/proizvodi-b-web-1-20261201T011617.csv">star</a>',
    }
    fetched = []

    def fake_fetch(url, **kw):
        fetched.append(url)
        page = int(url.rsplit("=", 1)[1]) if "=" in url else 1
        return pages[page]

    monkeypatch.setattr(crawler, "fetch_text", fake_fetch)
    urls = crawler.get_index(datetime.date(2026, 12, 1))
    assert urls == [
        "https://ljekarne-prima-farmacia.hr/x/proizvodi-b-web-1-20261201T011617.csv"
    ]
    assert len(fetched) == 2  # stopped after finding it on page 2


def test_get_index_without_file_for_the_date_raises(monkeypatch):
    crawler = PrimaPharmeCrawler()
    monkeypatch.setattr(crawler, "fetch_text", lambda url, **kw: INDEX_HTML)
    with pytest.raises(ValueError, match="No price list found"):
        crawler.get_index(datetime.date(2026, 1, 1))


def test_get_all_products_returns_the_webshop_store(monkeypatch, fixture_texts):
    """End to end over a mocked index and a real fixture CSV."""
    crawler = PrimaPharmeCrawler()
    text = fixture_texts[FIXTURE_FILES[0]]

    def fake_fetch(url, **kw):
        if url == PrimaPharmeCrawler.INDEX_URL:
            return INDEX_HTML
        return text

    monkeypatch.setattr(crawler, "fetch_text", fake_fetch)
    stores = crawler.get_all_products(datetime.date(2026, 12, 7))
    assert len(stores) == 1
    store = stores[0]
    assert store.chain == "prima_pharme"
    assert store.store_id == "hrvatskih-velikana-19-21276-vrgorac"
    assert store.store_type == "webshop"
    assert store.city == "Vrgorac"
    assert store.zipcode == "21276"
    rows = raw_rows(text)
    n_gift = sum(1 for r in rows if Decimal(r["maloprodajna_cijena"]) == 0)
    assert len(store.items) == len(rows) - n_gift


def test_get_all_products_without_file_for_the_date(monkeypatch):
    """A missing daily file is a normal gap: no stores, no error."""
    crawler = PrimaPharmeCrawler()
    monkeypatch.setattr(crawler, "fetch_text", lambda url, **kw: INDEX_HTML)
    assert crawler.get_all_products(datetime.date(2026, 1, 1)) == []


@pytest.mark.parametrize("name", FIXTURE_FILES)
def test_real_files_have_the_expected_shape(crawler, fixture_texts, name):
    """Pin the published shape on both real files: availability is
    populated on every row, the anchor price is on every row with no
    date, and the sale rows carry the published sale name and price."""
    text = fixture_texts[name]
    rows = raw_rows(text)
    products = crawler.parse_csv(text, delimiter=";")

    assert all(p.available is not None for p in products)
    assert all(p.anchor_price is not None for p in products)
    assert all(p.anchor_price_date is None for p in products)

    on_sale_raw = [r for r in rows if r["poseban_oblik_prodaje"] == "da"]
    assert on_sale_raw  # both files really have sale rows
    on_sale = [p for p in products if p.special_price is not None]
    assert len(on_sale) == len(on_sale_raw)
    for product in on_sale:
        assert product.special_sale_type == "Snižena cijena"
        assert product.special_price == product.price
    off_sale = [p for p in products if p.special_price is None]
    assert all(p.special_sale_type is None for p in off_sale)
