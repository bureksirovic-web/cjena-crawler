"""Tests for the Ljekarna Splitsko-dalmatinske županije (SDŽ) adapter
(bureksirovic-web/cjena-hr#967).

Parser tests run against REAL published files saved under
evidence/sdz-967/ (downloaded 2026-12-09 from
https://www.ljekarnasdz.hr/cjenik), so the maps are pinned to what the
chain actually publishes: UTF-8 without BOM, CRLF, ";" delimiter, dot
decimal prices. Both CSV shapes the chain has published are covered — the
current ``ROBA`` shape (bazna_cijena anchor, ean_barkod) and the older
shape (sidrena_cijena anchor + sidrena_cijena_datum, dostupnost flag).

The price, unit, brand, quantity, unit-price, availability and sale-flag
mappings are pinned against the real fixtures (Luna FIX finding on PR
#211), so a regression in any of them fails the suite. Rows whose retail
price is missing or malformed are skipped by keep_row (Luna FIX finding
on PR #211, second round), a nonblank malformed price is logged before
the row is skipped (third round), and the blank-EAN barcode fallback is
pinned against synthetic rows.

The index page is a static DNN document list; its links carry no
human-readable text, so the store identity is reconstructed from the file
name. A name slug containing an underscore does not shift the name and
address fields (third round). The index-page and network paths are mocked;
no test touches the network. The real saved index page is parsed once to
prove the DNN markup is handled.
"""

import csv
import datetime
import logging
import runpy
import sys
from decimal import Decimal
from io import StringIO
from pathlib import Path

import pytest

from crawler.store.base import BaseCrawler
from crawler.store.ljekarna_sdz import LjekarnaSdzCrawler

EVIDENCE = Path(__file__).resolve().parents[1] / "evidence" / "sdz-967"

# Real current-shape (ROBA) price lists, saved 2026-12-09.
NEW_FIXTURES = [
    "ljekarna-grad-split-001-roba-20261208.CSV",
    "ljekarna-blatine-011-roba-20261208.CSV",
    "depo-zagvozd-030-roba-20261208.CSV",
]
# Real older-shape price list (sidrena_cijena / dostupnost), saved 2026-12-09.
OLD_FIXTURE = "biljni-preparati-007-oldformat-20261117.CSV"
# Real services file (skipped by the adapter, kept as evidence of the shape).
USLUGA_FIXTURE = "ljekarna-bacvice-002-usluga-20261201.CSV"
# The real index page, saved 2026-12-09.
INDEX_PAGE = "index-page.html"


@pytest.fixture(scope="module")
def crawler():
    return LjekarnaSdzCrawler()


def raw_rows(text):
    return list(csv.DictReader(StringIO(text), delimiter=";"))


def read_fixture(name):
    return (EVIDENCE / name).read_text(encoding="utf-8-sig")


def test_chain_and_index_url():
    assert LjekarnaSdzCrawler.CHAIN == "sdz"
    assert LjekarnaSdzCrawler.INDEX_URL == "https://www.ljekarnasdz.hr/cjenik"


# --- current-shape (ROBA) parsing ---------------------------------------


@pytest.mark.parametrize("name", NEW_FIXTURES)
def test_real_new_format_file_parses_every_priced_row(crawler, name):
    """No row of a real current-shape file is dropped except the price-0
    rows the chain publishes without a price, counted independently."""
    text = read_fixture(name)
    products = crawler.parse_csv(text, delimiter=";")
    rows = raw_rows(text)
    n_zero = sum(1 for r in rows if Decimal(r["maloprodajna_cijena"]) == 0)
    assert len(products) == len(rows) - n_zero
    assert len(products) > 5000  # the files really are full price lists


@pytest.mark.parametrize("name", NEW_FIXTURES)
def test_price_matches_the_published_value(crawler, name):
    """Prices parse with the dot decimal separator as published."""
    text = read_fixture(name)
    rows = [r for r in raw_rows(text) if Decimal(r["maloprodajna_cijena"]) != 0]
    products = crawler.parse_csv(text, delimiter=";")
    assert len(products) == len(rows)
    for row, product in zip(rows, products):
        assert product.price == Decimal(row["maloprodajna_cijena"])
        assert product.price > 0


@pytest.mark.parametrize("name", NEW_FIXTURES)
def test_product_id_and_name_from_file(crawler, name):
    text = read_fixture(name)
    rows = [r for r in raw_rows(text) if Decimal(r["maloprodajna_cijena"]) != 0]
    products = crawler.parse_csv(text, delimiter=";")
    assert [p.product_id for p in products] == [r["sifra"] for r in rows]
    # Text fields are whitespace-stripped by the parser (base contract).
    assert [p.product for p in products] == [r["naziv"].strip() for r in rows]


def test_anchor_price_from_bazna_cijena(crawler):
    """bazna_cijena is the NN 132/2026 base (anchor) price; the header
    states no reference date, so anchor_price_date stays None."""
    row = {
        "naziv": "A",
        "sifra": "1",
        "marka": "M",
        "neto_kolicina": "",
        "jedinica_mjere": "",
        "maloprodajna_cijena": "30.86",
        "poseban_oblik_prodaje": "",
        "cijena_za_jedinicu_mjere": "",
        "barkod": "1",
        "ean_barkod": "",
        "bazna_cijena": "23.74",
    }
    product = crawler.parse_csv_row(row)
    assert product.anchor_price == Decimal("23.74")
    assert product.anchor_price_date is None


# --- barcode columns ------------------------------------------------------


def test_barcode_prefers_ean_barkod(crawler):
    """ean_barkod is the full EAN-13; it wins over a truncated barkod."""
    row = {
        "naziv": "A",
        "sifra": "1",
        "maloprodajna_cijena": "5.00",
        "barkod": "858881054677",  # 12 digits, missing the leading digit
        "ean_barkod": "3858881054677",  # full EAN-13
    }
    assert crawler.parse_csv_row(row).barcode == "3858881054677"


def test_barcode_falls_back_to_barkod(crawler):
    """Rows with only barkod (no ean_barkod) keep barkod."""
    row = {
        "naziv": "A",
        "sifra": "1",
        "maloprodajna_cijena": "5.00",
        "barkod": "3838957025305",
        "ean_barkod": "",
    }
    assert crawler.parse_csv_row(row).barcode == "3838957025305"


@pytest.mark.parametrize("blank", ["", "   ", "\t"])
def test_present_but_blank_ean_barkod_keeps_barkod(crawler, blank):
    """A present-but-blank ean_barkod (empty or whitespace) must not
    discard a valid barkod: the stripped EAN falls back to the stripped
    barkod (Luna FIX finding on PR #211; verified already correct at
    921bab99, this test pins it)."""
    row = {
        "naziv": "A",
        "sifra": "1",
        "maloprodajna_cijena": "5.00",
        "barkod": " 3838957025305 ",  # stripped before the fallback
        "ean_barkod": blank,
    }
    assert crawler.parse_csv_row(row).barcode == "3838957025305"


def test_barcode_synthesizes_when_both_empty(crawler):
    """Rows with neither barcode column get the chain-scoped fallback
    barcode sdz:<sifra> (base.fix_product_data)."""
    row = {
        "naziv": "A",
        "sifra": "C019587",
        "maloprodajna_cijena": "5.00",
        "barkod": "",
        "ean_barkod": "",
    }
    assert crawler.parse_csv_row(row).barcode == "sdz:C019587"


# --- unit, brand, quantity and unit-price mappings ------------------------
# Luna FIX finding on PR #211: the mappings above price/availability were
# not asserted, so a regression in them could publish incorrect product
# data. The real fixtures carry the values (units on 6729/4942 rows), so
# the mappings are pinned against published files, not synthetic rows.


@pytest.mark.parametrize("name", NEW_FIXTURES + [OLD_FIXTURE])
def test_unit_maps_from_jedinica_mjere_verbatim(crawler, name):
    """jedinica_mjere maps to Product.unit exactly as published (case
    preserved, whitespace stripped); rows without a unit keep ""."""
    text = read_fixture(name)
    rows = [r for r in raw_rows(text) if Decimal(r["maloprodajna_cijena"]) != 0]
    products = crawler.parse_csv(text, delimiter=";")
    assert len(products) == len(rows)
    assert [p.unit for p in products] == [r["jedinica_mjere"].strip() for r in rows]
    # The fixtures really publish units, so the mapping is not vacuous.
    assert any(p.unit for p in products)


@pytest.mark.parametrize("name", NEW_FIXTURES)
def test_brand_and_quantity_map_from_current_shape(crawler, name):
    """marka -> brand and neto_kolicina -> quantity, whitespace-stripped;
    the fixtures carry real brands and quantities."""
    text = read_fixture(name)
    rows = [r for r in raw_rows(text) if Decimal(r["maloprodajna_cijena"]) != 0]
    products = crawler.parse_csv(text, delimiter=";")
    assert [p.brand for p in products] == [r["marka"].strip() for r in rows]
    assert [p.quantity for p in products] == [r["neto_kolicina"].strip() for r in rows]
    assert any(p.brand for p in products)
    assert any(p.quantity for p in products)


@pytest.mark.parametrize("name", NEW_FIXTURES + [OLD_FIXTURE])
def test_unit_price_mapping(crawler, name):
    """cijena_za_jedinicu_mjere maps to unit_price when published; rows
    without it fall back to the retail price (base.fix_product_data)."""
    text = read_fixture(name)
    rows = [r for r in raw_rows(text) if Decimal(r["maloprodajna_cijena"]) != 0]
    products = crawler.parse_csv(text, delimiter=";")
    n_published = 0
    for row, product in zip(rows, products):
        published = row["cijena_za_jedinicu_mjere"].strip()
        if published:
            n_published += 1
            assert product.unit_price == Decimal(published)
        else:
            assert product.unit_price == product.price
    assert n_published > 0  # the fixtures really publish unit prices


@pytest.mark.parametrize("name", NEW_FIXTURES)
def test_current_shape_publishes_no_availability(crawler, name):
    """The current shape carries no dostupnost column, so available stays
    None (absence must not be read as "unavailable", NN 101/2026)."""
    text = read_fixture(name)
    products = crawler.parse_csv(text, delimiter=";")
    assert {p.available for p in products} == {None}


# --- sale flag (poseban_oblik_prodaje) ------------------------------------


def test_on_special_flag_sets_special_price(crawler):
    """poseban_oblik_prodaje=DA arms the sale branch of fix_product_data:
    the published price is stored as special_price too (#37/#507
    semantics), keeping the row in the neutral NO_DISCOUNT state."""
    row = {
        "naziv": "A",
        "sifra": "1",
        "maloprodajna_cijena": "5.00",
        "poseban_oblik_prodaje": "DA",
        "barkod": "3838957025305",
    }
    product = crawler.parse_csv_row(row)
    assert product.price == Decimal("5.00")
    assert product.special_price == Decimal("5.00")


def test_sale_flag_empty_or_ne_leaves_special_price_none(crawler):
    """The chain publishes the flag empty so far (NE shapes too): no
    special_price is invented from it."""
    base = {
        "naziv": "A",
        "sifra": "1",
        "maloprodajna_cijena": "5.00",
        "barkod": "3838957025305",
    }
    assert crawler.parse_csv_row(base).special_price is None
    assert (
        crawler.parse_csv_row({**base, "poseban_oblik_prodaje": "NE"}).special_price
        is None
    )


def test_current_shape_sale_flag_is_empty(crawler):
    """The real fixtures publish poseban_oblik_prodaje empty: the sale
    branch is armed but dormant, and no row gains a special_price."""
    text = read_fixture(NEW_FIXTURES[0])
    rows = raw_rows(text)
    assert {r["poseban_oblik_prodaje"].strip() for r in rows} == {""}
    products = crawler.parse_csv(text, delimiter=";")
    assert all(p.special_price is None for p in products)


# --- rows without a valid price -------------------------------------------


def test_zero_price_row_is_skipped(crawler):
    """Rows the chain publishes without a price (0.00) are not for sale;
    keep_row skips them."""
    gift = {
        "naziv": "KAPA ZA TUŠIRANJE 100 kom",
        "sifra": "X1",
        "maloprodajna_cijena": "0.00",
    }
    assert crawler.keep_row(gift) is False
    assert crawler.keep_row({**gift, "maloprodajna_cijena": "1.00"}) is True


@pytest.mark.parametrize("price", ["", "   ", "abc", "12.34.5"])
def test_blank_or_malformed_price_row_is_skipped(crawler, price):
    """A blank or malformed retail price parses as None, which is not 0,
    so keep_row rejects the row instead of emitting it without a valid
    price (Luna FIX finding on PR #211)."""
    row = {
        "naziv": "A",
        "sifra": "1",
        "maloprodajna_cijena": price,
    }
    assert crawler.keep_row(row) is False


def test_missing_price_column_row_is_skipped(crawler):
    """A row without the price key at all parses as None too: skipped."""
    assert crawler.keep_row({"naziv": "A", "sifra": "1"}) is False


def test_rows_without_valid_price_are_not_emitted(crawler):
    """End to end: rows whose retail price is blank or malformed are
    dropped by keep_row before parsing, so parse_csv emits only the
    priced row — including a blank-retail row whose unit price would
    otherwise rescue it in fix_product_data (Luna FIX finding on PR
    #211)."""
    text = (
        "naziv;sifra;maloprodajna_cijena;cijena_za_jedinicu_mjere;barkod\n"
        "BLANK PRICE;X2;;5.00;3838957025305\n"
        "MALFORMED PRICE;X3;abc;;3838957025305\n"
        "PRICED;X4;5.00;;3838957025305\n"
    )
    products = crawler.parse_csv(text, delimiter=";")
    assert [p.product_id for p in products] == ["X4"]
    assert products[0].price == Decimal("5.00")


def test_zero_price_rows_exist_in_a_real_fixture():
    """The grad-split fixture really contains price-0 rows, so the skip
    path is exercised against a real file."""
    rows = raw_rows(read_fixture("ljekarna-grad-split-001-roba-20261208.CSV"))
    assert sum(1 for r in rows if Decimal(r["maloprodajna_cijena"]) == 0) == 2


# --- older-shape parsing --------------------------------------------------


def test_real_old_format_file_parses_every_row(crawler):
    """The older-shape file has no price-0 rows, so every row is kept."""
    text = read_fixture(OLD_FIXTURE)
    products = crawler.parse_csv(text, delimiter=";")
    rows = raw_rows(text)
    n_zero = sum(1 for r in rows if Decimal(r["maloprodajna_cijena"]) == 0)
    assert len(products) == len(rows) - n_zero
    assert len(products) > 5000


def test_old_format_anchor_and_availability(crawler):
    """The older shape maps sidrena_cijena -> anchor_price,
    sidrena_cijena_datum -> anchor_price_date and dostupnost -> available."""
    text = read_fixture(OLD_FIXTURE)
    rows = raw_rows(text)
    products = crawler.parse_csv(text, delimiter=";")
    assert len(products) == len(rows)
    # Spot-check a row that publishes an anchor price and a date.
    anchored = [
        (r, p)
        for r, p in zip(rows, products)
        if r["sidrena_cijena"].strip() and r["sidrena_cijena_datum"].strip()
    ]
    assert anchored, "the older fixture should contain anchored rows"
    row, product = anchored[0]
    assert product.anchor_price == Decimal(row["sidrena_cijena"])
    assert product.anchor_price_date == row["sidrena_cijena_datum"]
    # Availability is published as dostupno/nedostupno.
    assert {p.available for p in products} <= {True, False}
    assert any(p.available is False for p in products)


def test_old_format_vrsta_is_product(crawler):
    """Every older-shape row is vrsta=proizvod; the column is not mapped to
    a field but must not break parsing."""
    text = read_fixture(OLD_FIXTURE)
    rows = raw_rows(text)
    assert {r["vrsta"] for r in rows} == {"proizvod"}


# --- missing required column ---------------------------------------------


def test_missing_required_column_raises(crawler):
    text = "naziv;sifra\nA;1\n"  # no maloprodajna_cijena, no barkod
    with pytest.raises(ValueError, match="Missing required column"):
        crawler.parse_csv(text, delimiter=";")


# --- index-page filtering, dedupe and store identity ----------------------

# A realistic DNN document list: date folders (o-title + c-folder + l-file),
# a flat duplicate of a folder file (same basename), a services file, a file
# filed under the wrong date folder, and a file for another date.
INDEX_HTML = """
<html><body>
<div class="o-title">08.12.2026</div>
<ul class="c-folder">
  <li class="l-file"><a class="c-link"
      href="/Portals/0/adam/Documents/X/Files/08.12.2026/71474870971_LJEKARNA-BACVICE_KRALJA-ZVONIMIRA-2-21000-SPLIT_002_ROBA_001_20261208_0951.CSV"></a></li>
  <li class="l-file"><a class="c-link"
      href="/Portals/0/adam/Documents/X/Files/08.12.2026/71474870971_LJEKARNA-BACVICE_KRALJA-ZVONIMIRA-2-21000-SPLIT_002_USLUGA_001_20261208_0951.CSV"></a></li>
</ul>
<a href="/Portals/0/adam/Documents/X/Files/71474870971_LJEKARNA-BACVICE_KRALJA-ZVONIMIRA-2-21000-SPLIT_002_ROBA_001_20261208_0951.CSV"></a>
<div class="o-title">18.11.2026</div>
<ul class="c-folder">
  <li class="l-file"><a class="c-link"
      href="/Portals/0/adam/Documents/X/Files/18.11.2026/BILJNI-PREPARATI_ZAGREBACKA-13_007_001_20261119T080005.CSV"></a></li>
</ul>
<a href="/Portals/0/adam/Documents/X/Files/07.12.2026/71474870971_LJEKARNA-BACVICE_KRALJA-ZVONIMIRA-2-21000-SPLIT_002_ROBA_001_20261207_0951.CSV"></a>
</body></html>
"""


def test_get_index_filters_date_type_and_dedupes(monkeypatch):
    crawler = LjekarnaSdzCrawler()
    monkeypatch.setattr(crawler, "fetch_text", lambda url, **kw: INDEX_HTML)
    entries = crawler.get_index(datetime.date(2026, 12, 8))
    # Only the 002 ROBA file for 2026-12-08: the USLUGA file is skipped, the
    # flat duplicate is deduped by basename, and the 20261207 / 20261119
    # files are for other dates.
    assert len(entries) == 1
    url, store = entries[0]
    assert url == (
        "https://www.ljekarnasdz.hr/Portals/0/adam/Documents/X/Files/"
        "08.12.2026/71474870971_LJEKARNA-BACVICE_KRALJA-ZVONIMIRA-2-21000-SPLIT_"
        "002_ROBA_001_20261208_0951.CSV"
    )
    assert store.chain == "sdz"
    assert store.store_id == "002"
    assert store.store_type == "pharmacy"
    assert store.name == "Ljekarna Bacvice"
    assert store.street_address == "Kralja Zvonimira 2"
    assert store.zipcode == "21000"
    assert store.city == "Split"


def test_get_index_matches_filename_date_not_folder_date(monkeypatch):
    """The 007 file sits in the 18.11.2026 folder but its name is dated
    20261119; it is selected for 2026-11-19, not 2026-11-18."""
    crawler = LjekarnaSdzCrawler()
    monkeypatch.setattr(crawler, "fetch_text", lambda url, **kw: INDEX_HTML)
    entries = crawler.get_index(datetime.date(2026, 11, 19))
    assert len(entries) == 1
    url, store = entries[0]
    assert store.store_id == "007"
    assert store.name == "Biljni Preparati"
    # This outlet publishes an address slug with no postcode or city.
    assert store.street_address == "Zagrebacka 13"
    assert store.zipcode == ""
    assert store.city == ""
    # The wrong date selects nothing.
    with pytest.raises(ValueError, match="No price list found"):
        crawler.get_index(datetime.date(2026, 11, 18))


def test_get_index_raises_when_date_not_published(monkeypatch):
    crawler = LjekarnaSdzCrawler()
    monkeypatch.setattr(crawler, "fetch_text", lambda url, **kw: INDEX_HTML)
    with pytest.raises(ValueError, match="No price list found"):
        crawler.get_index(datetime.date(2026, 11, 1))


def test_iter_stores_yields_nothing_for_missing_date(monkeypatch):
    """A missing date is a normal gap, not a format break: iter_stores logs
    and yields nothing instead of raising."""
    crawler = LjekarnaSdzCrawler()
    monkeypatch.setattr(crawler, "fetch_text", lambda url, **kw: INDEX_HTML)
    assert list(crawler.iter_stores(datetime.date(2026, 11, 1))) == []


def test_iter_stores_parses_goods_file(monkeypatch):
    """End-to-end (mocked): the goods file for the date is downloaded and
    parsed into store.items; the services file is not fetched."""
    crawler = LjekarnaSdzCrawler()
    goods_url = (
        "https://www.ljekarnasdz.hr/Portals/0/adam/Documents/X/Files/"
        "08.12.2026/71474870971_LJEKARNA-BACVICE_KRALJA-ZVONIMIRA-2-21000-SPLIT_"
        "002_ROBA_001_20261208_0951.CSV"
    )
    csv_text = (
        "naziv;sifra;marka;neto_kolicina;jedinica_mjere;maloprodajna_cijena;"
        "poseban_oblik_prodaje;cijena_za_jedinicu_mjere;barkod;ean_barkod;"
        "bazna_cijena\n"
        "TEST PROIZVOD;T1;;；;5.00;;;3838957025305;;6.00\n".replace("；", ";")
    )
    fetched = []

    def fake_fetch(url, **kw):
        fetched.append(url)
        if url == LjekarnaSdzCrawler.INDEX_URL:
            return INDEX_HTML
        if url == goods_url:
            return csv_text
        raise AssertionError(f"unexpected fetch: {url}")

    monkeypatch.setattr(crawler, "fetch_text", fake_fetch)
    stores = list(crawler.iter_stores(datetime.date(2026, 12, 8)))
    assert len(stores) == 1
    assert len(stores[0].items) == 1
    assert stores[0].items[0].price == Decimal("5.00")
    assert stores[0].items[0].anchor_price == Decimal("6.00")
    # Only the index and the one goods file were fetched; the USLUGA file
    # and the other-date files were skipped before download.
    assert fetched == [LjekarnaSdzCrawler.INDEX_URL, goods_url]


def test_real_index_page_parses_to_all_stores(monkeypatch):
    """The real saved DNN index page parses: 2026-12-08 has exactly 42
    goods (ROBA) stores, one per outlet, with services and other-date files
    filtered out."""
    crawler = LjekarnaSdzCrawler()
    monkeypatch.setattr(
        crawler, "fetch_text", lambda url, **kw: read_fixture(INDEX_PAGE)
    )
    entries = crawler.get_index(datetime.date(2026, 12, 8))
    assert len(entries) == 42
    store_ids = {store.store_id for _, store in entries}
    assert len(store_ids) == 42  # one entry per outlet, no duplicates
    for _, store in entries:
        assert store.chain == "sdz"
        assert store.store_type == "pharmacy"
        assert store.name  # every outlet has a name from its file name


def test_usluga_fixture_is_the_services_shape():
    """The services file carries the four-column shape with no product code
    (sifra); the adapter skips it, and this pins the shape as evidence."""
    rows = raw_rows(read_fixture(USLUGA_FIXTURE))
    assert rows
    assert "sifra" not in rows[0]
    assert set(rows[0]) == {
        "naziv",
        "maloprodajna_cijena",
        "poseban_oblik_prodaje",
        "bazna_cijena",
    }


# --- Luna FIX findings, third round (PR #211) ---------------------------


def test_name_slug_with_underscore_does_not_shift_fields():
    """A store-name slug containing an underscore is parsed structurally:
    the address slug is hyphen-joined and carries no underscore, so it is
    the token right before the tail and the name is everything before it.
    Fixed underscore positions would shift the name and address into the
    wrong fields (Luna FIX finding on PR #211)."""
    assert LjekarnaSdzCrawler._parse_file_name(
        "71474870971_LJEKARNA_BACVICE_KRALJA-ZVONIMIRA-2-21000-SPLIT_"
        "002_ROBA_001_20261208_0951.CSV"
    ) == (
        "002",
        "ROBA",
        "20261208",
        "LJEKARNA_BACVICE",
        "KRALJA-ZVONIMIRA-2-21000-SPLIT",
    )
    # The older shape has the same rule (no OIB, no type segment).
    assert LjekarnaSdzCrawler._parse_file_name(
        "BILJNI_PREPARATI_ZAGREBACKA-13_007_001_20261117T080005.CSV"
    ) == ("007", "", "20261117", "BILJNI_PREPARATI", "ZAGREBACKA-13")


def test_malformed_file_names_are_skipped():
    """A file name that does not carry the full structure of either shape
    (missing OIB, name or address token) matches neither shape, so the
    crawler skips it instead of inventing a store identity."""
    # Current shape without an address token.
    assert (
        LjekarnaSdzCrawler._parse_file_name(
            "71474870971_LJEKARNA_002_ROBA_001_20261208_0951.CSV"
        )
        is None
    )
    # Current shape without the OIB.
    assert (
        LjekarnaSdzCrawler._parse_file_name(
            "LJEKARNA-BACVICE_KRALJA-ZVONIMIRA-2-21000-SPLIT_"
            "002_ROBA_001_20261208_0951.CSV"
        )
        is None
    )
    # Older shape without an address token.
    assert (
        LjekarnaSdzCrawler._parse_file_name(
            "BILJNI-PREPARATI_007_001_20261117T080005.CSV"
        )
        is None
    )


def test_get_index_underscore_name_keeps_store_identity(monkeypatch):
    """End to end (mocked): a file whose name slug contains an underscore
    still yields the correct store identity, not shifted fields."""
    html = (
        '<a href="/Files/71474870971_LJEKARNA_BACVICE_'
        'KRALJA-ZVONIMIRA-2-21000-SPLIT_002_ROBA_001_20261208_0951.CSV"></a>'
    )
    crawler = LjekarnaSdzCrawler()
    monkeypatch.setattr(crawler, "fetch_text", lambda url, **kw: html)
    entries = crawler.get_index(datetime.date(2026, 12, 8))
    assert len(entries) == 1
    _, store = entries[0]
    assert store.store_id == "002"
    assert store.name == "Ljekarna_Bacvice"
    assert store.street_address == "Kralja Zvonimira 2"
    assert store.zipcode == "21000"
    assert store.city == "Split"


def test_malformed_nonblank_price_is_logged(crawler, caplog):
    """A nonblank price that does not parse is malformed data, not an
    unpublished price: keep_row logs it with the row identity before
    skipping the row, so a corrupted feed surfaces instead of silently
    publishing an incomplete price list (Luna FIX finding on PR #211)."""
    row = {"naziv": "TEST", "sifra": "T9", "maloprodajna_cijena": "abc"}
    with caplog.at_level(logging.WARNING, logger="crawler.store.ljekarna_sdz"):
        assert crawler.keep_row(row) is False
    assert any(
        "abc" in record.message and "T9" in record.message for record in caplog.records
    )


def test_zero_and_blank_price_rows_skip_without_warning(crawler, caplog):
    """Legitimate zero-price rows and blank prices stay silent skips;
    only malformed nonblank data is logged."""
    with caplog.at_level(logging.WARNING, logger="crawler.store.ljekarna_sdz"):
        assert (
            crawler.keep_row(
                {"naziv": "A", "sifra": "1", "maloprodajna_cijena": "0.00"}
            )
            is False
        )
        assert (
            crawler.keep_row({"naziv": "A", "sifra": "1", "maloprodajna_cijena": ""})
            is False
        )
        assert crawler.keep_row({"naziv": "A", "sifra": "1"}) is False
    assert caplog.records == []


def test_main_without_published_lists_does_not_crash(monkeypatch, capsys):
    """__main__ must not index stores[0] when the date has no published
    lists: get_index raises, iter_stores yields nothing, and the block
    prints a message instead of crashing (Luna FIX finding on PR #211)."""
    monkeypatch.setattr(
        BaseCrawler, "fetch_text", lambda self, url, **kw: "<html></html>"
    )
    # Drop the already-imported module so runpy re-executes it; leaving
    # the stale copy in sys.modules emits a RuntimeWarning and would run
    # the wrong module body.
    monkeypatch.delitem(sys.modules, "crawler.store.ljekarna_sdz")
    runpy.run_module("crawler.store.ljekarna_sdz", run_name="__main__")
    assert "No price lists published" in capsys.readouterr().out


def test_main_with_empty_store_list_does_not_crash(monkeypatch, capsys):
    """A store that publishes an empty list (header only, no rows) must
    not crash __main__ on items[0] (Luna FIX finding on PR #211)."""
    day = f"{datetime.date.today():%Y%m%d}"
    index_html = (
        '<a href="/Files/71474870971_LJEKARNA-TEST_ULICA-1-21000-SPLIT_'
        f'002_ROBA_001_{day}_0951.CSV"></a>'
    )
    header_only = "naziv;sifra;maloprodajna_cijena;barkod\n"

    def fake_fetch(self, url, **kw):
        if url == LjekarnaSdzCrawler.INDEX_URL:
            return index_html
        return header_only

    monkeypatch.setattr(BaseCrawler, "fetch_text", fake_fetch)
    monkeypatch.delitem(sys.modules, "crawler.store.ljekarna_sdz")
    runpy.run_module("crawler.store.ljekarna_sdz", run_name="__main__")
    out = capsys.readouterr().out
    # The store is printed; the missing first item does not crash.
    assert "Ljekarna Test" in out
    assert "No price lists" not in out
