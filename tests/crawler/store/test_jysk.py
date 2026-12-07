"""
Tests for the JYSK price-list adapter.

The parser tests run against REAL files downloaded from the chain's published
price lists (tests/fixtures/jysk/), so the mapping is checked against the
format JYSK actually publishes, not a guess. The store/manifest tests are
synthetic: they check the address split, the webshop entry and the URL
construction without touching the network.
"""

import csv
import datetime
import json
from decimal import Decimal
from pathlib import Path

import pytest

from crawler.store.base import CrawlerBlocked
from crawler.store.jysk import JyskCrawler

FIXTURES = Path(__file__).resolve().parents[2] / "fixtures" / "jysk"

# The two store files and the webshop file, downloaded 2026-12-07 from the
# chain's S3-backed CloudFront host (files/prices/07-12-2026/).
STORE_FIXTURES = ["store_V625.csv", "store_V601.csv"]
ALL_FIXTURES = STORE_FIXTURES + ["webshop.csv"]

# Row counts measured on the downloaded files, after the placeholder and
# empty-price rows are filtered out (see keep_row).
EXPECTED_COUNTS = {
    "store_V625.csv": 6626,
    "store_V601.csv": 6756,
    "webshop.csv": 4514,
}

HEADER = (
    "Naziv artikla;Kod artikla;Robna marka;Mjerna jedinica;Jedinična cijena;"
    "Maloprodajna cijena;Aktivna i najniža promotivna cijena;"
    "Aktivna i najniža promotivna cijena (količina);Sidrena cijena;Barkod;Dostupnost"
)


def _row(
    name="TEST ARTIKL",
    code="123456",
    brand="",
    unit="KOM.",
    unit_price="1.00",
    price="2.00",
    promo="",
    qty="",
    anchor="0.00",
    barcode="1234567890123",
    avail="dostupno",
):
    return ";".join(
        [name, code, brand, unit, unit_price, price, promo, qty, anchor, barcode, avail]
    )


@pytest.fixture
def crawler():
    return JyskCrawler()


def _parse(crawler, fixture):
    text = (FIXTURES / fixture).read_text(encoding="utf-8-sig")
    return crawler.parse_csv(text, delimiter=";")


# --- real files -------------------------------------------------------------


@pytest.mark.parametrize("fixture", ALL_FIXTURES)
def test_real_files_parse(crawler, fixture):
    products = _parse(crawler, fixture)
    assert products, f"{fixture} parsed to zero products"
    assert len(products) == EXPECTED_COUNTS[fixture]


@pytest.mark.parametrize("fixture", ALL_FIXTURES)
def test_prices_are_positive_decimals(crawler, fixture):
    for p in _parse(crawler, fixture):
        assert isinstance(p.price, Decimal)
        # The 0.01 placeholder rows are filtered; every kept price is real.
        assert p.price > Decimal("0.01")
        assert p.price == p.price.quantize(Decimal("0.01"))


@pytest.mark.parametrize("fixture", ALL_FIXTURES)
def test_unit_price_present(crawler, fixture):
    for p in _parse(crawler, fixture):
        assert p.unit_price is not None
        assert p.unit_price > Decimal("0")


@pytest.mark.parametrize("fixture", ALL_FIXTURES)
def test_barcode_present(crawler, fixture):
    for p in _parse(crawler, fixture):
        # NN 101/2026 requires the barcode; the chain publishes an EAN.
        assert p.barcode
        assert p.barcode.isdigit()


@pytest.mark.parametrize("fixture", ALL_FIXTURES)
def test_availability_is_boolean(crawler, fixture):
    for p in _parse(crawler, fixture):
        # "dostupno"/"nedostupno" must map to True/False, never None.
        assert p.available in (True, False)


@pytest.mark.parametrize("fixture", ALL_FIXTURES)
def test_sale_flag_never_fake(crawler, fixture):
    for p in _parse(crawler, fixture):
        if p.special_price is not None:
            # A stored special price must be a real discount, so the
            # downstream fake-sale check (#507) sees a genuine promotion.
            assert p.special_price < p.price


@pytest.mark.parametrize("fixture", ALL_FIXTURES)
def test_anchor_price_mapping(crawler, fixture):
    products = _parse(crawler, fixture)
    anchored = [p for p in products if p.anchor_price is not None]
    assert anchored, f"{fixture} published no anchor prices"
    for p in anchored:
        # The files state no reference date, so none is claimed.
        assert p.anchor_price_date is None
        assert p.anchor_price > Decimal("0")


@pytest.mark.parametrize("fixture", ALL_FIXTURES)
def test_placeholder_rows_filtered(crawler, fixture):
    products = _parse(crawler, fixture)
    # The 0.01 kuna placeholder rows (always nedostupno) and the rows with no
    # price at all are dropped; neither may reach the archive.
    assert all(p.price != Decimal("0.01") for p in products)
    assert all(p.price is not None for p in products)


def test_placeholder_rows_are_unavailable(crawler):
    # Corroboration for the filter: in the raw files every 0.01 row is marked
    # nedostupno, so dropping them loses no availability information.
    with open(FIXTURES / "store_V625.csv", encoding="utf-8-sig", newline="") as f:
        rows = list(csv.DictReader(f, delimiter=";"))
    placeholder = [r for r in rows if r["Maloprodajna cijena"] == "0.01"]
    assert placeholder
    assert all(r["Dostupnost"] == "nedostupno" for r in placeholder)


# --- synthetic: price parsing ----------------------------------------------


def test_decimal_comma_price(crawler):
    # The real files use "." but parse_price must also accept "," decimals.
    text = HEADER + "\n" + _row(price="5,50", unit_price="5,50") + "\n"
    products = crawler.parse_csv(text, delimiter=";")
    assert len(products) == 1
    assert products[0].price == Decimal("5.50")


def test_unit_price_and_barcode_mapping(crawler):
    text = (
        HEADER
        + "\n"
        + _row(barcode="5901234123457", unit="m", unit_price="3.33")
        + "\n"
    )
    p = crawler.parse_csv(text, delimiter=";")[0]
    assert p.barcode == "5901234123457"
    assert p.unit == "m"
    assert p.unit_price == Decimal("3.33")


def test_availability_mapping(crawler):
    text = (
        HEADER
        + "\n"
        + _row(avail="dostupno")
        + "\n"
        + _row(code="2", avail="nedostupno")
        + "\n"
    )
    products = crawler.parse_csv(text, delimiter=";")
    assert [p.available for p in products] == [True, False]


def test_promo_equal_retail_is_not_a_sale(crawler):
    # promo == retail: no promotion, special_price stays empty.
    text = HEADER + "\n" + _row(price="9.99", promo="9.99", qty="1.000") + "\n"
    p = crawler.parse_csv(text, delimiter=";")[0]
    assert p.special_price is None


def test_promo_above_retail_with_qty_one_is_not_a_sale(crawler):
    text = HEADER + "\n" + _row(price="9.99", promo="12.00", qty="1.000") + "\n"
    p = crawler.parse_csv(text, delimiter=";")[0]
    assert p.special_price is None


def test_multi_buy_promo_normalized_per_unit(crawler):
    # "2 for 9.99" on a 6.99 item: the stored special price is the per-unit
    # price, so the fake-sale check sees a real discount.
    text = HEADER + "\n" + _row(price="6.99", promo="9.99", qty="2.000") + "\n"
    p = crawler.parse_csv(text, delimiter=";")[0]
    assert p.special_price == Decimal("5.00")  # 9.99 / 2 = 4.995, rounded
    assert p.special_price < p.price


def test_missing_promo_column_still_parses(crawler):
    # The promo columns are optional; the file parses without them.
    header = ";".join(c for c in HEADER.split(";") if "promotivna" not in c)
    row = ";".join(
        v for c, v in zip(HEADER.split(";"), _row().split(";")) if "promotivna" not in c
    )
    p = crawler.parse_csv(header + "\n" + row + "\n", delimiter=";")[0]
    assert p.price == Decimal("2.00")
    assert p.special_price is None


def test_missing_required_column_raises(crawler):
    header = ";".join(c for c in HEADER.split(";") if c != "Barkod")
    row = ";".join(
        v for c, v in zip(HEADER.split(";"), _row().split(";")) if c != "Barkod"
    )
    with pytest.raises(ValueError, match="Barkod"):
        crawler.parse_csv(header + "\n" + row + "\n", delimiter=";")


# --- synthetic: row filtering ----------------------------------------------


def test_keep_row_drops_empty_prices(crawler):
    # A row with no price at all (spare parts) is dropped, not parsed.
    text = (
        HEADER
        + "\n"
        + _row(price="", unit_price="", promo="")
        + "\n"
        + _row(code="2")
        + "\n"
    )
    products = crawler.parse_csv(text, delimiter=";")
    assert len(products) == 1
    assert products[0].product_id == "2"


def test_keep_row_drops_placeholder_price(crawler):
    text = (
        HEADER
        + "\n"
        + _row(price="0.01", unit_price="0.01", promo="0.01", anchor="0.01")
        + "\n"
    )
    assert crawler.parse_csv(text, delimiter=";") == []


def test_keep_row_keeps_promo_only_row(crawler):
    # Retail empty but a promo price present: the promo becomes the price.
    text = (
        HEADER + "\n" + _row(price="", unit_price="", promo="4.50", qty="1.000") + "\n"
    )
    p = crawler.parse_csv(text, delimiter=";")[0]
    assert p.price == Decimal("4.50")


# --- synthetic: store and manifest handling --------------------------------


def test_split_address_known_city(crawler):
    assert crawler.split_address("PAKRAČKA ULICA 11 BJELOVAR") == (
        "PAKRAČKA ULICA 11",
        "BJELOVAR",
    )


def test_split_address_multiword_city(crawler):
    # "SLAVONSKI BROD" is one city of two words; the street ends at "284".
    assert crawler.split_address("OSJEČKA ULICA 284 SLAVONSKI BROD") == (
        "OSJEČKA ULICA 284",
        "SLAVONSKI BROD",
    )


def test_split_address_trailing_unit_letters(crawler):
    # The address ends "... 171 A B C"; only VARAŽDIN is the city.
    assert crawler.split_address("OPTUJSKA ULICA 171 A B C VARAŽDIN") == (
        "OPTUJSKA ULICA 171 A B C",
        "VARAŽDIN",
    )


def test_split_address_unknown_city_fallback(crawler):
    # Cities missing from the map are still extracted from trailing caps.
    assert crawler.split_address("ZAPREŠIČKA, JABLANOVEC 2 DONJA BISTRA") == (
        "ZAPREŠIČKA, JABLANOVEC 2",
        "DONJA BISTRA",
    )
    assert crawler.split_address("ALFREDA NOBELA 6 SOP") == ("ALFREDA NOBELA 6", "SOP")


def test_parse_store_entry(crawler):
    store = crawler.parse_store(
        {
            "key": "files/prices/07-12-2026/store_X.CSV",
            "name": "store_X.CSV",
            "storeName": "ULICA 84. GARDIJSKE BOJNE 16 ZADAR",
            "storeId": "V601",
            "type": "store",
        }
    )
    assert store is not None
    assert store.chain == "jysk"
    assert store.store_id == "V601"
    assert store.city == "ZADAR"
    assert store.street_address == "ULICA 84. GARDIJSKE BOJNE 16"
    assert store.store_type == "store"


def test_parse_store_webshop(crawler):
    # The webshop entry carries no code or name; it gets the fixed identity.
    store = crawler.parse_store(
        {
            "key": "files/prices/07-12-2026/webshop___1734.CSV",
            "name": "webshop___1734.CSV",
            "storeName": "",
            "storeId": "",
            "type": "webshop",
        }
    )
    assert store is not None
    assert store.store_id == "webshop"
    assert store.name == "JYSK webshop"
    assert store.store_type == "webshop"


def test_parse_store_without_key(crawler):
    assert (
        crawler.parse_store({"storeName": "X", "storeId": "V1", "type": "store"})
        is None
    )


def test_manifest_url_and_file_url(crawler):
    url = crawler.get_manifest_url(datetime.date(2026, 12, 7))
    assert url.endswith("/files/prices/07-12-2026/manifest.json")
    # The file name holds spaces and diacritics; each segment is encoded.
    file_url = crawler.file_url(
        "files/prices/07-12-2026/store_PAKRAČKA ULICA 11 BJELOVAR_V625.CSV"
    )
    assert "%C4%8C" in file_url  # Č encoded
    assert " " not in file_url


def test_get_manifest_validates(crawler, monkeypatch):
    # A manifest that is not JSON, or lists no files, fails the date.
    monkeypatch.setattr(crawler, "fetch_text", lambda url, **kw: "{}")
    with pytest.raises(ValueError, match="no price-list files"):
        crawler.get_manifest(datetime.date(2026, 12, 7))

    monkeypatch.setattr(crawler, "fetch_text", lambda url, **kw: "not json")
    with pytest.raises(ValueError, match="not valid JSON"):
        crawler.get_manifest(datetime.date(2026, 12, 7))


def test_get_manifest_parses_real_shape(crawler, monkeypatch):
    manifest = {
        "generatedAt": "2026-12-06T19:59:00Z",
        "date": "07-12-2026",
        "files": [
            {
                "key": "files/prices/07-12-2026/a.CSV",
                "storeName": "X 1 ZAGREB",
                "type": "store",
                "storeId": "V1",
            },
        ],
    }
    monkeypatch.setattr(crawler, "fetch_text", lambda url, **kw: json.dumps(manifest))
    assert crawler.get_manifest(datetime.date(2026, 12, 7)) == manifest


def test_blocked_propagates_from_store(crawler, monkeypatch):
    # A 403 on a store file ends the chain, it is not swallowed per store.
    monkeypatch.setattr(
        crawler,
        "get_manifest",
        lambda date: {
            "files": [
                {
                    "key": "k",
                    "storeName": "X 1 ZAGREB",
                    "storeId": "V1",
                    "type": "store",
                }
            ]
        },
    )

    def blocked(url, **kw):
        raise CrawlerBlocked("403")

    monkeypatch.setattr(crawler, "fetch_text", blocked)
    with pytest.raises(CrawlerBlocked):
        list(crawler.iter_stores(datetime.date(2026, 12, 7)))


def test_failed_store_file_is_skipped(crawler, monkeypatch):
    # One unreadable file does not lose the other stores.
    monkeypatch.setattr(
        crawler,
        "get_manifest",
        lambda date: {
            "files": [
                {
                    "key": "bad",
                    "storeName": "X 1 ZAGREB",
                    "storeId": "V1",
                    "type": "store",
                },
                {
                    "key": "good",
                    "storeName": "Y 2 ZAGREB",
                    "storeId": "V2",
                    "type": "store",
                },
            ]
        },
    )

    def fake_fetch(url, **kw):
        if url.endswith("bad"):
            raise OSError("down")
        return HEADER + "\n" + _row(code="9") + "\n"

    monkeypatch.setattr(crawler, "fetch_text", fake_fetch)
    stores = list(crawler.iter_stores(datetime.date(2026, 12, 7)))
    assert len(stores) == 1
    assert stores[0].store_id == "V2"
    assert len(stores[0].items) == 1
