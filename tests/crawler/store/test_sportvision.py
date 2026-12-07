"""
Tests for the Sport Vision price-list adapter.

Two real file formats are published side by side and both are covered here
against the real fixtures in tests/fixtures/sportvision/:

* the newer snake_case format (Split store), and
* the older quoted Croatian format with a BOM (Bani 75 store).

The fixtures are real downloads trimmed to keep the repository small; see
adapter-sportvision-report.md for the trimming decisions.
"""

import datetime
from decimal import Decimal
from pathlib import Path

import pytest

from crawler.store.sportvision import SportVisionCrawler

FIXTURES = Path(__file__).resolve().parent.parent.parent / "fixtures" / "sportvision"

# Real downloaded files. The Bani file is a leading excerpt of the full store
# list (the full file is over 2 MB); the Split file is the whole store list.
SPLIT_FIXTURE = FIXTURES / (
    "30098672140_maloprodaja_josipa-jovica-93-21000-split_8316_roba_21_"
    "20261207_0600.csv"
)
BANI_FIXTURE = FIXTURES / (
    "30098672140_maloprodaja_bani-75_10000_ZAGREB_8314_roba_21_20261207_0721.csv"
)

# The newer format's columns, in file order. Synthetic rows are built from this
# so the field count is always right.
NEW_COLUMNS = [
    "naziv",
    "sifra",
    "marka",
    "maloprodajna_cijena",
    "posebni_oblik_prodaje",
    "naziv_posebnog_oblika_prodaje",
    "cijena_posebnog_oblika_prodaje",
    "najmanja_cijena_u_30_dana",
    "sidrena_cijena",
    "datum_sidrene_cijene",
    "barkod",
    "dostupnost",
]
NEW_HEADER = ";".join(NEW_COLUMNS)


def _new_row(**overrides) -> str:
    """A newer-format data row with sane defaults and the given overrides."""
    fields = {
        "naziv": "Test proizvod",
        "sifra": "SKU1",
        "marka": "Brand",
        "maloprodajna_cijena": "9.99",
        "posebni_oblik_prodaje": "",
        "naziv_posebnog_oblika_prodaje": "",
        "cijena_posebnog_oblika_prodaje": "",
        "najmanja_cijena_u_30_dana": "",
        "sidrena_cijena": "",
        "datum_sidrene_cijene": "",
        "barkod": "1234567890123",
        "dostupnost": "DA",
    }
    fields.update(overrides)
    return ";".join(fields[col] for col in NEW_COLUMNS)


def _load(path: Path, repair: bool) -> list:
    """Read a fixture and parse it with the adapter."""
    crawler = SportVisionCrawler()
    text = path.read_text(encoding="utf-8-sig")
    if repair:
        text = crawler._repair_old_format(text)
    return crawler.parse_csv(text, delimiter=";")


@pytest.fixture(scope="module")
def split_products():
    return _load(SPLIT_FIXTURE, repair=False)


@pytest.fixture(scope="module")
def bani_products():
    return _load(BANI_FIXTURE, repair=True)


# --- both real formats parse end to end ------------------------------------


def test_new_format_fixture_parses(split_products):
    # The whole Split store list; every row is a product with a price.
    assert len(split_products) > 10_000
    assert all(p.price is not None for p in split_products)


def test_old_format_fixture_parses(bani_products):
    # The Bani excerpt; the repaired quoted format parses without row loss.
    assert len(bani_products) > 10_000
    assert all(p.price is not None for p in bani_products)


# --- price parsing ----------------------------------------------------------


def test_price_uses_dot_decimal(split_products):
    # This chain publishes prices with a dot, e.g. 19.19.
    assert split_products[0].price == Decimal("19.19")


def test_price_handles_comma_decimal():
    # parse_price accepts a comma decimal separator even though the current
    # files use a dot, so a future switch needs no code change.
    crawler = SportVisionCrawler()
    products = crawler.parse_csv(
        NEW_HEADER + "\n" + _new_row(maloprodajna_cijena="34,99"), delimiter=";"
    )
    assert len(products) == 1
    assert products[0].price == Decimal("34.99")


def test_unit_price_equals_price_when_not_published(split_products, bani_products):
    # The chain publishes no unit price, so it falls back to the price.
    assert all(p.unit_price == p.price for p in split_products)
    assert all(p.unit_price == p.price for p in bani_products)


# --- barcode ----------------------------------------------------------------


def test_barcode_is_preserved(split_products):
    # Real EAN-13 barcodes come through unchanged.
    barcodes = [p.barcode for p in split_products if p.barcode]
    assert barcodes
    assert any(len(b) == 13 and b.isdigit() for b in barcodes)


def test_empty_barcode_falls_back_to_chain_product_id():
    crawler = SportVisionCrawler()
    products = crawler.parse_csv(
        NEW_HEADER + "\n" + _new_row(sifra="SKU123", barkod=""), delimiter=";"
    )
    assert len(products) == 1
    assert products[0].barcode == "sportvision:SKU123"


# --- availability and sale mapping -----------------------------------------


def test_availability_is_true_when_published_da(split_products, bani_products):
    # Both files mark every product available with DA.
    assert all(p.available is True for p in split_products)
    assert all(p.available is True for p in bani_products)


def test_availability_ne_maps_to_false():
    crawler = SportVisionCrawler()
    products = crawler.parse_csv(
        NEW_HEADER + "\n" + _new_row(dostupnost="NE"), delimiter=";"
    )
    assert products[0].available is False


def test_availability_empty_maps_to_none():
    # An empty availability cell means the chain publishes no availability.
    crawler = SportVisionCrawler()
    products = crawler.parse_csv(
        NEW_HEADER + "\n" + _new_row(dostupnost=""), delimiter=";"
    )
    assert products[0].available is None


def test_sale_flag_with_published_special_price(bani_products):
    # The older format marks sales with DA and publishes the sale price.
    sale = [p for p in bani_products if p.special_price is not None]
    assert sale
    assert all(p.price is not None for p in sale)


def test_sale_flag_mirrors_price_when_no_special_price():
    # A DA sale flag with no published sale price: the listed price is the sale
    # price, so it is mirrored into special_price (issue #37).
    crawler = SportVisionCrawler()
    products = crawler.parse_csv(
        NEW_HEADER + "\n" + _new_row(posebni_oblik_prodaje="DA"), delimiter=";"
    )
    assert products[0].special_price == Decimal("9.99")


# --- anchor price -----------------------------------------------------------


def test_anchor_price_with_real_date_new_format(split_products):
    # The newer format publishes an anchor price with a real ISO date.
    anchored = [p for p in split_products if p.anchor_price is not None]
    assert anchored
    assert all(p.anchor_price_date for p in anchored)


def test_epoch_anchor_date_is_dropped(bani_products):
    # The older format uses 01.01.1970 as "no anchor date"; those rows have no
    # anchor price and no date.
    epoch_rows = [p for p in bani_products if p.anchor_price is None]
    assert epoch_rows
    assert all(p.anchor_price_date is None for p in epoch_rows)


def test_anchor_price_date_parsed_to_iso(bani_products):
    dated = [p for p in bani_products if p.anchor_price_date]
    assert dated
    assert all(datetime.date.fromisoformat(p.anchor_price_date) for p in dated)


# --- row filtering ----------------------------------------------------------


def test_row_without_any_price_is_skipped():
    # A row with no price at all is dropped instead of aborting the file.
    crawler = SportVisionCrawler()
    content = "\n".join(
        [
            NEW_HEADER,
            _new_row(sifra="SKU1"),
            _new_row(sifra="SKU2", maloprodajna_cijena=""),
        ]
    )
    products = crawler.parse_csv(content, delimiter=";")
    assert [p.product_id for p in products] == ["SKU1"]


# --- store identity from the filename --------------------------------------


@pytest.mark.parametrize(
    "filename, store_id, city, street, zipcode",
    [
        # Newer format: hyphen-separated address, city last.
        (
            "30098672140_maloprodaja_josipa-jovica-93-21000-split_8316_roba_21_"
            "20261207_0600.csv",
            "8316",
            "Split",
            "Josipa Jovica 93",
            "21000",
        ),
        # Older format: underscore between street and city.
        (
            "30098672140_maloprodaja_bani-75_10000_ZAGREB_8314_roba_21_20261207_"
            "0721.csv",
            "8314",
            "Zagreb",
            "Bani 75",
            "10000",
        ),
        # A street number that is itself two tokens.
        (
            "30098672140_maloprodaja_ivanecko-naselje-2-28-42000-ivanec_8350_"
            "roba_21_20261207_0600.csv",
            "8350",
            "Ivanec",
            "Ivanecko Naselje 2 28",
            "42000",
        ),
        # The address repeats the postal code and city at the end.
        (
            "30098672140_maloprodaja_svilajska-ulica-31a-31000-osijek-31000-"
            "osijek_8342_roba_21_20261207_0600.csv",
            "8342",
            "Osijek",
            "Svilajska Ulica 31A",
            "31000",
        ),
    ],
)
def test_store_from_filename(filename, store_id, city, street, zipcode):
    crawler = SportVisionCrawler()
    store = crawler.parse_store_from_filename(filename)
    assert store is not None
    assert store.chain == "sportvision"
    assert store.store_id == store_id
    assert store.city == city
    assert store.street_address == street
    assert store.zipcode == zipcode
    assert store.store_type == "store"


def test_store_from_filename_rejects_unparseable():
    crawler = SportVisionCrawler()
    assert crawler.parse_store_from_filename("not-a-price-list.csv") is None


def test_date_from_csv_filename():
    crawler = SportVisionCrawler()
    date = crawler.date_from_csv_filename(
        "30098672140_maloprodaja_bani-75_10000_ZAGREB_8314_roba_21_20261207_0721.csv"
    )
    assert date == datetime.date(2026, 12, 7)
    assert crawler.date_from_csv_filename("random.csv") is None


# --- old-format repair ------------------------------------------------------

OLD_HEADER = (
    '"Naziv proizvoda";"Šifra proizvoda";"Brend proizvoda";'
    '"Trenutna maloprodajna cijena - MPC";'
    '"Informacija da li je proizvod u posebnom obliku prodaje";'
    '"Cijena posebnog oblika prodaje";'
    '"Najmanja cijena 30 dana ako je u posebnom obliku prodaje";'
    '"Sidrena cijena";"Datum sidrene cijene";Bar-kod;'
    '"Informacija o dostupnosti proizvoda"'
)


def test_repair_is_gated_on_old_format_marker():
    crawler = SportVisionCrawler()
    # Without the marker the content is returned untouched.
    assert crawler._repair_old_format("naziv;sifra\na;1\n") == "naziv;sifra\na;1\n"
    # With the marker, \" becomes the CSV doubling "".
    assert (
        crawler._repair_old_format('Naziv proizvoda\n"a \\"b"')
        == 'Naziv proizvoda\n"a ""b"'
    )


def test_repair_fixes_shifted_row():
    # A real malformed Bani line: the name carries a backslash-quote, which
    # shifts the fields until it is repaired into a doubled quote.
    crawler = SportVisionCrawler()
    broken_line = (
        '"ESSENTIALS 16\\" WATERSHORT AM NAVY";812433D740;Speedo;28.99;NE;;;28.99;'
        "10.09.2026;5053744518220;DA"
    )
    products = crawler.parse_csv(
        crawler._repair_old_format(OLD_HEADER + "\n" + broken_line), delimiter=";"
    )
    assert len(products) == 1
    assert products[0].product == 'ESSENTIALS 16" WATERSHORT AM NAVY'
    assert products[0].price == Decimal("28.99")
    assert products[0].barcode == "5053744518220"


def test_repair_is_noop_on_new_format():
    crawler = SportVisionCrawler()
    text = SPLIT_FIXTURE.read_text(encoding="utf-8-sig")
    assert crawler._repair_old_format(text) == text


# --- index date selection ---------------------------------------------------


def _index_url(store_id: str, date: str) -> str:
    return (
        "https://www.sportvision.hr/files/files/cijene/2026-12-07/"
        f"30098672140_maloprodaja_zagreb-1-10000-zagreb_{store_id}"
        f"_roba_21_{date}_0600.csv"
    )


def test_get_index_filters_by_date(monkeypatch):
    # get_index keeps only the CSV links whose filename carries the date.
    crawler = SportVisionCrawler()
    html = (
        f'<a href="{_index_url("8314", "20261207")}">a</a>'
        f'<a href="{_index_url("8316", "20261206")}">b</a>'
        f'<a href="{_index_url("8301", "20261207")}">c</a>'
    )
    monkeypatch.setattr(crawler, "fetch_text", lambda url, **kw: html)
    urls = crawler.get_index(datetime.date(2026, 12, 7))
    assert len(urls) == 2
    assert all("20261207" in u for u in urls)


def test_get_index_keeps_absolute_urls_intact(monkeypatch):
    # The live index links each store CSV with an ABSOLUTE href. The returned
    # URL must be that href unchanged (percent-encoded only where needed) —
    # quoting the scheme colon would turn it into a relative path under the
    # index URL and every download would 404.
    crawler = SportVisionCrawler()
    url = _index_url("8314", "20261207")
    monkeypatch.setattr(crawler, "fetch_text", lambda u, **kw: f'<a href="{url}">a</a>')
    assert crawler.get_index(datetime.date(2026, 12, 7)) == [url]


def test_get_index_resolves_relative_hrefs(monkeypatch):
    # A relative href (if the page ever switches to one) resolves against
    # the index URL, not against a mangled absolute-looking string.
    crawler = SportVisionCrawler()
    href = (
        "/files/files/cijene/2026-12-07/"
        "30098672140_maloprodaja_zagreb-1-10000-zagreb_8314_roba_21_"
        "20261207_0600.csv"
    )
    monkeypatch.setattr(
        crawler, "fetch_text", lambda u, **kw: f'<a href="{href}">a</a>'
    )
    urls = crawler.get_index(datetime.date(2026, 12, 7))
    assert urls == [f"https://www.sportvision.hr{href}"]


def test_get_index_raises_when_date_missing(monkeypatch):
    crawler = SportVisionCrawler()
    html = f'<a href="{_index_url("8314", "20260101")}">a</a>'
    monkeypatch.setattr(crawler, "fetch_text", lambda url, **kw: html)
    with pytest.raises(ValueError, match="No price list"):
        crawler.get_index(datetime.date(2026, 12, 7))
