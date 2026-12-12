"""Tests for the Ljekarna Krapinsko-zagorske županije adapter (issue #441).

Parser tests run against the REAL published sample under
evidence/krapina/sample.csv: a 2 KB range fetch of the chain's price-list
file, recorded in the 2026-12-11 pharmacy census
(~/Research/jobs/2026-12-06-cjena-hr/pharmacies-20261211/verify/samples/
ljekarna-kzz.hr.txt). The two "#" lines the census tool prepended (index/
file provenance) are not part of the CSV and are stripped in sample.csv;
the remaining bytes are kept exactly as published — CRLF line endings and
the trailing row cut mid-name by the range fetch included. The verbatim
census capture is kept beside it as evidence/krapina/raw-capture.txt.

Fixture rows are never invented: every price, EAN, barcode, quantity and
date asserted below is an immutable copy of a row in that capture. Rows
with empty trailing fields (bazna_cijena) stay empty — no value is
invented for them.

The live site is reachable (the rig's DNS for ljekarna-kzz.hr resolves as
of 2026-12-12): the Cjenik index was probed once and its real file names
are carried in the test index fixtures below. Tests still run offline —
the network paths are mocked at the adapter's fetch_text boundary,
following tests/test_lepes.py and tests/test_talan.py; no test touches
the network. Synthetic edge-case rows/links (clearly marked below) exist
only to pin the guards; they are schema-level scaffolding, not published
data.
"""

import datetime
from decimal import Decimal
from pathlib import Path

import httpx
import pytest

from crawler.crawl import CRAWLERS
from crawler.cli.daily import EXPECTED
from crawler.store.base import CrawlerBlocked
from crawler.store.krapina import KrapinaCrawler
from service.chain_categories import CHAIN_CATEGORIES
from service.chain_names import CHAIN_DISPLAY_NAMES

SAMPLE = Path(__file__).resolve().parents[1] / "evidence" / "krapina" / "sample.csv"

# The real published file name, from the census sample's provenance lines:
# OIB 29674792830, store token DESINIC_TABORGRADSKA-8, unit 007, published
# 2026-12-11 at 14:28. This is the Desinić (Taborgradska 8) location's list.
REAL_URL = (
    "https://ljekarna-kzz.hr/cijene/"
    "29674792830_DESINIC_TABORGRADSKA-8_007_ROBA_001_20261211_1428.CSV"
)

# The real file names of the live Cjenik index, probed once 2026-12-12:
# the chain publishes one list per location per day, archived by date.
# All are ROBA (goods) files; the index carries no services files.
OTHER_REAL_URLS = [
    "https://ljekarna-kzz.hr/cijene/"
    "29674792830_HUM-NA-SUTLI_HUM-NA-SUTLI-172-1-HUM-NA-SUTLI"
    "_004_ROBA_001_20261211_1428.CSV",
    "https://ljekarna-kzz.hr/cijene/"
    "29674792830_KRAPINA_MAGISTRATSKA-11-KRAPINA_002_ROBA_001_20261211_1428.CSV",
    "https://ljekarna-kzz.hr/cijene/"
    "29674792830_KRAPINSKE-TOPLICE_ANTUNA-MIHANOVICA-3D-49217-KRAPINSKE-TOPLICE"
    "_006_ROBA_001_20261211_1428.CSV",
    "https://ljekarna-kzz.hr/cijene/"
    "29674792830_SV-KRIZ-ZACRETJE_TRG-DR-LEMBERGERA-1-SV-KRIZ-ZACRETJE"
    "_005_ROBA_001_20261211_1428.CSV",
    "https://ljekarna-kzz.hr/cijene/"
    "29674792830_ZABOK_M-GUPCA-63-49210-ZABOK_001_ROBA_001_20261211_1428.CSV",
]

# The real archived Desinić file of 2026-12-09, also listed on the live
# index (used for the date-fallback test below).
OLDER_DESINIC_URL = (
    "https://ljekarna-kzz.hr/cijene/"
    "29674792830_DESINIC_TABORGRADSKA-8_007_ROBA_001_20261209_1124.CSV"
)

# The exact header the chain publishes (the NN schema family; note the
# spelling poseban_oblik_prodaje, as Ljekarne LEPEŠ, not zadar's
# posebni_oblik_prodaje).
HEADER = (
    "naziv;sifra;marka;neto_kolicina;jedinica_mjere;maloprodajna_cijena;"
    "poseban_oblik_prodaje;cijena_za_jedinicu_mjere;barkod;ean_barkod;"
    "bazna_cijena"
)

# A mock index page carrying the real file names plus the edge cases the
# guards must reject: a future-dated file (skipped), a services file (the
# pattern requires ROBA), a foreign host, plain HTTP, a subdomain, a
# userinfo URL, a non-default port, a path traversal, and a non-price-list
# document. All synthetic links are scaffolding, not published data.
INDEX_HTML = (
    """<!DOCTYPE html>
<html><body><ul>
<li><a href="""
    + '"'
    + "29674792830_DESINIC_TABORGRADSKA-8_007_ROBA_001_20261211_1428.CSV"
    + """">Desinić 11.12.</a></li>
<li><a href="""
    + '"'
    + OLDER_DESINIC_URL
    + """">Desinić 09.12.</a></li>
"""
    + "\n".join(f'<li><a href="{u}">L</a></li>' for u in OTHER_REAL_URLS)
    + """
<li><a href="29674792830_ZABOK_M-GUPCA-63-49210-ZABOK_001_ROBA_001_20261213_0800.CSV">Buduće</a></li>
<li><a href="29674792830_ZABOK_M-GUPCA-63-49210-ZABOK_001_USLUGE_001_20261211_1428.CSV">Usluge</a></li>
<li><a href="https://other.example.org/29674792830_DESINIC_TABORGRADSKA-8_007_ROBA_001_20261211_1428.CSV">Tuđi host</a></li>
<li><a href="http://ljekarna-kzz.hr/29674792830_DESINIC_TABORGRADSKA-8_007_ROBA_001_20261211_1428.CSV">Bez veze</a></li>
<li><a href="https://cdn.ljekarna-kzz.hr/29674792830_DESINIC_TABORGRADSKA-8_007_ROBA_001_20261211_1428.CSV">Poddomena</a></li>
<li><a href="https://user@ljekarna-kzz.hr/29674792830_DESINIC_TABORGRADSKA-8_007_ROBA_001_20261211_1428.CSV">Userinfo</a></li>
<li><a href="https://ljekarna-kzz.hr:8443/29674792830_DESINIC_TABORGRADSKA-8_007_ROBA_001_20261211_1428.CSV">Port 8443</a></li>
<li><a href="../29674792830_DESINIC_TABORGRADSKA-8_007_ROBA_001_20261211_1428.CSV">Traversal</a></li>
<li><a href="%2e%2e/29674792830_DESINIC_TABORGRADSKA-8_007_ROBA_001_20261211_1428.CSV">Encoded traversal</a></li>
<li><a href="/cijene/napomena.pdf">Napomena</a></li>
</ul></body></html>"""
)

# robots.txt content that allows everything (no Disallow line).
ROBOTS_ALLOW = "User-agent: *\n"

ROBOTS_URL = "https://ljekarna-kzz.hr/robots.txt"


@pytest.fixture(scope="module")
def crawler():
    """A crawler for the pure parser tests; no network involved."""
    return KrapinaCrawler()


def test_chain_and_index_url():
    assert KrapinaCrawler.CHAIN == "krapina"
    assert KrapinaCrawler.BASE_URL == "https://ljekarna-kzz.hr"
    # Files are discovered through the Cjenik index page, never through
    # the hardcoded dated sample (the issue's acceptance).
    assert KrapinaCrawler.INDEX_URL == "https://ljekarna-kzz.hr/cijene/"


def test_politeness_and_invalid_gtin_handling():
    # The ticket asks for at least one second between requests; the
    # sibling pharmacy chains use 2.0.
    assert KrapinaCrawler.REQUEST_DELAY >= 1.0
    # sifra is a pharmacy-internal code (C0xxxxx), not a GTIN: rows
    # without a valid barcode synthesize through the #416 mechanism.
    assert KrapinaCrawler.USE_CHAIN_ID_FOR_INVALID_GTIN is True


# --- the real census sample ----------------------------------------------


def test_sample_file_parses_to_the_complete_rows(crawler):
    """The census sample is a truncated 2 KB range fetch: the header, 34
    complete rows, and a last row cut mid-name ("ACIDOSALUS OT. "). The
    cut row carries no price and is rejected in keep_row — a malformed
    row must not become a product."""
    text = SAMPLE.read_text(encoding="utf-8-sig")
    products = crawler.parse_csv(text, delimiter=";")
    assert len(products) == 34
    assert products[0].product == "A CERUMEN AMPULE 10 X 2 ML"
    assert products[0].product_id == "C012460"
    # The truncated row is the only rejected one; the last complete row
    # survives (nothing after it was silently dropped either).
    assert products[-1].product == "ACIDOSALUS GEL ZA INTIMNU NJEGU 200 ML"
    assert products[-1].product_id == "C008649"


def test_sample_preserves_prices_barcodes_and_anchors(crawler):
    text = SAMPLE.read_text(encoding="utf-8-sig")
    products = {p.product_id: p for p in crawler.parse_csv(text, delimiter=";")}
    # Row 1 of the capture: price 11.60, both barcode columns carry the
    # same valid EAN-13, bazna_cijena equals the price.
    first = products["C012460"]
    assert first.price == Decimal("11.60")
    assert first.barcode == "3518646172519"
    assert first.anchor_price == Decimal("11.60")
    # sifra strings are never read as numbers (leading zeros preserved).
    assert products["C008056"].product_id == "C008056"
    # A row whose bazna_cijena differs from the price keeps the published
    # anchor (ABOUND VREĆICE A 30: 70.16 vs 73.85) — the anchor is not a
    # copy of the price.
    abound = products["C003221"]
    assert abound.price == Decimal("70.16")
    assert abound.anchor_price == Decimal("73.85")


def test_sample_empty_bazna_cijena_stays_empty(crawler):
    """18 of the 34 parsed sample rows publish an empty bazna_cijena (trailing
    empty field). Those rows must yield anchor_price None — an empty
    field is never filled with an invented value."""
    text = SAMPLE.read_text(encoding="utf-8-sig")
    products = crawler.parse_csv(text, delimiter=";")
    empty_anchor = [p for p in products if p.anchor_price is None]
    # 18 of the 34 parsed rows publish an empty bazna_cijena (the
    # truncated row has none of its own and is rejected by keep_row).
    assert len(empty_anchor) == 18
    # ABENA SKINCARE KREMA 150 ML is one of them (barcode published,
    # anchor empty).
    skincare = next(p for p in products if p.product_id == "C006792")
    assert skincare.anchor_price is None
    assert skincare.anchor_price_date is None
    for p in products:
        # The chain publishes no anchor reference date and no availability
        # column: absence must not be read as "unavailable", and no date
        # is invented.
        assert p.anchor_price_date is None
        assert p.available is None


def test_sample_unit_price_column(crawler):
    """cijena_za_jedinicu_mjere is published on exactly two rows of the
    sample (the two ABENA items sold per litre); every other row leaves
    it empty and the base contract falls unit_price back to the retail
    price."""
    text = SAMPLE.read_text(encoding="utf-8-sig")
    products = {p.product_id: p for p in crawler.parse_csv(text, delimiter=";")}
    gel = products["C003056"]
    assert gel.price == Decimal("5.10")
    # 5.10 € / 0.25 litre = 20.40 €/litre, exactly as published.
    assert gel.unit_price == Decimal("20.40")
    assert gel.quantity == "0.25"
    assert gel.unit == "litra"
    skincare = products["C006792"]
    assert skincare.unit_price == Decimal("52.93")
    # Rows without a published unit price fall back to the retail price.
    assert products["C012460"].unit_price == Decimal("11.60")


def test_sample_rows_without_barcode_synthesize_chain_code(crawler):
    """28 of the 34 parsed rows publish neither barcode column; those get
    the synthesized krapina:<sifra> code (#416), never a blank or an
    invented barcode."""
    text = SAMPLE.read_text(encoding="utf-8-sig")
    products = crawler.parse_csv(text, delimiter=";")
    synthesized = [p for p in products if p.barcode.startswith("krapina:")]
    assert len(synthesized) == 28
    assert all(p.barcode == f"krapina:{p.product_id}" for p in synthesized)
    # The 6 rows that publish barcodes keep the published EAN as-is
    # (both barcode columns carry the same valid EAN-13 on those rows).
    with_ean = [p for p in products if not p.barcode.startswith("krapina:")]
    assert len(with_ean) == 6
    assert {p.barcode for p in with_ean} == {
        "3518646172519",
        "5703538226373",
        "5703538330094",
        "9088882442621",
        "3857500004543",
        "3859891468157",
    }


def test_sample_brand_column(crawler):
    text = SAMPLE.read_text(encoding="utf-8-sig")
    products = {p.product_id: p for p in crawler.parse_csv(text, delimiter=";")}
    # marka is published on exactly three rows ("GLS"); elsewhere it is
    # empty and stays empty.
    assert products["C014884"].brand == "GLS"
    assert products["C012460"].brand == ""


# --- schema-level guard rows (synthetic; the header is the real one) ------


def test_valid_ean_barkod_preferred_over_barkod(crawler):
    # Both barcode columns carry valid EAN-13s; the preference reads
    # ean_barkod. (Synthetic guard row, real header.)
    text = HEADER + "\n" + "X;0001028;;;;9.99;;;3859889425032;4006381333931;9.99\n"
    products = crawler.parse_csv(text, delimiter=";")
    assert products[0].barcode == "4006381333931"


def test_valid_barkod_used_when_ean_barkod_empty(crawler):
    text = HEADER + "\n" + "X;0001028;;;;9.99;;;3859889425032;;9.99\n"
    products = crawler.parse_csv(text, delimiter=";")
    assert products[0].barcode == "3859889425032"


def test_invalid_barkod_synthesizes_chain_code(crawler):
    # "12" is not a valid GTIN: the row must not export it.
    text = HEADER + "\n" + "X;0001028;;;;9.99;;;12;;9.99\n"
    products = crawler.parse_csv(text, delimiter=";")
    assert products[0].barcode == "krapina:0001028"


def test_zero_price_row_is_skipped(crawler, caplog):
    # Rows the chain publishes without a price (0.00) are not for sale.
    # keep_row rejects them BEFORE parsing: the rejection is logged, and
    # no row-level parse exception is raised for it.
    text = HEADER + "\n" + "X;0001028;;;;0.00;;;;;9.99\n"
    assert crawler.parse_csv(text, delimiter=";") == []
    assert "Failed to parse row" not in caplog.text


def test_missing_or_malformed_price_is_rejected_with_a_warning(crawler, caplog):
    # keep_row rejects a missing or malformed price BEFORE parsing (the
    # Talan pattern): the row never reaches the parser, and the rejection
    # is logged with the offending price value.
    text = HEADER + "\n" + "X;0001028;;;;9.99;;;;;9.99\n" + "Y;0001029;;;;abc;;;;9.99\n"
    products = crawler.parse_csv(text, delimiter=";")
    assert len(products) == 1
    assert products[0].product_id == "0001028"
    assert "'abc'" in caplog.text


def test_price_column_casing_change_does_not_drop_every_row(crawler):
    # keep_row sees the row BEFORE the base lowercases the keys; a header
    # change in casing must not silently reject every row (the Talan
    # pattern: the price column is looked up case-insensitively).
    text = (
        HEADER.replace("maloprodajna_cijena", "Maloprodajna_cijena")
        + "\n"
        + "X;0001028;;;;9.99;;;;;9.99\n"
    )
    products = crawler.parse_csv(text, delimiter=";")
    assert len(products) == 1
    assert products[0].price == Decimal("9.99")


def test_empty_sale_flag_stays_none_and_da_sets_special_price(crawler):
    # poseban_oblik_prodaje is empty on every sample row: on_special is
    # None (never read as "not on sale"). A synthetic "da" row arms the
    # sale semantics: the published price is stored as both regular and
    # special (Čakovec semantics #973/#37/#507).
    text = HEADER + "\n" + "X;0001028;;;;9.99;;;;;9.99\n"
    products = crawler.parse_csv(text, delimiter=";")
    assert products[0].special_price is None
    text = HEADER + "\n" + "X;0001028;;;;9.99;da;;;9.99\n"
    products = crawler.parse_csv(text, delimiter=";")
    assert products[0].special_price == Decimal("9.99")


# --- index discovery (never hardcode the dated sample) ---------------------


def test_get_index_page_selects_latest_file_per_store():
    crawler = KrapinaCrawler()
    entries = crawler.get_index_page(INDEX_HTML, datetime.date(2026, 12, 11))
    # One entry per store: the newest file published on or before the
    # wanted date. Future-dated, services, foreign-host, http, subdomain,
    # userinfo, port, traversal and non-price-list links are excluded.
    # Entries are ordered by store id.
    assert [(url, store_id, published) for url, store_id, published in entries] == [
        (
            "https://ljekarna-kzz.hr/cijene/"
            "29674792830_DESINIC_TABORGRADSKA-8_007_ROBA_001_20261211_1428.CSV",
            "DESINIC_TABORGRADSKA-8",
            datetime.date(2026, 12, 11),
        ),
        (
            "https://ljekarna-kzz.hr/cijene/"
            "29674792830_HUM-NA-SUTLI_HUM-NA-SUTLI-172-1-HUM-NA-SUTLI"
            "_004_ROBA_001_20261211_1428.CSV",
            "HUM-NA-SUTLI_HUM-NA-SUTLI-172-1-HUM-NA-SUTLI",
            datetime.date(2026, 12, 11),
        ),
        (
            "https://ljekarna-kzz.hr/cijene/"
            "29674792830_KRAPINA_MAGISTRATSKA-11-KRAPINA_002_ROBA_001_20261211_1428.CSV",
            "KRAPINA_MAGISTRATSKA-11-KRAPINA",
            datetime.date(2026, 12, 11),
        ),
        (
            "https://ljekarna-kzz.hr/cijene/"
            "29674792830_KRAPINSKE-TOPLICE_ANTUNA-MIHANOVICA-3D-49217-KRAPINSKE-TOPLICE"
            "_006_ROBA_001_20261211_1428.CSV",
            "KRAPINSKE-TOPLICE_ANTUNA-MIHANOVICA-3D-49217-KRAPINSKE-TOPLICE",
            datetime.date(2026, 12, 11),
        ),
        (
            "https://ljekarna-kzz.hr/cijene/"
            "29674792830_SV-KRIZ-ZACRETJE_TRG-DR-LEMBERGERA-1-SV-KRIZ-ZACRETJE"
            "_005_ROBA_001_20261211_1428.CSV",
            "SV-KRIZ-ZACRETJE_TRG-DR-LEMBERGERA-1-SV-KRIZ-ZACRETJE",
            datetime.date(2026, 12, 11),
        ),
        (
            "https://ljekarna-kzz.hr/cijene/"
            "29674792830_ZABOK_M-GUPCA-63-49210-ZABOK_001_ROBA_001_20261211_1428.CSV",
            "ZABOK_M-GUPCA-63-49210-ZABOK",
            datetime.date(2026, 12, 11),
        ),
    ]


def test_get_index_page_falls_back_to_older_file_for_earlier_date():
    crawler = KrapinaCrawler()
    entries = crawler.get_index_page(INDEX_HTML, datetime.date(2026, 12, 10))
    # The 20261211 files postdate the wanted date; only the Desinić store
    # has an archived file on or before 2026-12-10 (20261209).
    assert [(url, store_id, published) for url, store_id, published in entries] == [
        (OLDER_DESINIC_URL, "DESINIC_TABORGRADSKA-8", datetime.date(2026, 12, 9)),
    ]


def test_get_index_page_ignores_files_published_after_the_date():
    crawler = KrapinaCrawler()
    html = (
        "<html><body><ul>"
        '<li><a href="11111_X_001_ROBA_001_20261213_0800.CSV">Buduće</a></li>'
        "</ul></body></html>"
    )
    with pytest.raises(ValueError):
        crawler.get_index_page(html, datetime.date(2026, 12, 11))


def test_get_index_page_without_recognized_links_raises():
    crawler = KrapinaCrawler()
    with pytest.raises(ValueError):
        crawler.get_index_page(
            "<html><body><p>Naslovnica</p></body></html>",
            datetime.date(2026, 12, 11),
        )


def test_index_rejects_offhost_and_malformed_links():
    # Every rejected link below carries a DISTINCT store token, so each
    # one would add a seventh entry if its guard were absent: a foreign
    # host, plain HTTP, a subdomain (none verified in real data), userinfo,
    # and a non-default port. Only the valid on-host HTTPS link survives.
    crawler = KrapinaCrawler()
    html = (
        "<html><body><ul>"
        '<li><a href="https://other.example.org/77777_TUDI_001_ROBA_001_20261211_1200.CSV">Tuđi host</a></li>'
        '<li><a href="http://ljekarna-kzz.hr/66666_BEZ_VEZE_001_ROBA_001_20261211_1200.CSV">Bez veze</a></li>'
        '<li><a href="https://cdn.ljekarna-kzz.hr/55555_SUBDOMAIN_001_ROBA_001_20261211_1200.CSV">Poddomena</a></li>'
        '<li><a href="https://user@ljekarna-kzz.hr/44444_USERINFO_001_ROBA_001_20261211_1200.CSV">Userinfo</a></li>'
        '<li><a href="https://ljekarna-kzz.hr:8443/33333_PORT_001_ROBA_001_20261211_1200.CSV">Port 8443</a></li>'
        '<li><a href="11111_REAL_001_ROBA_001_20261211_1200.CSV">Real</a></li>'
        "</ul></body></html>"
    )
    entries = crawler.get_index_page(html, datetime.date(2026, 12, 11))
    assert [(url, store_id, published) for url, store_id, published in entries] == [
        (
            "https://ljekarna-kzz.hr/cijene/11111_REAL_001_ROBA_001_20261211_1200.CSV",
            "REAL",
            datetime.date(2026, 12, 11),
        ),
    ]


def test_path_traversal_links_are_rejected():
    # A traversal link resolves (via urljoin) to a valid, on-host
    # price-list name with a DISTINCT store token: if the traversal guard
    # were absent it would add a seventh store entry. With the guard, both
    # the raw and the percent-encoded traversal links are rejected and only
    # the real file remains.
    crawler = KrapinaCrawler()
    html = (
        "<html><body><ul>"
        '<li><a href="../99999_ESCAPED_001_ROBA_001_20261211_1200.CSV">Traversal</a></li>'
        '<li><a href="%2e%2e/88888_ESCAPED2_001_ROBA_001_20261211_1200.CSV">Encoded traversal</a></li>'
        '<li><a href="11111_REAL_001_ROBA_001_20261211_1200.CSV">Real</a></li>'
        "</ul></body></html>"
    )
    entries = crawler.get_index_page(html, datetime.date(2026, 12, 11))
    assert [(url, store_id, published) for url, store_id, published in entries] == [
        (
            "https://ljekarna-kzz.hr/cijene/11111_REAL_001_ROBA_001_20261211_1200.CSV",
            "REAL",
            datetime.date(2026, 12, 11),
        ),
    ]


def test_get_index_page_skips_links_with_invalid_dates():
    crawler = KrapinaCrawler()
    # The pattern matches any 8 digits, but not every 8-digit string is a
    # real calendar date (month 13): one bad link is skipped with a
    # warning; the valid file is still selected. If EVERY link is invalid,
    # the index still marks the chain incomplete (ValueError).
    html = (
        "<html><body><ul>"
        '<li><a href="11111_X_001_ROBA_001_20261340_0800.CSV">Month 13</a></li>'
        '<li><a href="22222_X_001_ROBA_001_20261211_0800.CSV">Good</a></li>'
        "</ul></body></html>"
    )
    entries = crawler.get_index_page(html, datetime.date(2026, 12, 11))
    assert [(url, store_id, published) for url, store_id, published in entries] == [
        (
            "https://ljekarna-kzz.hr/cijene/22222_X_001_ROBA_001_20261211_0800.CSV",
            "X",
            datetime.date(2026, 12, 11),
        ),
    ]
    with pytest.raises(ValueError):
        crawler.get_index_page(
            "<html><body><ul>"
            '<li><a href="11111_X_001_ROBA_001_20261340_0800.CSV">Month 13</a></li>'
            "</ul></body></html>",
            datetime.date(2026, 12, 11),
        )


# --- iter_stores (incomplete downloads; no fabricated coordinates) ---------


def test_iter_stores_yields_stores_with_provenance(monkeypatch):
    crawler = KrapinaCrawler()
    sample_text = SAMPLE.read_text(encoding="utf-8-sig")
    fetched = []

    def fake_fetch(url, **kwargs):
        fetched.append(url)
        if url.endswith("/cijene/"):
            return INDEX_HTML
        return sample_text

    monkeypatch.setattr(crawler, "fetch_text", fake_fetch)
    stores = list(crawler.iter_stores(datetime.date(2026, 12, 11)))

    # Six stores, ordered by store id; every product carries the
    # publication date and file of the file it came from (#581): the
    # 20261211 files, published 2026-12-11 — never the wanted date
    # guessed, never empty.
    assert [s.store_id for s in stores] == [
        "DESINIC_TABORGRADSKA-8",
        "HUM-NA-SUTLI_HUM-NA-SUTLI-172-1-HUM-NA-SUTLI",
        "KRAPINA_MAGISTRATSKA-11-KRAPINA",
        "KRAPINSKE-TOPLICE_ANTUNA-MIHANOVICA-3D-49217-KRAPINSKE-TOPLICE",
        "SV-KRIZ-ZACRETJE_TRG-DR-LEMBERGERA-1-SV-KRIZ-ZACRETJE",
        "ZABOK_M-GUPCA-63-49210-ZABOK",
    ]
    # The whole fetch_text is mocked (index + branch files); the robots
    # check inside it is replaced too — the robots tests below exercise
    # the gate through the real fetch_text (the Talan pattern).
    assert fetched == [
        KrapinaCrawler.INDEX_URL,
        "https://ljekarna-kzz.hr/cijene/"
        "29674792830_DESINIC_TABORGRADSKA-8_007_ROBA_001_20261211_1428.CSV",
        "https://ljekarna-kzz.hr/cijene/"
        "29674792830_HUM-NA-SUTLI_HUM-NA-SUTLI-172-1-HUM-NA-SUTLI"
        "_004_ROBA_001_20261211_1428.CSV",
        "https://ljekarna-kzz.hr/cijene/"
        "29674792830_KRAPINA_MAGISTRATSKA-11-KRAPINA_002_ROBA_001_20261211_1428.CSV",
        "https://ljekarna-kzz.hr/cijene/"
        "29674792830_KRAPINSKE-TOPLICE_ANTUNA-MIHANOVICA-3D-49217-KRAPINSKE-TOPLICE"
        "_006_ROBA_001_20261211_1428.CSV",
        "https://ljekarna-kzz.hr/cijene/"
        "29674792830_SV-KRIZ-ZACRETJE_TRG-DR-LEMBERGERA-1-SV-KRIZ-ZACRETJE"
        "_005_ROBA_001_20261211_1428.CSV",
        "https://ljekarna-kzz.hr/cijene/"
        "29674792830_ZABOK_M-GUPCA-63-49210-ZABOK_001_ROBA_001_20261211_1428.CSV",
    ]
    for store in stores:
        assert store.chain == "krapina"
        assert store.store_type == "pharmacy"
        assert len(store.items) == 34
        assert all(p.published_date == datetime.date(2026, 12, 11) for p in store.items)
        assert all(p.source_file and p.source_url for p in store.items)
        # The file name carries no pharmacy name and the census carries
        # no coordinates for this chain yet (#464 defers geocoding and
        # the staging load): coordinates stay None — never fabricated
        # (issue #93).
        assert store.lat is None
        assert store.lon is None


def _mock_robots(crawler, monkeypatch):
    """Mock the robots.txt fetch (it goes through the HTTP client
    directly, the Talan pattern) to allow everything."""

    def fake_get(url, **kwargs):
        return httpx.Response(200, request=httpx.Request("GET", url), text=ROBOTS_ALLOW)

    monkeypatch.setattr(crawler.client, "get", fake_get)


def test_failed_branch_download_marks_chain_incomplete(monkeypatch):
    crawler = KrapinaCrawler()
    _mock_robots(crawler, monkeypatch)

    def fake_fetch(url, **kwargs):
        if url.endswith("/cijene/"):
            return INDEX_HTML
        raise httpx.ConnectError("branch file gone")

    monkeypatch.setattr(crawler, "fetch_text", fake_fetch)
    with pytest.raises(CrawlerBlocked):
        list(crawler.iter_stores(datetime.date(2026, 12, 11)))
    assert crawler.blocked


def test_malformed_branch_file_marks_chain_incomplete(monkeypatch):
    crawler = KrapinaCrawler()
    _mock_robots(crawler, monkeypatch)

    def fake_fetch(url, **kwargs):
        if url.endswith("/cijene/"):
            return INDEX_HTML
        return "not,the,published,schema\n1;2;3\n"

    monkeypatch.setattr(crawler, "fetch_text", fake_fetch)
    with pytest.raises(CrawlerBlocked):
        list(crawler.iter_stores(datetime.date(2026, 12, 11)))
    assert crawler.blocked


def test_index_without_goods_lists_marks_chain_incomplete(monkeypatch):
    crawler = KrapinaCrawler()
    _mock_robots(crawler, monkeypatch)
    monkeypatch.setattr(
        crawler,
        "fetch_text",
        lambda url, **kwargs: "<html><body><p>Naslovnica</p></body></html>",
    )
    with pytest.raises(CrawlerBlocked):
        list(crawler.iter_stores(datetime.date(2026, 12, 11)))
    assert crawler.blocked


# --- robots.txt (RFC 9309 posture, fail closed) ----------------------------


def resp(status, body=""):
    request = httpx.Request("GET", ROBOTS_URL)
    return httpx.Response(status, request=request, text=body)


def robots_client(crawler, responses):
    """Point the crawler's HTTP client at canned responses per URL."""
    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(
        crawler.client,
        "get",
        lambda url, **kw: responses.get(url, resp(200, "<html>ok</html>")),
    )
    return monkeypatch


def test_robots_disallow_blocks_the_fetch():
    crawler = KrapinaCrawler()
    mp = robots_client(crawler, {ROBOTS_URL: resp(200, "User-agent: *\nDisallow: /")})
    try:
        with pytest.raises(CrawlerBlocked, match="robots"):
            crawler.fetch_text(KrapinaCrawler.INDEX_URL)
    finally:
        mp.undo()


def test_robots_404_allows_everything():
    # RFC 9309: a 404 robots.txt means "no rules" — allow all.
    crawler = KrapinaCrawler()
    mp = robots_client(crawler, {ROBOTS_URL: resp(404)})
    try:
        assert (
            crawler.fetch_text("https://ljekarna-kzz.hr/cijene/x.csv")
            == "<html>ok</html>"
        )
    finally:
        mp.undo()


def test_robots_500_fails_closed():
    crawler = KrapinaCrawler()
    mp = robots_client(crawler, {ROBOTS_URL: resp(500)})
    try:
        with pytest.raises(CrawlerBlocked, match="robots"):
            crawler.fetch_text("https://ljekarna-kzz.hr/cijene/x.csv")
    finally:
        mp.undo()


def test_robots_429_fails_closed():
    crawler = KrapinaCrawler()
    mp = robots_client(crawler, {ROBOTS_URL: resp(429)})
    try:
        with pytest.raises(CrawlerBlocked, match="robots"):
            crawler.fetch_text("https://ljekarna-kzz.hr/cijene/x.csv")
    finally:
        mp.undo()


def test_robots_403_fails_closed():
    # The base reads a 403 as a ban (BLOCKED_STATUS): fail closed rather
    # than the locator's looser allow-all for a site that refuses robots.
    crawler = KrapinaCrawler()

    def fake_get(url, **kw):
        if url.endswith("/robots.txt"):
            raise httpx.HTTPStatusError(
                "403", request=httpx.Request("GET", url), response=resp(403)
            )
        return resp(200, "<html>ok</html>")

    mp = pytest.MonkeyPatch()
    mp.setattr(crawler.client, "get", fake_get)
    # The robots fetch goes through the base retry machinery: a 403 there
    # is lifted to CrawlerBlocked by the base block rule before the URL
    # below is ever fetched.
    mp.setattr(
        crawler,
        "_with_retry",
        lambda url, send, attempts=None: (
            send() if not url.endswith("/robots.txt") else _raise_403(url)
        ),
    )
    try:
        with pytest.raises(CrawlerBlocked):
            crawler.fetch_text("https://ljekarna-kzz.hr/cijene/x.csv")
    finally:
        mp.undo()


def _raise_403(url):
    err = httpx.HTTPStatusError(
        "403", request=httpx.Request("GET", url), response=resp(403)
    )
    raise err


def test_robots_network_error_fails_closed():
    crawler = KrapinaCrawler()
    mp = pytest.MonkeyPatch()

    def boom(url, send, attempts=None):
        if url.endswith("/robots.txt"):
            raise httpx.ConnectError("down")
        return send()

    mp.setattr(crawler, "_with_retry", boom)
    mp.setattr(crawler.client, "get", lambda url, **kw: resp(200, "<html>ok</html>"))
    try:
        with pytest.raises(CrawlerBlocked, match="robots"):
            crawler.fetch_text("https://ljekarna-kzz.hr/cijene/x.csv")
    finally:
        mp.undo()


def test_robots_is_fetched_once_per_host():
    crawler = KrapinaCrawler()
    calls = []

    def fake_get(url, **kw):
        calls.append(url)
        if url.endswith("/robots.txt"):
            return resp(200, ROBOTS_ALLOW)
        return resp(200, "<html>ok</html>")

    mp = pytest.MonkeyPatch()
    mp.setattr(crawler.client, "get", fake_get)
    try:
        crawler.fetch_text("https://ljekarna-kzz.hr/a.csv")
        crawler.fetch_text("https://ljekarna-kzz.hr/b.csv")
    finally:
        mp.undo()
    assert calls.count(ROBOTS_URL) == 1


# --- registration ------------------------------------------------------------


def test_registered_in_crawlers():
    assert CRAWLERS.get("krapina") is KrapinaCrawler


def test_display_name_and_category():
    assert CHAIN_DISPLAY_NAMES["krapina"] == "Ljekarna Krapinsko-zagorske županije"
    assert CHAIN_CATEGORIES["krapina"] == "pharmacy"


def test_daily_expected_entry_exists():
    # Every registered chain needs an EXPECTED entry (daily.py refuses to
    # run without one). The counts are measured full-chain counts until
    # the first production run re-baselines them (#23, #643 pattern);
    # the floors below hold for any correct run of the chain.
    stores, products, prices = EXPECTED["krapina"]
    assert stores >= 1
    assert products >= 34
    assert prices >= 34
