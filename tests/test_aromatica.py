"""Tests for the Ljekarne Sv. Kuzma i Damjan adapter (issue #451).

Parser tests run against the REAL published rows recorded in the
2026-12-11 pharmacy census (~/Research/jobs/2026-12-06-cjena-hr/
pharmacies-20261211/verify/samples/aromatica.hr.txt), which is a 2 KB
range fetch of the chain's price-list file
``webshop_Samoborska cesta 145 10000 Zagreb_001_38_11.12.2026_00:05.csv``
downloaded from https://www.aromatica.hr/objava-cjenika/. The two "#"
provenance lines the census tool prepended are not part of the CSV and
are stripped in evidence/aromatica/sample.csv; the header and the first
three data rows are kept byte-for-byte, including the UTF-8 BOM and the
CRLF line endings the published file carries (re-verified against the
live file 2026-12-12: BOM yes, CRLF yes, comma decimal prices).

Fixture rows are never invented: every price, product id, availability
flag and date asserted below is an immutable copy of a row in that
capture. Empty fields (barkod, marka, cijena_jedinice_mjere,
naziv_posebnog_oblika) stay empty — no value is invented for them.

The live site is reachable (probed once 2026-12-12 with a descriptive
UA): the index page https://www.aromatica.hr/objava-cjenika/ publishes
one dated CSV link per day (30 at probe time), all named
``webshop_Samoborska cesta 145 10000 Zagreb_001_<NN>_<DD.MM.YYYY>_<HH:MM>.csv``
and served from the site root as
``https://www.aromatica.hr/?sidrena_cijena_arhiva_name=<file-name>``.
Tests still run offline — the network paths are mocked at the adapter's
fetch_text boundary, following tests/test_krapina.py and
tests/test_lepes.py; no test touches the network. Synthetic edge-case
links/rows (clearly marked below) exist only to pin the guards; they
are schema-level scaffolding, not published data.
"""

import datetime
from decimal import Decimal
from pathlib import Path
from urllib.parse import quote_plus

import httpx
import pytest

from crawler.crawl import CRAWLERS
from crawler.cli.daily import EXPECTED
from crawler.store.aromatica import AromaticaCrawler
from crawler.store.base import CrawlerBlocked
from service.chain_categories import CHAIN_CATEGORIES
from service.chain_names import CHAIN_DISPLAY_NAMES

SAMPLE = Path(__file__).resolve().parents[1] / "evidence" / "aromatica" / "sample.csv"

# The real published file names, from the live index probe of 2026-12-12
# (one per day, newest first). The link URL is the site root with the
# file name percent-encoded in the sidrena_cijena_arhiva_name query
# parameter, exactly as the index page publishes it.
REAL_FILE_39 = "webshop_Samoborska cesta 145 10000 Zagreb_001_39_12.12.2026_00:05.csv"
REAL_FILE_38 = "webshop_Samoborska cesta 145 10000 Zagreb_001_38_11.12.2026_00:05.csv"
REAL_FILE_37 = "webshop_Samoborska cesta 145 10000 Zagreb_001_37_10.12.2026_00:05.csv"


def real_url(file_name: str) -> str:
    """The link URL the index page publishes for a file name (percent-
    encoded query parameter, spaces as %20)."""
    return "https://www.aromatica.hr/?sidrena_cijena_arhiva_name=" + quote_plus(
        file_name
    )


REAL_URL_39 = real_url(REAL_FILE_39)
REAL_URL_38 = real_url(REAL_FILE_38)
REAL_URL_37 = real_url(REAL_FILE_37)

# The exact header the chain publishes (measured byte-for-byte on the
# census capture and the live file).
HEADER = (
    "id;vrsta;naziv;sku;marka;url;jedinica_mjere;cijena_jedinice_mjere;"
    "maloprodajna_cijena;naziv_posebnog_oblika;sidrena_cijena;"
    "sidrena_datum;barkod;dostupnost"
)

# A mock index page carrying the real link names plus the edge cases the
# guards must reject: a duplicate link (deduplicated), a future-dated
# file (skipped), a non-CSV query value, a link to another page, a
# foreign host, and a path traversal inside the query value. All
# synthetic links are scaffolding, not published data.
INDEX_HTML = (
    '<!DOCTYPE html>\n<html><body><ol class="sidrena-arhiva">'
    f'<li><a href="{REAL_URL_39}">{REAL_FILE_39}</a></li>'
    f'<li><a href="{REAL_URL_38}">{REAL_FILE_38}</a></li>'
    f'<li><a href="{REAL_URL_37}">{REAL_FILE_37}</a></li>'
    f'<li><a href="{REAL_URL_38}">{REAL_FILE_38}</a></li>'
    '<li><a href="https://www.aromatica.hr/?sidrena_cijena_arhiva_name='
    'napomena.pdf">Napomena</a></li>'
    '<li><a href="https://www.aromatica.hr/?page=2">Druga stranica</a></li>'
    '<li><a href="https://other.example.org/?sidrena_cijena_arhiva_name='
    'webshop_Okretno%20Putnicka%201%2010000%20Zagreb_002_99_11.12.2026_00:05.csv">'
    "Tuđi host</a></li>"
    '<li><a href="https://www.aromatica.hr/?sidrena_cijena_arhiva_name='
    '../webshop_Izmac%2010000%20Zagreb_002_98_11.12.2026_00:05.csv">'
    "Traversal</a></li>"
    "</ol></body></html>"
)

# robots.txt content that allows everything (no Disallow line).
ROBOTS_ALLOW = "User-agent: *\n"

ROBOTS_URL = "https://www.aromatica.hr/robots.txt"


@pytest.fixture(scope="module")
def crawler():
    """A crawler for the pure parser tests; no network involved."""
    return AromaticaCrawler()


def test_chain_and_index_url():
    assert AromaticaCrawler.CHAIN == "aromatica"
    assert AromaticaCrawler.BASE_URL == "https://www.aromatica.hr"
    # Files are discovered through the objava-cjenika index page, never
    # through the hardcoded dated sample (the issue's acceptance).
    assert AromaticaCrawler.INDEX_URL == "https://www.aromatica.hr/objava-cjenika/"


def test_politeness_and_invalid_gtin_handling():
    # The ticket asks for at least one second between requests; the
    # sibling pharmacy chains use 2.0.
    assert AromaticaCrawler.REQUEST_DELAY >= 1.0
    # barkod is published empty on every measured row; when it carries
    # no valid GTIN the row synthesizes through the #416 mechanism.
    assert AromaticaCrawler.USE_CHAIN_ID_FOR_INVALID_GTIN is True
    # A descriptive UA is required for the polite-crawl constraint.
    assert AromaticaCrawler.USER_AGENT


# --- the real census sample (the ticket's red-first test) ------------------


def test_real_csv_prices_availability_and_anchor(crawler):
    """The ticket's three rows, parsed with delimiter ";", in source
    order, with the exact values the ticket specifies: Decimal prices,
    availability from dostupnost, the sidrena_cijena anchor with its
    per-row reference date, no special sale name, and the synthesized
    chain barcode."""
    text = SAMPLE.read_text(encoding="utf-8-sig")
    products = crawler.parse_csv(text, delimiter=";")
    assert len(products) == 3
    # Source order is preserved.
    assert [p.product_id for p in products] == ["1659", "556", "873"]

    first, second, third = products
    assert first.price == Decimal("10.90")
    assert first.unit_price == Decimal("10.90")
    assert first.anchor_price == Decimal("10.90")
    assert first.available is True
    assert second.price == Decimal("9.80")
    assert second.unit_price == Decimal("9.80")
    assert second.anchor_price == Decimal("9.80")
    assert second.available is False
    # The third row publishes an anchor DIFFERENT from the price
    # (9.60 vs 9.80): the anchor is not a copy of the price.
    assert third.price == Decimal("9.80")
    assert third.unit_price == Decimal("9.80")
    assert third.anchor_price == Decimal("9.60")
    assert third.available is True

    # The anchor reference date comes from sidrena_datum ("2.5.2025."),
    # normalized to ISO; no header date is invented.
    for p in products:
        assert p.anchor_price_date == "2025-05-02"
    # The chain publishes no special sale name on these rows.
    for p in products:
        assert p.special_sale_type is None
    # The first barcode is the synthesized chain code (#416): barkod is
    # published empty on every measured row.
    assert first.barcode == "aromatica:1659"
    assert first.product == "Šampon sa sumporom - 260 ml (PET)"


def test_sample_file_is_the_verbatim_ticket_fixture():
    """The fixture keeps the ticket's BOM-prefixed header and the first
    three complete rows unchanged (byte-for-byte, CRLF endings)."""
    raw = SAMPLE.read_bytes()
    assert raw[:3] == b"\xef\xbb\xbf"  # UTF-8 BOM
    text = raw.decode("utf-8-sig")
    lines = text.splitlines()
    assert lines[0] == HEADER
    assert lines[1].startswith("3425;proizvod;Šampon sa sumporom - 260 ml (PET);1659;")
    assert lines[1].endswith(";10,90;;10,90;2.5.2025.;;dostupno")
    assert lines[2].startswith(
        "3439;proizvod;Šampon za jačanje i rast - 250 ml (staklo);556;"
    )
    assert lines[2].endswith(";9,80;;9,80;2.5.2025.;;nedostupno")
    assert lines[3].startswith(
        "3440;proizvod;Šampon za jačanje i rast - 260 ml (PET);873;"
    )
    assert lines[3].endswith(";9,80;;9,60;2.5.2025.;;dostupno")
    assert len(lines) == 4


def test_sample_empty_fields_stay_empty(crawler):
    """barkod, marka, cijena_jedinice_mjere and naziv_posebnog_oblika
    are published empty on every sample row; the parser must not invent
    values for them."""
    text = SAMPLE.read_text(encoding="utf-8-sig")
    products = crawler.parse_csv(text, delimiter=";")
    for p in products:
        assert p.brand == ""
        assert p.unit == ""
        assert p.quantity == ""
        assert p.special_sale_type is None
        # unit_price falls back to the retail price (base contract).
        assert p.unit_price == p.price


# --- schema-level guard rows (synthetic; the header is the real one) ------


def test_valid_gtin_barkod_is_preserved(crawler):
    # A barkod carrying a valid GTIN is exported as-is; only invalid or
    # empty ones synthesize (the #416 mechanism). (Synthetic guard row,
    # real header.)
    row = ";".join(
        [
            "1",
            "proizvod",
            "X",
            "9001",
            "",
            "",
            "",
            "",
            "9,90",
            "",
            "9,90",
            "2.5.2025.",
            "3859889425032",
            "dostupno",
        ]
    )
    products = crawler.parse_csv(HEADER + "\n" + row, delimiter=";")
    assert products[0].barcode == "3859889425032"


def test_invalid_gtin_barkod_synthesizes_chain_code(crawler):
    # "12" is not a valid GTIN: the row must not export it.
    row = ";".join(
        [
            "1",
            "proizvod",
            "X",
            "9002",
            "",
            "",
            "",
            "",
            "9,90",
            "",
            "9,90",
            "2.5.2025.",
            "12",
            "dostupno",
        ]
    )
    products = crawler.parse_csv(HEADER + "\n" + row, delimiter=";")
    assert products[0].barcode == "aromatica:9002"


def test_zero_price_row_is_skipped(crawler, caplog):
    # Rows the chain publishes without a price (0,00) are not for sale.
    # keep_row rejects them BEFORE parsing: the rejection is logged, and
    # no row-level parse exception is raised for it.
    row = ";".join(
        [
            "1",
            "proizvod",
            "X",
            "9003",
            "",
            "",
            "",
            "",
            "0,00",
            "",
            "0,00",
            "2.5.2025.",
            "",
            "dostupno",
        ]
    )
    assert crawler.parse_csv(HEADER + "\n" + row, delimiter=";") == []
    assert "Failed to parse row" not in caplog.text


def test_missing_or_malformed_price_is_rejected_with_a_warning(crawler, caplog):
    # keep_row rejects a missing or malformed price BEFORE parsing (the
    # Talan pattern): the row never reaches the parser, and the rejection
    # is logged with the offending price value.
    bad = ";".join(
        [
            "1",
            "proizvod",
            "X",
            "9004",
            "",
            "",
            "",
            "",
            "abc",
            "",
            "9,90",
            "2.5.2025.",
            "",
            "dostupno",
        ]
    )
    good = ";".join(
        [
            "2",
            "proizvod",
            "Y",
            "9005",
            "",
            "",
            "",
            "",
            "9,90",
            "",
            "9,90",
            "2.5.2025.",
            "",
            "dostupno",
        ]
    )
    products = crawler.parse_csv(HEADER + "\n" + bad + "\n" + good, delimiter=";")
    assert len(products) == 1
    assert products[0].product_id == "9005"
    assert "'abc'" in caplog.text


def test_missing_required_header_abandons_the_file(crawler):
    # A file without the required columns is a format break: the whole
    # file is abandoned (ValueError), never parsed as one column.
    with pytest.raises(ValueError):
        crawler.parse_csv(
            "id;naziv\n1;Šampon sa sumporom - 260 ml (PET)\n", delimiter=";"
        )


def test_price_column_casing_change_does_not_drop_every_row(crawler):
    # keep_row sees the row BEFORE the base lowercases the keys; a header
    # change in casing must not silently reject every row (the Talan
    # pattern: the price column is looked up case-insensitively).
    row = ";".join(
        [
            "1",
            "proizvod",
            "X",
            "9006",
            "",
            "",
            "",
            "",
            "9,90",
            "",
            "9,90",
            "2.5.2025.",
            "",
            "dostupno",
        ]
    )
    products = crawler.parse_csv(
        HEADER.replace("maloprodajna_cijena", "Maloprodajna_cijena") + "\n" + row,
        delimiter=";",
    )
    assert len(products) == 1
    assert products[0].price == Decimal("9.90")


def test_unknown_availability_value_is_none_not_unavailable(crawler):
    # An unrecognized dostupnost token yields None (absence must not be
    # read as "unavailable"); the known tokens map exactly.
    for token, expected in (
        ("dostupno", True),
        ("nedostupno", False),
        ("nešto treće", None),
    ):
        row = ";".join(
            [
                "1",
                "proizvod",
                "X",
                "9007",
                "",
                "",
                "",
                "",
                "9,90",
                "",
                "9,90",
                "2.5.2025.",
                "",
                token,
            ]
        )
        products = crawler.parse_csv(HEADER + "\n" + row, delimiter=";")
        assert products[0].available is expected


# --- index discovery (never hardcode the dated sample) ---------------------


def test_get_index_page_selects_newest_file_on_or_before_date():
    crawler = AromaticaCrawler()
    entries = crawler.get_index_page(INDEX_HTML, datetime.date(2026, 12, 11))
    # One entry: the newest file published on or before the wanted date
    # (the 12.12.2026 file postdates it). The duplicate link is
    # deduplicated; the non-CSV, foreign-host and traversal links are
    # rejected.
    assert [(url, store_id, published) for url, store_id, published in entries] == [
        (
            REAL_URL_38,
            "webshop_Samoborska cesta 145 10000 Zagreb",
            datetime.date(2026, 12, 11),
        ),
    ]


def test_get_index_page_selects_file_for_wanted_date():
    crawler = AromaticaCrawler()
    entries = crawler.get_index_page(INDEX_HTML, datetime.date(2026, 12, 12))
    assert [(url, store_id, published) for url, store_id, published in entries] == [
        (
            REAL_URL_39,
            "webshop_Samoborska cesta 145 10000 Zagreb",
            datetime.date(2026, 12, 12),
        ),
    ]


def test_get_index_page_falls_back_to_older_file_for_earlier_date():
    crawler = AromaticaCrawler()
    entries = crawler.get_index_page(INDEX_HTML, datetime.date(2026, 12, 10))
    # The 11.12.2026 and 12.12.2026 files postdate the wanted date; only
    # the 10.12.2026 file is on or before it.
    assert [(url, store_id, published) for url, store_id, published in entries] == [
        (
            REAL_URL_37,
            "webshop_Samoborska cesta 145 10000 Zagreb",
            datetime.date(2026, 12, 10),
        ),
    ]


def test_get_index_page_ignores_files_published_after_the_date():
    crawler = AromaticaCrawler()
    html = (
        "<html><body><ol>"
        f'<li><a href="{REAL_URL_39}">Buduće</a></li>'
        "</ol></body></html>"
    )
    with pytest.raises(ValueError):
        crawler.get_index_page(html, datetime.date(2026, 12, 11))


def test_get_index_page_without_recognized_links_raises():
    crawler = AromaticaCrawler()
    with pytest.raises(ValueError):
        crawler.get_index_page(
            "<html><body><p>Naslovnica</p></body></html>",
            datetime.date(2026, 12, 11),
        )


def test_index_rejects_foreign_host_links():
    # A link on a foreign host carries a DISTINCT file name: if the host
    # guard were absent it would add a second store entry. Only the
    # valid on-host link survives.
    crawler = AromaticaCrawler()
    html = (
        "<html><body><ol>"
        '<li><a href="https://other.example.org/?sidrena_cijena_arhiva_name='
        'webshop_Tuđi%20Put%201%2010000%20Zagreb_002_99_11.12.2026_00:05.csv">'
        "Tuđi host</a></li>"
        f'<li><a href="{REAL_URL_38}">Real</a></li>'
        "</ol></body></html>"
    )
    entries = crawler.get_index_page(html, datetime.date(2026, 12, 11))
    assert [(url, store_id, published) for url, store_id, published in entries] == [
        (
            REAL_URL_38,
            "webshop_Samoborska cesta 145 10000 Zagreb",
            datetime.date(2026, 12, 11),
        ),
    ]


def test_path_traversal_links_are_rejected():
    # A traversal inside the query value is rejected before any
    # resolution can normalize it away (fail closed).
    crawler = AromaticaCrawler()
    html = (
        "<html><body><ol>"
        '<li><a href="https://www.aromatica.hr/?sidrena_cijena_arhiva_name='
        '../webshop_Izmac%2010000%20Zagreb_002_98_11.12.2026_00:05.csv">'
        "Traversal</a></li>"
        f'<li><a href="{REAL_URL_38}">Real</a></li>'
        "</ol></body></html>"
    )
    entries = crawler.get_index_page(html, datetime.date(2026, 12, 11))
    assert [(url, store_id, published) for url, store_id, published in entries] == [
        (
            REAL_URL_38,
            "webshop_Samoborska cesta 145 10000 Zagreb",
            datetime.date(2026, 12, 11),
        ),
    ]


def test_query_file_name_is_percent_decoded():
    # The published links percent-encode the file name (spaces as %20);
    # a link carrying "+" for spaces must decode to the same file name.
    crawler = AromaticaCrawler()
    plus_url = (
        "https://www.aromatica.hr/?sidrena_cijena_arhiva_name="
        "webshop_Samoborska+cesta+145+10000+Zagreb_002_97_11.12.2026_00:05.csv"
    )
    html = f'<html><body><ol><li><a href="{plus_url}">Plus</a></li></ol></body></html>'
    entries = crawler.get_index_page(html, datetime.date(2026, 12, 11))
    assert [(url, store_id, published) for url, store_id, published in entries] == [
        (
            plus_url,
            "webshop_Samoborska cesta 145 10000 Zagreb",
            datetime.date(2026, 12, 11),
        ),
    ]


def test_get_index_page_skips_links_with_invalid_dates():
    crawler = AromaticaCrawler()
    # The pattern matches any DD.MM.YYYY digits, but not every such
    # string is a real calendar date (month 13): one bad link is skipped
    # with a warning; the valid file is still selected. If EVERY link is
    # invalid, the index still marks the chain incomplete (ValueError).
    html = (
        "<html><body><ol>"
        '<li><a href="https://www.aromatica.hr/?sidrena_cijena_arhiva_name='
        'webshop_Loša%2010000%20Zagreb_002_96_32.13.2026_00:05.csv">'
        "Month 13</a></li>"
        f'<li><a href="{REAL_URL_38}">Good</a></li>'
        "</ol></body></html>"
    )
    entries = crawler.get_index_page(html, datetime.date(2026, 12, 11))
    assert [(url, store_id, published) for url, store_id, published in entries] == [
        (
            REAL_URL_38,
            "webshop_Samoborska cesta 145 10000 Zagreb",
            datetime.date(2026, 12, 11),
        ),
    ]
    with pytest.raises(ValueError):
        crawler.get_index_page(
            "<html><body><ol>"
            '<li><a href="https://www.aromatica.hr/?sidrena_cijena_arhiva_name='
            'webshop_Loša%2010000%20Zagreb_002_96_32.13.2026_00:05.csv">'
            "Month 13</a></li>"
            "</ol></body></html>",
            datetime.date(2026, 12, 11),
        )


# --- iter_stores (webshop coverage; no fabricated coordinates) -------------


def test_iter_stores_yields_webshop_store_with_provenance(monkeypatch):
    crawler = AromaticaCrawler()
    sample_text = SAMPLE.read_text(encoding="utf-8-sig")
    fetched = []

    def fake_fetch(url, **kwargs):
        fetched.append(url)
        if url == AromaticaCrawler.INDEX_URL:
            return INDEX_HTML
        return sample_text

    monkeypatch.setattr(crawler, "fetch_text", fake_fetch)
    stores = list(crawler.iter_stores(datetime.date(2026, 12, 11)))

    # One store: the chain's only published price list is the webshop
    # file. The store is marked as webshop coverage (NOT a fabricated
    # physical branch — the parent decision of 2026-12-12); the Samoborska
    # cesta address in the file name is the webshop's registered address,
    # not a census-confirmed pharmacy.
    assert len(stores) == 1
    store = stores[0]
    assert store.chain == "aromatica"
    assert store.store_type == "webshop"
    assert store.name == "Ljekarne Sv. Kuzma i Damjan"
    assert store.store_id == "webshop_Samoborska cesta 145 10000 Zagreb"
    # Luna FIX (PR #501): the registered address in the published file
    # name ("Samoborska cesta 145 10000 Zagreb") populates the location;
    # store_type stays "webshop" so the store is never presented as a
    # physical pharmacy, and no coordinate is invented (#93).
    assert store.city == "Zagreb"
    assert store.street_address == "Samoborska cesta 145"
    assert store.zipcode == "10000"
    assert store.lat is None
    assert store.lon is None
    assert len(store.items) == 3
    # Per-price provenance (#581): the file name carries the publication
    # date; recorded as-is, never the wanted date guessed.
    for p in store.items:
        assert p.published_date == datetime.date(2026, 12, 11)
        assert p.source_file == REAL_FILE_38
        assert p.source_url == REAL_URL_38
    # The whole fetch_text is mocked (index + file); the robots check
    # inside it is replaced too — the robots tests below exercise the
    # gate through the real fetch_text (the Talan pattern).
    assert fetched == [AromaticaCrawler.INDEX_URL, REAL_URL_38]


def test_webshop_store_location_is_populated_from_the_file_name(monkeypatch):
    """Luna FIX (PR #501): the webshop store's location is populated
    from the registered address carried in the published file name —
    ``webshop_Samoborska cesta 145 10000 Zagreb_001_38_11.12.2026_00:05.csv``
    (repo data: the REAL_FILE_38 constant above, the only file the live
    index publishes) — and ``store_type`` stays ``"webshop"`` so the
    store is never presented as a physical pharmacy. The expected values
    are the file name's own (never invented); no coordinate is invented
    (#93: lat/lon stay None, geocoding deferred to #464). RED-FIRST:
    every location assertion fails if the fix is reverted (the location
    would be empty)."""
    crawler = AromaticaCrawler()
    sample_text = SAMPLE.read_text(encoding="utf-8-sig")

    def fake_fetch(url, **kwargs):
        if url == AromaticaCrawler.INDEX_URL:
            return INDEX_HTML
        return sample_text

    monkeypatch.setattr(crawler, "fetch_text", fake_fetch)
    stores = list(crawler.iter_stores(datetime.date(2026, 12, 11)))
    assert len(stores) == 1
    store = stores[0]
    # Non-empty, exact values from the published file name.
    assert store.street_address == "Samoborska cesta 145"
    assert store.city == "Zagreb"
    assert store.zipcode == "10000"
    # Still webshop coverage, never a physical pharmacy.
    assert store.store_type == "webshop"
    # No coordinate is invented (#93).
    assert store.lat is None
    assert store.lon is None


def test_registered_address_parses_only_the_published_shape(crawler):
    """The address parser reads the published shape AS PUBLISHED and
    keeps the location empty (never guessed) for anything else (#93).

    The real token is the published file name's branch token (repo data);
    the remaining tokens are synthetic guards (marked below), pinning
    the empty fallback."""
    # The real published branch token (REAL_FILE_38's own).
    assert crawler._registered_address("webshop_Samoborska cesta 145 10000 Zagreb") == (
        "Samoborska cesta 145",
        "10000",
        "Zagreb",
    )
    # Synthetic guard tokens: no postal code / no digits at all → the
    # location stays empty rather than guessed.
    assert crawler._registered_address("webshop_Bezdazno 3") == ("", "", "")
    assert crawler._registered_address("webshop_Naslovnica") == ("", "", "")
    # Synthetic guard: the no-house-number shape (the published shape
    # always carries one, but the parser must not demand it).
    assert crawler._registered_address("webshop_Izmac 10000 Zagreb") == (
        "Izmac",
        "10000",
        "Zagreb",
    )


def _mock_robots(crawler, monkeypatch):
    """Mock the robots.txt fetch (it goes through the HTTP client
    directly, the Talan pattern) to allow everything."""

    def fake_get(url, **kwargs):
        return httpx.Response(200, request=httpx.Request("GET", url), text=ROBOTS_ALLOW)

    monkeypatch.setattr(crawler.client, "get", fake_get)


def test_failed_file_download_marks_chain_incomplete(monkeypatch):
    crawler = AromaticaCrawler()
    _mock_robots(crawler, monkeypatch)

    def fake_fetch(url, **kwargs):
        if url == AromaticaCrawler.INDEX_URL:
            return INDEX_HTML
        raise httpx.ConnectError("file gone")

    monkeypatch.setattr(crawler, "fetch_text", fake_fetch)
    with pytest.raises(CrawlerBlocked):
        list(crawler.iter_stores(datetime.date(2026, 12, 11)))
    assert crawler.blocked


def test_malformed_file_marks_chain_incomplete(monkeypatch):
    crawler = AromaticaCrawler()
    _mock_robots(crawler, monkeypatch)

    def fake_fetch(url, **kwargs):
        if url == AromaticaCrawler.INDEX_URL:
            return INDEX_HTML
        return "not,the,published,schema\n1;2;3\n"

    monkeypatch.setattr(crawler, "fetch_text", fake_fetch)
    with pytest.raises(CrawlerBlocked):
        list(crawler.iter_stores(datetime.date(2026, 12, 11)))
    assert crawler.blocked


def test_index_without_price_lists_marks_chain_incomplete(monkeypatch):
    crawler = AromaticaCrawler()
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
    crawler = AromaticaCrawler()
    mp = robots_client(crawler, {ROBOTS_URL: resp(200, "User-agent: *\nDisallow: /")})
    try:
        with pytest.raises(CrawlerBlocked, match="robots"):
            crawler.fetch_text(AromaticaCrawler.INDEX_URL)
    finally:
        mp.undo()


def test_robots_404_allows_everything():
    # RFC 9309: a 404 robots.txt means "no rules" — allow all.
    crawler = AromaticaCrawler()
    mp = robots_client(crawler, {ROBOTS_URL: resp(404)})
    try:
        assert (
            crawler.fetch_text("https://www.aromatica.hr/objava-cjenika/")
            == "<html>ok</html>"
        )
    finally:
        mp.undo()


def test_robots_500_fails_closed():
    crawler = AromaticaCrawler()
    mp = robots_client(crawler, {ROBOTS_URL: resp(500)})
    try:
        with pytest.raises(CrawlerBlocked, match="robots"):
            crawler.fetch_text("https://www.aromatica.hr/objava-cjenika/")
    finally:
        mp.undo()


def test_robots_429_fails_closed():
    crawler = AromaticaCrawler()
    mp = robots_client(crawler, {ROBOTS_URL: resp(429)})
    try:
        with pytest.raises(CrawlerBlocked, match="robots"):
            crawler.fetch_text("https://www.aromatica.hr/objava-cjenika/")
    finally:
        mp.undo()


def test_robots_403_fails_closed():
    # The base reads a 403 as a ban (BLOCKED_STATUS): fail closed rather
    # than the looser allow-all for a site that refuses robots.
    crawler = AromaticaCrawler()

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
            crawler.fetch_text("https://www.aromatica.hr/objava-cjenika/")
    finally:
        mp.undo()


def _raise_403(url):
    err = httpx.HTTPStatusError(
        "403", request=httpx.Request("GET", url), response=resp(403)
    )
    raise err


def test_robots_network_error_fails_closed():
    crawler = AromaticaCrawler()
    mp = pytest.MonkeyPatch()

    def boom(url, send, attempts=None):
        if url.endswith("/robots.txt"):
            raise httpx.ConnectError("down")
        return send()

    mp.setattr(crawler, "_with_retry", boom)
    mp.setattr(crawler.client, "get", lambda url, **kw: resp(200, "<html>ok</html>"))
    try:
        with pytest.raises(CrawlerBlocked, match="robots"):
            crawler.fetch_text("https://www.aromatica.hr/objava-cjenika/")
    finally:
        mp.undo()


def test_robots_is_fetched_once_per_host():
    crawler = AromaticaCrawler()
    calls = []

    def fake_get(url, **kw):
        calls.append(url)
        if url.endswith("/robots.txt"):
            return resp(200, ROBOTS_ALLOW)
        return resp(200, "<html>ok</html>")

    mp = pytest.MonkeyPatch()
    mp.setattr(crawler.client, "get", fake_get)
    try:
        crawler.fetch_text("https://www.aromatica.hr/a.csv")
        crawler.fetch_text("https://www.aromatica.hr/b.csv")
    finally:
        mp.undo()
    assert calls.count(ROBOTS_URL) == 1


# --- registration ------------------------------------------------------------


def test_registered_in_crawlers():
    assert CRAWLERS.get("aromatica") is AromaticaCrawler


def test_display_name_and_category():
    assert CHAIN_DISPLAY_NAMES["aromatica"] == "Ljekarne Sv. Kuzma i Damjan"
    assert CHAIN_CATEGORIES["aromatica"] == "pharmacy"


def test_daily_expected_entry_exists():
    # Every registered chain needs an EXPECTED entry (daily.py refuses to
    # run without one). The counts are a documented lower bound until the
    # first production run re-baselines them (#23, #643 pattern); the
    # floors below hold for any correct run of the chain: the live index
    # publishes exactly one price list per day (the webshop file), and
    # the measured file carries 299 priced rows (2026-12-12).
    stores, products, prices = EXPECTED["aromatica"]
    assert stores >= 1
    assert products >= 3
    assert prices >= 3
