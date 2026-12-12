"""Tests for the Ljekarna Bjelovar price-list adapter (necesrazbojnice-crawler#437).

The parser tests run against the sample rows published in the issue #437
body, which match the live file
https://ljekarna-bjelovar.hr/sidrena-cijena-robe.csv byte for byte (the
first two data rows, captured 2026-12-12; the full capture is retained
under evidence/impl-437-bjelovar/sidrena-cijena-robe.csv). The live file
is UTF-8 WITH a BOM, CRLF line endings, ";" delimited (NN 132/2026) and
comma decimal prices ("16,99").

Per the DECISION ruling on #437 the chain has ONE shared anchor price
list (the single CSV above) that applies to every census branch, and the
census records collapse to seven distinct physical locations: the
Preradovićeva 4 pair (sjedište + ljekarnička jedinica, same address) is
ONE store; V.Paljetka 1 keeps the geocoded coordinates the DECISION
records (45.90473, 16.85167); A.Šenoe 12 has no coordinates (the census/OSM
discrepancy is deferred to hr#1650 — never invented).

All tests run offline; every network path is mocked.
"""

import datetime
import logging
from decimal import Decimal
from pathlib import Path

import httpx
import pytest

from crawler.store.base import BaseCrawler, CrawlerBlocked
from crawler.store.bjelovar import BjelovarCrawler

# The live robots.txt, captured 2026-12-12
# (evidence/impl-437-bjelovar/robots.txt): no Disallow rule touches
# /sidrena-cijena-robe.csv, so the price list is allowed.
ROBOTS_LIVE = (
    Path(__file__).resolve().parents[1]
    / "evidence"
    / "impl-437-bjelovar"
    / "robots.txt"
).read_text(encoding="utf-8")

# The issue #437 sample: the header and the first two data rows of the
# live file, exactly as published (UTF-8 BOM, CRLF, comma decimals,
# empty barkod with a populated ean_barkod).
SAMPLE_CSV = (
    "\ufeff"
    "naziv;sifra;marka;neto_kolicina;jedinica_mjere;maloprodajna_cijena;"
    "poseban_oblik;cijena_jedinice_mjere;barkod;ean_barkod;bazna_cijena\r\n"
    "ALPENKRAFT SIRUP Á 250 ML;C008245;;;;16,99;NE;;;4004148047039;16,99\r\n"
    "ANTISKLERIN KAPSULE Á 60;C000084;;;;14,00;NE;;;3858881243439;14,00\r\n"
)

# The seven distinct physical locations from the census (pharmacies-20261211
# rows 10-17), in census order, per the DECISION ruling: store_id ->
# (street, zipcode, city, lat, lon). The Preradovićeva 4 duplicate record
# (line 11) is collapsed into the geocoded sjedište row (line 10).
EXPECTED_STORES = {
    "preradovicova-4": ("Preradovićeva 4", "43000", "Bjelovar", 45.896667, 16.841495),
    "ljekarna-3": ("Borisa Papandopula 26", "43000", "Bjelovar", 45.911895, 16.863645),
    # The DECISION records these coordinates (OSM confirms the street in
    # Bjelovar); the census street name "V.Paljetka 1" is kept as published.
    "vlahe-paljetka-1": ("V.Paljetka 1", "43000", "Bjelovar", 45.90473, 16.85167),
    "vlahovca-6": ("Vlahovca 6", "43271", "Velika Pisanica", 45.800457, 17.065606),
    "fazinac-4": ("Fazinac 4", "43203", "Kapela", 45.988553, 16.852120),
    "trg-s-radica-bb": ("Trg S.Radića bb", "43272", "Nova Rača", 45.798398, 16.952144),
    # A.Šenoe 12: OSM resolves "Augusta Šenoe" only in Daruvar, not
    # Bjelovar (census/OSM discrepancy, hr#1650). No coordinates: never
    # invented (the DECISION defers them to the hr#1650 mapping pass).
    "a-senoe-12": ("A.Šenoe 12", "43000", "Bjelovar", None, None),
}


@pytest.fixture(scope="module")
def crawler():
    return BjelovarCrawler()


def mock_network(monkeypatch, crawler, csv_text=SAMPLE_CSV):
    """Mock the robots and the price-list download, offline."""

    def fake_fetch_text(url, **kw):
        if url.endswith("robots.txt"):
            return ROBOTS_LIVE
        assert url == BjelovarCrawler.PRICE_URL
        return csv_text

    monkeypatch.setattr(crawler, "fetch_text", fake_fetch_text)


# --- the required sample test: prices and EANs -----------------------------


def test_bjelovar_sample_prices_and_eans(monkeypatch):
    """The issue #437 sample parses to the published values: exactly two
    products on every approved branch, with the EANs from ean_barkod
    (barkod is empty on both rows) and comma-decimal prices."""
    crawler = BjelovarCrawler()
    mock_network(monkeypatch, crawler)

    stores = list(crawler.iter_stores(datetime.date(2026, 12, 12)))

    # One shared anchor list applies to every census branch (the DECISION).
    assert len(stores) == len(EXPECTED_STORES)
    for store in stores:
        assert len(store.items) == 2

    expected = [
        ("C008245", "4004148047039", Decimal("16.99")),
        ("C000084", "3858881243439", Decimal("14.00")),
    ]
    for store in stores:
        actual = [(p.product_id, p.barcode, p.price) for p in store.items]
        assert actual == expected
        for product in store.items:
            # unit_price falls back to the price (cijena_jedinice_mjere is
            # published empty); the anchor equals the price on these rows;
            # poseban_oblik is NE (no special price); no anchor date is
            # published.
            assert product.unit_price == product.price
            assert product.anchor_price == product.price
            assert product.special_price is None
            assert product.anchor_price_date is None


# --- branch metadata --------------------------------------------------------


def test_chain_and_price_url():
    assert BjelovarCrawler.CHAIN == "bjelovar"
    assert BjelovarCrawler.PRICE_URL == (
        "https://ljekarna-bjelovar.hr/sidrena-cijena-robe.csv"
    )
    # Polite: at least one second between requests.
    assert BjelovarCrawler.REQUEST_DELAY >= 1.0


def test_seven_branches_in_census_order_with_census_metadata(monkeypatch):
    """The census records collapse to seven distinct locations (the
    DECISION): the Preradovićeva 4 duplicate is one store; coordinates
    are the census/DECISION ones or None, never invented."""
    crawler = BjelovarCrawler()
    mock_network(monkeypatch, crawler)

    stores = list(crawler.iter_stores(datetime.date(2026, 12, 12)))

    assert [s.store_id for s in stores] == list(EXPECTED_STORES)
    for store in stores:
        street, zipcode, city, lat, lon = EXPECTED_STORES[store.store_id]
        assert store.chain == "bjelovar"
        assert store.store_type == "pharmacy"
        assert store.street_address == street
        assert store.zipcode == zipcode
        assert store.city == city
        assert store.name
        assert store.lat == lat
        assert store.lon == lon
        # The shared anchor list is attached to every branch.
        assert len(store.items) == 2


# --- barcode edge cases -----------------------------------------------------


def test_empty_barkod_preserves_populated_ean_barkod(monkeypatch):
    """The sample rows carry an empty barkod and a populated ean_barkod:
    the EAN must survive (the base mapping selects by column presence,
    so the adapter prefers ean_barkod and falls back to barkod)."""
    crawler = BjelovarCrawler()
    products = crawler.parse_csv(SAMPLE_CSV.lstrip("\ufeff"), delimiter=";")
    assert [p.barcode for p in products] == ["4004148047039", "3858881243439"]


def test_barkod_only_row_keeps_its_barcode(monkeypatch):
    """Rows where the chain publishes only barkod (no ean_barkod) keep
    the barkod; the live file carries 247 such rows (measured
    2026-12-12, e.g. COLOSAL c025644)."""
    header = (
        "naziv;sifra;marka;neto_kolicina;jedinica_mjere;maloprodajna_cijena;"
        "poseban_oblik;cijena_jedinice_mjere;barkod;ean_barkod;bazna_cijena"
    )
    row = "COLOSAL želučanootporne tablete;c025644;;;;23,98;NE;;793596770838;;23,98"
    crawler = BjelovarCrawler()
    products = crawler.parse_csv(header + "\n" + row, delimiter=";")
    assert len(products) == 1
    assert products[0].barcode == "793596770838"


def test_no_barcode_at_all_synthesizes_chain_code(monkeypatch):
    """Rows with neither barkod nor ean_barkod get the synthesized chain
    code (base contract)."""
    header = (
        "naziv;sifra;marka;neto_kolicina;jedinica_mjere;maloprodajna_cijena;"
        "poseban_oblik;cijena_jedinice_mjere;barkod;ean_barkod;bazna_cijena"
    )
    row = "Sintetika BezBarkoda;C999999;;;;5,00;NE;;;5,00"
    crawler = BjelovarCrawler()
    products = crawler.parse_csv(header + "\n" + row, delimiter=";")
    assert len(products) == 1
    assert products[0].barcode == "bjelovar:C999999"


def test_invalid_gtin_uses_chain_id(monkeypatch):
    """USE_CHAIN_ID_FOR_INVALID_GTIN: a barcode that is not a valid GTIN
    is cleared and replaced by the chain product ID (base contract)."""
    header = (
        "naziv;sifra;marka;neto_kolicina;jedinica_mjere;maloprodajna_cijena;"
        "poseban_oblik;cijena_jedinice_mjere;barkod;ean_barkod;bazna_cijena"
    )
    row = "Sintetika LosGtin;C999998;;;;5,00;NE;;881240865;;5,00"
    crawler = BjelovarCrawler()
    assert BjelovarCrawler.USE_CHAIN_ID_FOR_INVALID_GTIN is True
    products = crawler.parse_csv(header + "\n" + row, delimiter=";")
    assert len(products) == 1
    assert products[0].barcode == "bjelovar:C999998"


# --- price edge cases -------------------------------------------------------


def test_zero_price_row_is_skipped(crawler):
    """Rows published at 0 are not for sale and are skipped silently."""
    assert not crawler.keep_row({"maloprodajna_cijena": "0,00"})
    assert not crawler.keep_row({"maloprodajna_cijena": "0.00"})
    assert crawler.keep_row({"maloprodajna_cijena": "16,99"})


def test_missing_or_malformed_price_is_rejected(crawler, caplog):
    """A missing or malformed price is rejected with a warning, never
    emitted as a product without a valid price (the live file carries 31
    empty-price rows, measured 2026-12-12)."""
    with caplog.at_level(logging.WARNING, logger="crawler.store.bjelovar"):
        assert not crawler.keep_row({"maloprodajna_cijena": ""})
        assert not crawler.keep_row({"maloprodajna_cijena": None})
        assert not crawler.keep_row({"maloprodajna_cijena": "abc"})
        assert not crawler.keep_row({"maloprodajna_cijena": "12.34.56"})
    warned = [
        r.getMessage() for r in caplog.records if "no valid price" in r.getMessage()
    ]
    assert len(warned) == 4


def test_sale_flag_da_sets_special_price():
    """poseban_oblik DA (304 rows on the live file, measured 2026-12-12):
    on sale rows the published price is the sale price, stored as both
    regular and special (the Čakovec sale semantics, issue #37)."""
    header = (
        "naziv;sifra;marka;neto_kolicina;jedinica_mjere;maloprodajna_cijena;"
        "poseban_oblik;cijena_jedinice_mjere;barkod;ean_barkod;bazna_cijena"
    )
    row = "Sintetika Akcija;C999997;;;;5,00;DA;;4004148047039;;7,80"
    crawler = BjelovarCrawler()
    products = crawler.parse_csv(header + "\n" + row, delimiter=";")
    assert len(products) == 1
    assert products[0].price == Decimal("5.00")
    assert products[0].special_price == Decimal("5.00")
    assert products[0].anchor_price == Decimal("7.80")


def test_anchor_price_differs_from_price_when_repriced():
    """The live file reprices 513 rows against bazna_cijena (measured
    2026-12-12): the anchor is parsed as published, not copied from the
    price."""
    header = (
        "naziv;sifra;marka;neto_kolicina;jedinica_mjere;maloprodajna_cijena;"
        "poseban_oblik;cijena_jedinice_mjere;barkod;ean_barkod;bazna_cijena"
    )
    row = "Sintetika Reprirano;C999996;;;;9,99;NE;;4004148047039;;9,30"
    crawler = BjelovarCrawler()
    products = crawler.parse_csv(header + "\n" + row, delimiter=";")
    assert len(products) == 1
    assert products[0].price == Decimal("9.99")
    assert products[0].anchor_price == Decimal("9.30")
    # No reference date is published anywhere in the file.
    assert products[0].anchor_price_date is None


# --- failure modes ----------------------------------------------------------


def http_status_error(status: int, url: str) -> httpx.HTTPStatusError:
    request = httpx.Request("GET", url)
    return httpx.HTTPStatusError(
        f"HTTP {status}",
        request=request,
        response=httpx.Response(status, request=request),
    )


def test_robots_disallow_blocks_chain_with_zero_csv_requests(monkeypatch):
    """A robots.txt exclusion fails closed: CrawlerBlocked and the price
    list is never requested."""
    crawler = BjelovarCrawler()

    def fail_csv(url, **kw):
        raise AssertionError("the price list must not be fetched")

    monkeypatch.setattr(
        crawler,
        "fetch_text",
        lambda url, **kw: "User-agent: *\nDisallow: /\n"
        if url.endswith("robots.txt")
        else fail_csv(url, **kw),
    )
    with pytest.raises(CrawlerBlocked):
        list(crawler.iter_stores(datetime.date(2026, 12, 12)))
    assert crawler.blocked is True


def test_robots_fetch_failure_is_retryable(monkeypatch):
    """A robots.txt transport failure fails closed for THIS run and
    leaves the loaded flag unset, so a later run re-attempts."""
    crawler = BjelovarCrawler()

    def forbidden(url, **kw):
        raise http_status_error(500, url)

    monkeypatch.setattr(crawler, "fetch_text", forbidden)
    with pytest.raises(CrawlerBlocked):
        crawler._ensure_robots()
    assert crawler._robots_loaded is False
    assert crawler.blocked is True

    # A second call re-attempts (the flag was not set by the failure).
    monkeypatch.setattr(crawler, "fetch_text", lambda url, **kw: ROBOTS_LIVE)
    crawler._ensure_robots()
    assert crawler._robots_loaded is True


def test_download_failure_marks_incomplete(monkeypatch):
    """An unavailable CSV marks the chain incomplete (CrawlerBlocked)."""
    crawler = BjelovarCrawler()

    def fake_fetch_text(url, **kw):
        if url.endswith("robots.txt"):
            return ROBOTS_LIVE
        raise http_status_error(404, url)

    monkeypatch.setattr(crawler, "fetch_text", fake_fetch_text)
    with pytest.raises(CrawlerBlocked):
        list(crawler.iter_stores(datetime.date(2026, 12, 12)))
    assert crawler.blocked is True


def test_broken_schema_marks_incomplete(monkeypatch):
    """A CSV whose schema changed (required columns missing) fails loudly
    as CrawlerBlocked, never parses as one column."""
    crawler = BjelovarCrawler()
    mock_network(monkeypatch, crawler, csv_text="a;b;c\r\n1;2;3\r\n")
    with pytest.raises(CrawlerBlocked):
        list(crawler.iter_stores(datetime.date(2026, 12, 12)))
    assert crawler.blocked is True


def test_base_is_the_shared_parser():
    """The adapter extends the shared base parser (no custom parsing)."""
    assert issubclass(BjelovarCrawler, BaseCrawler)
