"""
Tests for the Links price-list adapter (NN 101/2026, issue #517).

The parser tests run against REAL files downloaded from the published URLs
(see adapter-links-report.md): two stores from the 2026-12-07 manifest —
Zagreb Trešnjevka and the Webshop — plus one store file from 2026-11-20,
before the filename gained its OIB prefix and the "CJENIK-ROBE" marker, and
before the column order changed. As of 2026-12-07 Links publishes the same
goods list for every store, so the two current fixtures are byte-identical;
they still cover two different store URLs from the manifest.

No network: the manifest is served by monkeypatched fetch_text.
"""

import json
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from crawler.store.base import CrawlerBlocked
from crawler.store.links import LinksCrawler

FIXTURES = Path(__file__).parents[2] / "fixtures" / "links"

# The two real store files of 2026-12-07, from two different manifest URLs.
CURRENT_FIXTURES = [
    FIXTURES / "zagreb-tresnjevka-2026-12-07.csv",
    FIXTURES / "webshop-2026-12-07.csv",
]
# The same store's file of 2026-11-20: older filename and column order.
OLD_FIXTURE = FIXTURES / "zagreb-tresnjevka-2026-11-20.csv"

ROW_COUNTS = {
    CURRENT_FIXTURES[0]: 8663,
    CURRENT_FIXTURES[1]: 8663,
    OLD_FIXTURE: 9148,
}


@pytest.fixture(scope="module")
def crawler() -> LinksCrawler:
    return LinksCrawler()


def read_fixture(path: Path) -> str:
    return path.read_text(encoding="utf-8-sig", newline="")


@pytest.fixture(scope="module")
def current_products(crawler: LinksCrawler):
    """Parsed products of the 2026-12-07 fixture (both files are identical)."""
    text = read_fixture(CURRENT_FIXTURES[0])
    return crawler.parse_csv(text, delimiter=";")


# ---------------------------------------------------------------------------
# Parsing the real files
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("path", CURRENT_FIXTURES)
def test_every_real_file_parses(crawler: LinksCrawler, path: Path):
    """Both real store files parse to every one of their rows."""
    text = read_fixture(path)
    products = crawler.parse_csv(text, delimiter=";")
    assert len(products) == ROW_COUNTS[path]


def test_price_decimal_comma(crawler: LinksCrawler, current_products):
    """Prices use the Croatian decimal comma and parse to exact decimals."""
    for product in current_products:
        assert product.price == product.price.quantize(Decimal("0.01"))
    # The first row of the fixture: "Futrola SAMSUNG ... ;29,99"
    assert current_products[0].price == Decimal("29.99")


def test_unit_price_absent_falls_back_to_price(crawler: LinksCrawler, current_products):
    """The "Cijena za jedinicu mjere" column is published empty; the unit
    price then falls back to the retail price (base.fix_product_data)."""
    for product in current_products:
        assert product.unit_price == product.price


def test_barcode_and_fallback(crawler: LinksCrawler, current_products):
    """Published barcodes are kept as-is; empty ones get <chain>:<product_id>.

    The chain also publishes non-EAN placeholders ("LDU") and internal codes;
    they stay untouched rather than being guessed away.
    """
    fallback = [p for p in current_products if p.barcode == f"links:{p.product_id}"]
    published = [p for p in current_products if p.barcode != f"links:{p.product_id}"]
    # Measured on the 2026-12-07 file: 517 of 8663 rows have no barcode.
    assert len(fallback) == 517
    assert len(published) == len(current_products) - 517
    assert any(p.barcode.isdigit() and len(p.barcode) == 13 for p in published)
    assert any(p.barcode == "LDU" for p in published)


def test_availability_not_published(crawler: LinksCrawler, current_products):
    """Links publishes no availability column, so `available` stays None and
    absence is never read as "unavailable" (issue #509)."""
    assert all(p.available is None for p in current_products)


def test_sale_flag_and_anchor_price(crawler: LinksCrawler, current_products):
    """The sale flag is the free-text "Posebni oblik prodaje" name, and every
    row carries the NN 132/2026 anchor ("Bazna cijena") price."""
    on_sale = [p for p in current_products if p.special_sale_type]
    not_on_sale = [p for p in current_products if p.special_sale_type is None]
    assert on_sale  # measured: 1188 rows on the 2026-12-07 file
    assert not_on_sale
    # The sale name is a promotion name, e.g. "Karcher promo 07.08. - 31.12."
    assert any("promo" in p.special_sale_type.lower() for p in on_sale)

    # Anchor price: present on every row, never dated by the chain (issue
    # #507 compares the anchor with the current price).
    for p in current_products:
        assert p.anchor_price is not None
        assert p.anchor_price_date is None
    # Most on-sale rows are discounted from the anchor price; measured on
    # the 2026-12-07 file: 1175 of the 1188 sale rows have anchor > price,
    # and 1603 rows overall are below their anchor price.
    discounted = [p for p in on_sale if p.anchor_price > p.price]
    assert len(discounted) == 1175
    assert sum(1 for p in current_products if p.anchor_price > p.price) == 1603


def test_row_filtering_keeps_every_real_row(crawler: LinksCrawler):
    """No real row is filtered out: every row carries the required fields."""
    for path, expected in ROW_COUNTS.items():
        text = read_fixture(path)
        assert len(crawler.parse_csv(text, delimiter=";")) == expected


def test_row_without_required_field_is_skipped(crawler: LinksCrawler):
    """A row missing the product id is skipped, not imported with a hole."""
    text = (
        "Naziv proizvoda;Šifra proizvoda;Robna marka;Jedinica mjere;"
        "Maloprodajna cijena;Posebni oblik prodaje;Cijena za jedinicu mjere;"
        "Barkod;Bazna cijena\n"
        "Test proizvod;123;TEST;kom;1,99;;1,99;1234567890123;1,99\n"
        ";456;TEST;kom;2,99;;2,99;1234567890124;2,99\n"
    )
    products = crawler.parse_csv(text, delimiter=";")
    assert len(products) == 1
    assert products[0].product_id == "123"


def test_missing_required_column_abandons_file(crawler: LinksCrawler):
    """A file without the anchor column is abandoned (NN 101/2026 field)."""
    text = (
        "Naziv proizvoda;Šifra proizvoda;Robna marka;Jedinica mjere;"
        "Maloprodajna cijena;Posebni oblik prodaje;Barkod\n"
        "Test proizvod;123;TEST;kom;1,99;;1234567890123\n"
    )
    with pytest.raises(ValueError, match="Bazna cijena"):
        crawler.parse_csv(text, delimiter=";")


def test_missing_sale_flag_column_abandons_file(crawler: LinksCrawler):
    """The sale flag is required (E2 #507 reads it); a file without it is
    abandoned rather than silently read as "no sales"."""
    text = (
        "Naziv proizvoda;Šifra proizvoda;Robna marka;Jedinica mjere;"
        "Maloprodajna cijena;Barkod;Bazna cijena\n"
        "Test proizvod;123;TEST;kom;1,99;;1234567890123;2,99\n"
    )
    with pytest.raises(ValueError, match="Posebni oblik prodaje"):
        crawler.parse_csv(text, delimiter=";")


def test_missing_optional_column_only_warns(crawler: LinksCrawler):
    """Dropping the optional columns keeps the file; unit price falls back."""
    text = (
        "Naziv proizvoda;Šifra proizvoda;Robna marka;Jedinica mjere;"
        "Maloprodajna cijena;Posebni oblik prodaje;Barkod;Bazna cijena\n"
        "Test proizvod;123;TEST;kom;1,99;;1234567890123;2,99\n"
    )
    products = crawler.parse_csv(text, delimiter=";")
    assert len(products) == 1
    assert products[0].special_sale_type is None
    assert products[0].anchor_price == Decimal("2.99")
    # "Cijena za jedinicu mjere" and "Neto količina" are absent: the unit
    # price falls back to the price, the quantity stays an empty string.
    assert products[0].unit_price == Decimal("1.99")
    assert products[0].quantity == ""


def test_old_format_file_parses(crawler: LinksCrawler):
    """The 2026-11-20 file has a different column order; DictReader maps by
    header, so it parses the same."""
    text = read_fixture(OLD_FIXTURE)
    products = crawler.parse_csv(text, delimiter=";")
    assert len(products) == ROW_COUNTS[OLD_FIXTURE]
    assert all(p.price is not None and p.anchor_price is not None for p in products)


# ---------------------------------------------------------------------------
# Manifest and store handling
# ---------------------------------------------------------------------------


MANIFEST: dict[str, Any] = {
    "vatId": "32614011568",
    "name": "LINKS d.o.o.",
    "pricelists": [
        {
            "date": "2026-12-07",
            "locationName": "Zagreb Trešnjevka",
            "url": "https://cjenici.store-explorer.com/links/32614011568_prodavaonica_Glamocka 1 Zagreb_1_CJENIK-ROBE_19_07.12.2026_0258.csv",
        },
        {
            "date": "2026-12-06",
            "locationName": "Webshop",
            "url": "https://cjenici.store-explorer.com/links/32614011568_webshop_Sv. Nedelja, Ljubljanska 2 Sv.Nedelja_WS_CJENIK-ROBE_18_06.12.2026_0258.csv",
        },
    ],
}


def test_manifest_filters_by_date(crawler: LinksCrawler, monkeypatch):
    """get_pricelists returns only the entries for the requested date."""
    monkeypatch.setattr(crawler, "fetch_text", lambda url, **kw: json.dumps(MANIFEST))
    entries = crawler.get_pricelists(date(2026, 12, 7))
    assert len(entries) == 1
    assert entries[0]["locationName"] == "Zagreb Trešnjevka"


def test_manifest_missing_date_raises(crawler: LinksCrawler, monkeypatch):
    """A date the manifest doesn't hold raises ValueError naming what it has."""
    monkeypatch.setattr(crawler, "fetch_text", lambda url, **kw: json.dumps(MANIFEST))
    with pytest.raises(ValueError, match="No Links price list for 2026-12-05"):
        crawler.get_pricelists(date(2026, 12, 5))


def test_manifest_empty_raises(crawler: LinksCrawler, monkeypatch):
    monkeypatch.setattr(
        crawler, "fetch_text", lambda url, **kw: json.dumps({"pricelists": []})
    )
    with pytest.raises(ValueError, match="No Links price list"):
        crawler.get_pricelists(date(2026, 12, 7))


def test_store_from_current_filename(crawler: LinksCrawler):
    """OIB prefix + CJENIK-ROBE marker: code, type, address and city parse."""
    entry = MANIFEST["pricelists"][0]
    store = crawler.parse_store(entry)
    assert store is not None
    assert store.chain == "links"
    assert store.store_id == "1"
    assert store.store_type == "prodavaonica"
    assert store.name == "Links Zagreb Trešnjevka"
    assert store.city == "Zagreb"
    assert store.street_address == "Glamocka 1"


def test_store_webshop_and_two_word_city(crawler: LinksCrawler):
    entry = {
        "locationName": "Slavonski Brod",
        "url": "https://cjenici.store-explorer.com/links/32614011568_prodavaonica_Matije Mesica 8 Slavonski Brod_9_CJENIK-ROBE_19_07.12.2026_0258.csv",
    }
    store = crawler.parse_store(entry)
    assert store is not None
    assert store.store_id == "9"
    assert store.city == "Slavonski Brod"
    assert store.street_address == "Matije Mesica 8"

    webshop = crawler.parse_store(MANIFEST["pricelists"][1])
    assert webshop is not None
    assert webshop.store_type == "webshop"
    assert webshop.store_id == "WS"
    assert webshop.city == "Sveta Nedelja"


def test_store_old_filename_without_oib(crawler: LinksCrawler):
    """The pre-2026-11-25 filename has no OIB prefix and no CJENIK-ROBE."""
    entry = {
        "locationName": "Pula 2024",
        "url": "https://cjenici.store-explorer.com/links/prodavaonica_Boze Gumpca 32_PULA2_1_20.11.2026_1050.csv",
    }
    store = crawler.parse_store(entry)
    assert store is not None
    assert store.store_id == "PULA2"
    assert store.store_type == "prodavaonica"
    # No city in the address: it stays empty rather than guessed.
    assert store.city == ""
    assert store.street_address == "Boze Gumpca 32"


def test_store_bad_filenames_rejected(crawler: LinksCrawler):
    """A filename that doesn't match the pattern skips the store loudly."""
    bad = [
        "https://cjenici.store-explorer.com/links/random.csv",
        "https://cjenici.store-explorer.com/links/32614011568_magacin_Some Place_5_CJENIK-ROBE_19_07.12.2026_0258.csv",
        "https://cjenici.store-explorer.com/links/32614011568_prodavaonica_Address_1_CJENIK-ROBE_19_07-12-2026_0258.csv",
    ]
    for url in bad:
        assert crawler.parse_store({"locationName": "X", "url": url}) is None


def test_iter_stores_skips_failed_store(crawler: LinksCrawler, monkeypatch):
    """One store failing to download doesn't stop the others."""
    import httpx

    url_a = (
        "https://cjenici.store-explorer.com/links/32614011568_prodavaonica_"
        "Glamocka 1 Zagreb_1_CJENIK-ROBE_19_07.12.2026_0258.csv"
    )
    url_b = (
        "https://cjenici.store-explorer.com/links/32614011568_prodavaonica_"
        "Kumiciceva 43 Rijeka_2_CJENIK-ROBE_19_07.12.2026_0258.csv"
    )
    manifest = {
        "pricelists": [
            {"date": "2026-12-07", "locationName": "A", "url": url_a},
            {"date": "2026-12-07", "locationName": "B", "url": url_b},
        ]
    }
    csv_text = (
        "Naziv proizvoda;Šifra proizvoda;Robna marka;Jedinica mjere;"
        "Maloprodajna cijena;Posebni oblik prodaje;Cijena za jedinicu mjere;"
        "Barkod;Bazna cijena\n"
        "Test proizvod;123;TEST;kom;1,99;;1,99;1234567890123;2,99\n"
    )

    def fake_fetch(url, **kw):
        if url.endswith("manifest.json"):
            return json.dumps(manifest)
        if url == url_a:
            raise httpx.ConnectError("down")
        return csv_text

    monkeypatch.setattr(crawler, "fetch_text", fake_fetch)
    stores = list(crawler.iter_stores(date(2026, 12, 7)))
    assert len(stores) == 1
    assert stores[0].store_id == "2"
    assert len(stores[0].items) == 1


def test_iter_stores_propagates_blocked(crawler: LinksCrawler, monkeypatch):
    """A 403 on the manifest host ends the chain (crawl_chain keeps stores)."""
    monkeypatch.setattr(
        crawler,
        "fetch_text",
        lambda url, **kw: (_ for _ in ()).throw(CrawlerBlocked("403")),
    )
    with pytest.raises(CrawlerBlocked):
        list(crawler.iter_stores(date(2026, 12, 7)))
