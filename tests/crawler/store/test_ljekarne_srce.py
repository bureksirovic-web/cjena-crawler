"""Tests for the Ljekarne Srce adapter (issue #532).

Parser tests run against both REAL published files under
tests/fixtures/ljekarne_srce/ (downloaded 2026-12-07 from
https://ljekarne-srce.hr/cjenici-u-csv-formatu/), so the maps are
pinned to what the chain actually publishes: UTF-8 without BOM, CRLF,
";" delimiter, dot decimal prices, the bazna_cijena anchor column and
the poseban_oblik_prodaje sale flag (published empty so far).

The index-page and network paths are mocked; no test touches the network.
"""

import csv
import datetime
from decimal import Decimal
from io import StringIO
from pathlib import Path

import pytest

from crawler.store.ljekarne_srce import LjekarneSrceCrawler

FIXTURES = Path(__file__).resolve().parents[2] / "fixtures" / "ljekarne_srce"
FIXTURE_FILES = [
    "51944919663_CENTAR_TRG-A-STARCEVICA-7-31000-OSIJEK_001_ROBA_001_20261206_0830.CSV",
    "51944919663_CEPIN_I-GUNDULICA-BB-31431-CEPIN_009_ROBA_001_20261207_0830.CSV",
]

INDEX_HTML = """
<html><body>
<table><tbody>
<tr>
  <th><span class="objava-csv-cjenika-naziv">001 Ljekarna Centar Osijek</span>
      <span class="objava-csv-cjenika-adresa">Trg Ante Starčevića 7, Osijek</span></th>
  <td><a class="objava-csv-cjenika-link"
      href="https://ljekarne-srce.hr/wp-admin/admin-post.php?action=objava_csv_cjenika_preuzmi&amp;filijala=001&amp;vrsta=ROBA">51944919663_CENTAR_TRG-A-STARCEVICA-7-31000-OSIJEK_001_ROBA_001_20261207_0830.CSV</a>
      <small class="objava-csv-cjenika-status">Važeći cjenik</small></td>
</tr>
<tr>
  <th><span class="objava-csv-cjenika-naziv">001 Ljekarna Centar Osijek</span>
      <span class="objava-csv-cjenika-adresa">Trg Ante Starčevića 7, Osijek</span></th>
  <td><a class="objava-csv-cjenika-link"
      href="https://ljekarne-srce.hr/wp-admin/admin-post.php?action=objava_csv_cjenika_preuzmi&amp;filijala=001&amp;vrsta=ROBA&amp;verzija=51944919663_CENTAR_TRG-A-STARCEVICA-7-31000-OSIJEK_001_ROBA_001_20261206_0830.CSV">51944919663_CENTAR_TRG-A-STARCEVICA-7-31000-OSIJEK_001_ROBA_001_20261206_0830.CSV</a></td>
</tr>
<tr>
  <th><span class="objava-csv-cjenika-naziv">002 Ljekarna Mursa</span>
      <span class="objava-csv-cjenika-adresa">Ulica Matije Gupca 12, Osijek</span></th>
  <td><a class="objava-csv-cjenika-link"
      href="https://ljekarne-srce.hr/wp-admin/admin-post.php?action=objava_csv_cjenika_preuzmi&amp;filijala=002&amp;vrsta=USLUGA">51944919663_MURSA_002_USLUGA_001_20261207_0830.CSV</a></td>
</tr>
</tbody></table>
</body></html>
"""


@pytest.fixture(scope="module")
def crawler():
    return LjekarneSrceCrawler()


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
    assert LjekarneSrceCrawler.CHAIN == "ljekarne_srce"
    assert LjekarneSrceCrawler.INDEX_URL == (
        "https://ljekarne-srce.hr/cjenici-u-csv-formatu/"
    )


@pytest.mark.parametrize("name", FIXTURE_FILES)
def test_real_file_parses_every_priced_row(crawler, fixture_texts, name):
    """No row of either real file is dropped except the price-0 rows
    the chain publishes without a price, counted independently from the
    raw CSV."""
    text = fixture_texts[name]
    products = crawler.parse_csv(text, delimiter=";")
    rows = raw_rows(text)
    n_zero = sum(1 for r in rows if Decimal(r["maloprodajna_cijena"]) == 0)
    assert len(products) == len(rows) - n_zero
    assert len(products) > 10000  # the files really are full price lists


def test_zero_price_rows_exist_in_one_fixture():
    """The 009 fixture really contains price-0 rows, so the skip path is
    exercised against a real file."""
    text = (FIXTURES / FIXTURE_FILES[1]).read_text(encoding="utf-8-sig")
    rows = raw_rows(text)
    assert sum(1 for r in rows if Decimal(r["maloprodajna_cijena"]) == 0) == 2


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
    # some raw names carry a trailing space.
    assert [p.product for p in products] == [r["naziv"].strip() for r in rows]


def test_unit_price_kept_when_published(crawler):
    """656 rows of the 001 file publish cijena_za_jedinicu_mjere with
    neto_kolicina/jedinica_mjere; the published unit price is kept."""
    row = {
        "naziv": "AC. BORICI SOL 3 % 100ml",
        "sifra": "C006799",
        "marka": "GOTOVI PRIPRAVCI",
        "neto_kolicina": "0.1",
        "jedinica_mjere": "L",
        "maloprodajna_cijena": "2.01",
        "poseban_oblik_prodaje": "",
        "cijena_za_jedinicu_mjere": "20.10",
        "barkod": "",
        "ean_barkod": "",
        "bazna_cijena": "2.01",
    }
    product = crawler.parse_csv_row(row)
    assert product.unit_price == Decimal("20.10")
    assert product.price == Decimal("2.01")
    assert product.quantity == "0.1"
    assert product.unit == "L"


def test_unit_price_falls_back_to_price(crawler):
    """Most rows publish cijena_za_jedinicu_mjere empty; the unit price
    then equals the price (base.fix_product_data)."""
    row = {
        "naziv": "TEST",
        "sifra": "T1",
        "marka": "T",
        "neto_kolicina": "",
        "jedinica_mjere": "",
        "maloprodajna_cijena": "12.05",
        "poseban_oblik_prodaje": "",
        "cijena_za_jedinicu_mjere": "",
        "barkod": "",
        "ean_barkod": "",
        "bazna_cijena": "",
    }
    assert crawler.parse_csv_row(row).unit_price == Decimal("12.05")


def test_barcode_from_file(crawler):
    row = {
        "naziv": "ACIPAN TBL 28x20mg",
        "sifra": "C002650",
        "marka": "SANDOZ UKUPNO",
        "neto_kolicina": "",
        "jedinica_mjere": "",
        "maloprodajna_cijena": "2.75",
        "poseban_oblik_prodaje": "",
        "cijena_za_jedinicu_mjere": "",
        "barkod": "3838957025305",
        "ean_barkod": "3838957025305",
        "bazna_cijena": "2.75",
    }
    assert crawler.parse_csv_row(row).barcode == "3838957025305"


def test_empty_barcode_falls_back_to_chain_id(crawler):
    """Most rows of the files have no barkod; the fallback barcode is
    ljekarne_srce:<sifra>."""
    row = {
        "naziv": "TEST",
        "sifra": "C019587",
        "marka": "EWOPHARMA OTC",
        "neto_kolicina": "",
        "jedinica_mjere": "",
        "maloprodajna_cijena": "12.05",
        "poseban_oblik_prodaje": "",
        "cijena_za_jedinicu_mjere": "",
        "barkod": "",
        "ean_barkod": "",
        "bazna_cijena": "12.05",
    }
    assert crawler.parse_csv_row(row).barcode == "ljekarne_srce:C019587"


def test_sale_flag_sets_special_price(crawler):
    """The DA/NE sale flag (poseban_oblik_prodaje) with no separate sale
    price column: on sale rows the published price is stored as both the
    regular and the special price (issue #37 shape); off-sale rows keep
    special_price None. The chain publishes the flag empty so far, so
    the mechanism is tested here and armed for when values appear."""
    base = {
        "naziv": "A",
        "sifra": "1",
        "marka": "M",
        "neto_kolicina": "",
        "jedinica_mjere": "",
        "maloprodajna_cijena": "50.00",
        "cijena_za_jedinicu_mjere": "",
        "barkod": "1",
        "ean_barkod": "",
        "bazna_cijena": "60.00",
    }

    off = crawler.parse_csv_row({**base, "poseban_oblik_prodaje": "ne"})
    assert off.special_price is None

    on = crawler.parse_csv_row({**base, "poseban_oblik_prodaje": "da"})
    assert on.special_price == Decimal("50.00")
    assert on.price == Decimal("50.00")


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
        "cijena_za_jedinicu_mjere": "",
        "barkod": "1",
        "ean_barkod": "",
        "bazna_cijena": "23.74",
    }
    product = crawler.parse_csv_row(row)
    assert product.anchor_price == Decimal("23.74")
    assert product.anchor_price_date is None


def test_zero_anchor_price_is_none(crawler):
    """A 0 anchor price means the chain publishes none (base contract)."""
    row = {
        "naziv": "A",
        "sifra": "1",
        "marka": "M",
        "neto_kolicina": "",
        "jedinica_mjere": "",
        "maloprodajna_cijena": "10.00",
        "cijena_za_jedinicu_mjere": "",
        "barkod": "1",
        "ean_barkod": "",
        "bazna_cijena": "0.00",
    }
    assert crawler.parse_csv_row(row).anchor_price is None


def test_zero_price_row_is_skipped(crawler):
    """Rows the chain publishes without a price (0.00) are not for sale;
    keep_row skips them."""
    gift = {
        "naziv": "GAZA SWAB ADA 1m a 50",
        "sifra": "C023017",
        "marka": "",
        "neto_kolicina": "",
        "jedinica_mjere": "",
        "maloprodajna_cijena": "0.00",
        "cijena_za_jedinicu_mjere": "",
        "barkod": "",
        "ean_barkod": "",
        "bazna_cijena": "",
    }
    assert crawler.keep_row(gift) is False
    assert crawler.keep_row({**gift, "maloprodajna_cijena": "1.00"}) is True


def test_missing_required_column_raises(crawler):
    text = "naziv;sifra;marka\nA;1;M\n"
    with pytest.raises(ValueError, match="Missing required column"):
        crawler.parse_csv(text, delimiter=";")


def test_get_index_returns_only_current_date_goods_files(monkeypatch):
    crawler = LjekarneSrceCrawler()
    monkeypatch.setattr(crawler, "fetch_text", lambda url, **kw: INDEX_HTML)
    entries = crawler.get_index(datetime.date(2026, 12, 7))
    # Only the 2026-12-07 ROBA file; the 2026-12-06 file and the USLUGA
    # file are not for the wanted date/type.
    assert len(entries) == 1
    url, store = entries[0]
    assert "filijala=001" in url
    assert "vrsta=ROBA" in url
    assert store.chain == "ljekarne_srce"
    assert store.store_id == "001"
    assert store.name == "001 Ljekarna Centar Osijek"
    assert store.store_type == "pharmacy"
    assert store.city == "Osijek"
    assert store.street_address == "Trg Ante Starčevića 7"
    assert store.zipcode == "31000"


def test_get_index_raises_when_date_not_published(monkeypatch):
    crawler = LjekarneSrceCrawler()
    monkeypatch.setattr(crawler, "fetch_text", lambda url, **kw: INDEX_HTML)
    with pytest.raises(ValueError, match="No price list found"):
        crawler.get_index(datetime.date(2026, 11, 1))
