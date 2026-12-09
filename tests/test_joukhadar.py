"""Tests for the Ljekarne Joukhadar adapter (issue #966).

Parser tests run against two REAL published files under
evidence/joukhadar-966/ (downloaded 2026-12-09 from
https://www.ljekarne-joukhadar.hr/cjenik/NNN/latest.csv: branch 001,
the full Zagreb list, and branch 201, an Avicenna unit), so the maps
are pinned to what the chain actually publishes: UTF-8 without BOM,
CRLF, ";" delimiter, dot decimal prices, the bazna_cijena anchor
column and the poseban_oblik_prodaje sale flag (published empty so
far).

The index-page and network paths are mocked; no test touches the
network.
"""

import csv
import datetime
from decimal import Decimal
from io import StringIO
from pathlib import Path

import pytest

from crawler.store.joukhadar import JoukhadarCrawler

FIXTURES = Path(__file__).resolve().parents[1] / "evidence" / "joukhadar-966"
FIXTURE_FILES = ["001-latest.csv", "201-latest.csv"]

INDEX_HTML = """
<html><body>
<div class="pricelist-index">
  <div class="block pricelist-section" id="pricelist-001">
    <div class="block-title"><strong>Ljekarnicka Jedinica I 001</strong>
      <span>&middot; Ilica 229 10000 Zagreb</span></div>
    <div class="block-content"><div class="actions-toolbar"><div class="primary">
      <a class="action primary"
         href="https://www.ljekarne-joukhadar.hr/cjenik/001/latest.csv">Preuzmi CSV</a>
    </div></div></div>
  </div>
  <div class="block pricelist-section" id="pricelist-201">
    <div class="block-title"><strong>Ljekarne Avicenna 1 201</strong>
      <span>&middot; Laurenciceva 8 10000 Zagreb</span></div>
    <div class="block-content"><div class="actions-toolbar"><div class="primary">
      <a class="action primary"
         href="https://www.ljekarne-joukhadar.hr/cjenik/201/latest.csv">Preuzmi CSV</a>
    </div></div></div>
  </div>
  <div class="block pricelist-section" id="pricelist-999">
    <div class="block-title"><strong>Bez datoteke 999</strong>
      <span>&middot; Nigdje 10000 Zagreb</span></div>
  </div>
  <div class="block pricelist-section" id="cuda-ozaka">
    <div class="block-title"><strong>Cuda 000</strong>
      <span>&middot; Nigdje 10000 Zagreb</span></div>
    <a href="https://www.ljekarne-joukhadar.hr/cjenik/cuda/latest.csv">Preuzmi CSV</a>
  </div>
</div>
</body></html>
"""


@pytest.fixture(scope="module")
def crawler():
    return JoukhadarCrawler()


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
    assert JoukhadarCrawler.CHAIN == "joukhadar"
    assert JoukhadarCrawler.BASE_URL == "https://www.ljekarne-joukhadar.hr"
    assert JoukhadarCrawler.INDEX_URL == "https://www.ljekarne-joukhadar.hr/cjenik"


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
    assert len(products) > 1000  # the files really are full price lists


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


def test_full_ean_wins_over_short_chain_code(crawler):
    """The two barcode columns disagree in the real files: "barkod" is
    sometimes a 7-8 digit chain-internal code while "ean_barkod" carries
    the full EAN. The full EAN wins (real row from the 001 file)."""
    row = {
        "naziv": "AKILDIA KR.ZA NOGE  75 ML  AS",
        "sifra": "C025100",
        "marka": "PHYTOFARM",
        "neto_kolicina": "",
        "jedinica_mjere": "",
        "maloprodajna_cijena": "10.62",
        "poseban_oblik_prodaje": "",
        "cijena_za_jedinicu_mjere": "",
        "barkod": "7061772",
        "ean_barkod": "3323037061774",
        "bazna_cijena": "10.62",
    }
    assert crawler.parse_csv_row(row).barcode == "3323037061774"


def test_barkod_used_when_no_ean(crawler):
    """Rows publishing only "barkod" (no "ean_barkod") keep it."""
    row = {
        "naziv": "AHAVA DERMUD KR.HID.L.SPF15 50",
        "sifra": "C000001",
        "marka": "AHAVA",
        "neto_kolicina": "",
        "jedinica_mjere": "",
        "maloprodajna_cijena": "30.00",
        "poseban_oblik_prodaje": "",
        "cijena_za_jedinicu_mjere": "",
        "barkod": "697045002917",
        "ean_barkod": "",
        "bazna_cijena": "30.00",
    }
    assert crawler.parse_csv_row(row).barcode == "697045002917"


def test_leading_apostrophe_stripped_from_barcode(crawler):
    """Spreadsheet-exported codes carry a leading apostrophe (real row
    shape in the 001 file); the base contract strips quote characters."""
    row = {
        "naziv": "TEST",
        "sifra": "T1",
        "marka": "T",
        "neto_kolicina": "",
        "jedinica_mjere": "",
        "maloprodajna_cijena": "5.00",
        "poseban_oblik_prodaje": "",
        "cijena_za_jedinicu_mjere": "",
        "barkod": "'7228427",
        "ean_barkod": "",
        "bazna_cijena": "5.00",
    }
    assert crawler.parse_csv_row(row).barcode == "7228427"


def test_empty_barcode_falls_back_to_chain_id(crawler):
    """Most rows of the files have no barcode at all; the fallback is
    joukhadar:<sifra>."""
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
    assert crawler.parse_csv_row(row).barcode == "joukhadar:C019587"


def test_unit_price_kept_when_published(crawler):
    """Rows publishing cijena_za_jedinicu_mjere with neto_kolicina /
    jedinica_mjere keep the published unit price (real row shape)."""
    row = {
        "naziv": "AB AT MLIJEKO ZA TIJELO 250ml",
        "sifra": "C024702",
        "marka": "OSTALO NEMA PROMETA LJ",
        "neto_kolicina": "0.25",
        "jedinica_mjere": "l",
        "maloprodajna_cijena": "16.19",
        "poseban_oblik_prodaje": "",
        "cijena_za_jedinicu_mjere": "64.76",
        "barkod": "",
        "ean_barkod": "",
        "bazna_cijena": "",
    }
    product = crawler.parse_csv_row(row)
    assert product.unit_price == Decimal("64.76")
    assert product.price == Decimal("16.19")
    assert product.quantity == "0.25"
    assert product.unit == "l"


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
        "poseban_oblik_prodaje": "",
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
        "poseban_oblik_prodaje": "",
        "cijena_za_jedinicu_mjere": "",
        "barkod": "1",
        "ean_barkod": "",
        "bazna_cijena": "0.00",
    }
    assert crawler.parse_csv_row(row).anchor_price is None


def test_zero_price_row_is_skipped(crawler):
    """Rows the chain publishes without a price (0.00) are not for sale;
    keep_row skips them. The 001 fixture really contains such a row."""
    gift = {
        "naziv": "TRLJAČICE SA GUMICOM 50",
        "sifra": "C999999",
        "marka": "",
        "neto_kolicina": "",
        "jedinica_mjere": "",
        "maloprodajna_cijena": "0.00",
        "poseban_oblik_prodaje": "",
        "cijena_za_jedinicu_mjere": "",
        "barkod": "",
        "ean_barkod": "",
        "bazna_cijena": "",
    }
    assert crawler.keep_row(gift) is False
    assert crawler.keep_row({**gift, "maloprodajna_cijena": "1.00"}) is True


def test_fixture_contains_a_zero_price_row():
    """The skip path is exercised against a real file: the 001 fixture
    has exactly one price-0 row."""
    text = (FIXTURES / "001-latest.csv").read_text(encoding="utf-8-sig")
    rows = raw_rows(text)
    assert sum(1 for r in rows if Decimal(r["maloprodajna_cijena"]) == 0) == 1


def test_missing_required_column_raises(crawler):
    text = "naziv;sifra;marka\nA;1;M\n"
    with pytest.raises(ValueError, match="Missing required column"):
        crawler.parse_csv(text, delimiter=";")


def test_get_index_returns_latest_links_and_stores(monkeypatch):
    crawler = JoukhadarCrawler()
    monkeypatch.setattr(crawler, "fetch_text", lambda url, **kw: INDEX_HTML)
    entries = crawler.get_index()
    # The 999 block has no latest.csv link and the "cuda-ozaka" id is
    # not a branch number; both are skipped.
    assert len(entries) == 2
    url, store = entries[0]
    assert url == "https://www.ljekarne-joukhadar.hr/cjenik/001/latest.csv"
    assert store.chain == "joukhadar"
    assert store.store_id == "001"
    assert store.name == "Ljekarnicka Jedinica I 001"
    assert store.store_type == "pharmacy"
    assert store.street_address == "Ilica 229"
    assert store.zipcode == "10000"
    assert store.city == "Zagreb"
    url2, store2 = entries[1]
    assert url2.endswith("/cjenik/201/latest.csv")
    assert store2.store_id == "201"


def test_get_index_raises_when_no_blocks(monkeypatch):
    crawler = JoukhadarCrawler()
    monkeypatch.setattr(
        crawler, "fetch_text", lambda url, **kw: "<html><body></body></html>"
    )
    with pytest.raises(ValueError, match="No branch price list"):
        crawler.get_index()


def test_iter_stores_yields_stores_with_items(monkeypatch):
    """The chain path end to end on mocked HTML + mocked CSV bodies."""
    crawler = JoukhadarCrawler()
    csv_001 = (FIXTURES / "001-latest.csv").read_text(encoding="utf-8-sig")
    csv_201 = (FIXTURES / "201-latest.csv").read_text(encoding="utf-8-sig")
    bodies = {
        JoukhadarCrawler.INDEX_URL: INDEX_HTML,
        "https://www.ljekarne-joukhadar.hr/cjenik/001/latest.csv": csv_001,
        "https://www.ljekarne-joukhadar.hr/cjenik/201/latest.csv": csv_201,
    }
    monkeypatch.setattr(crawler, "fetch_text", lambda url, **kw: bodies[url])

    stores = list(crawler.iter_stores(datetime.date(2026, 12, 9)))
    assert [s.store_id for s in stores] == ["001", "201"]
    assert all(s.items for s in stores)
    assert all(len(s.items) > 1000 for s in stores)
    # The store objects carry the chain and type per the base contract.
    assert all(s.chain == "joukhadar" and s.store_type == "pharmacy" for s in stores)


MALFORMED_INDEX_HTML = """
<html><body>
<div class="pricelist-index">
  <div class="block pricelist-section" id="pricelist-001">
    <div class="block-title"><strong>Ljekarnicka Jedinica I 001</strong>
      <span>&middot; Ilica 229 10000 Zagreb</span></div>
    <div class="block-content"><div class="actions-toolbar"><div class="primary">
      <a class="action primary"
         href="https://www.ljekarne-joukhadar.hr/cjenik/001/latest.csv">Preuzmi CSV</a>
    </div></div></div>
  </div>
  <div class="block pricelist-section" id="pricelist-002">
    <div class="block-title"><strong>Ljekarna Bez Postanskog 002</strong>
      <span>&middot; Ulica Bez Broja</span></div>
    <div class="block-content"><div class="actions-toolbar"><div class="primary">
      <a class="action primary"
         href="https://www.ljekarne-joukhadar.hr/cjenik/002/latest.csv">Preuzmi CSV</a>
    </div></div></div>
  </div>
  <div class="block pricelist-section" id="pricelist-003">
    <div class="block-title"><strong>Ljekarna Bez Adrese 003</strong></div>
    <div class="block-content"><div class="actions-toolbar"><div class="primary">
      <a class="action primary"
         href="https://www.ljekarne-joukhadar.hr/cjenik/003/latest.csv">Preuzmi CSV</a>
    </div></div></div>
  </div>
</div>
</body></html>
"""


def test_get_index_skips_branches_with_malformed_address(monkeypatch):
    """A branch whose address cannot be parsed into city + postcode is
    skipped instead of becoming a store with empty city and postcode and
    the full address in street_address (Luna finding 1, PR #209)."""
    crawler = JoukhadarCrawler()
    monkeypatch.setattr(crawler, "fetch_text", lambda url, **kw: MALFORMED_INDEX_HTML)
    entries = crawler.get_index()
    # Only the well-formed block 001 survives; 002 has no postcode and
    # 003 has no address span at all.
    assert [store.store_id for _, store in entries] == ["001"]
    store = entries[0][1]
    assert store.city == "Zagreb"
    assert store.zipcode == "10000"
    assert store.street_address == "Ilica 229"


def test_iter_stores_raises_on_empty_index(monkeypatch):
    """An empty or changed index page (no recognizable branch blocks)
    raises instead of logging and yielding zero stores as success
    (Luna finding 2, PR #209)."""
    crawler = JoukhadarCrawler()
    monkeypatch.setattr(
        crawler,
        "fetch_text",
        lambda url,
        **kw: "<html><body><div class='notice'>Site down</div></body></html>",
    )
    with pytest.raises(ValueError, match="No branch price list"):
        list(crawler.iter_stores(datetime.date(2026, 12, 9)))


def test_iter_stores_raises_on_changed_index_markup(monkeypatch):
    """The same failure when the markup changed: blocks exist but under
    a different selector, so the index yields no entries."""
    crawler = JoukhadarCrawler()
    changed = """
<html><body>
  <div class="pricelist-section-v2" id="pricelist-001">
    <div class="block-title"><strong>Ljekarnicka Jedinica I 001</strong>
      <span>&middot; Ilica 229 10000 Zagreb</span></div>
  </div>
</body></html>
"""
    monkeypatch.setattr(crawler, "fetch_text", lambda url, **kw: changed)
    with pytest.raises(ValueError, match="No branch price list"):
        list(crawler.iter_stores(datetime.date(2026, 12, 9)))


def test_iter_stores_skips_undownloadable_branch(monkeypatch):
    """A branch whose file cannot be downloaded is logged and skipped;
    the other stores are still yielded."""
    crawler = JoukhadarCrawler()
    csv_001 = (FIXTURES / "001-latest.csv").read_text(encoding="utf-8-sig")
    bodies = {
        JoukhadarCrawler.INDEX_URL: INDEX_HTML,
        "https://www.ljekarne-joukhadar.hr/cjenik/001/latest.csv": csv_001,
    }

    def fake_fetch(url, **kw):
        if url not in bodies:
            raise OSError("simulated download failure")
        return bodies[url]

    monkeypatch.setattr(crawler, "fetch_text", fake_fetch)

    stores = list(crawler.iter_stores(datetime.date(2026, 12, 9)))
    assert [s.store_id for s in stores] == ["001"]
