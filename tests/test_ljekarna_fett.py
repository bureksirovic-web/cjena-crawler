"""Tests for the Ljekarna Fett adapter (necesrazbojnice-crawler#450).

Parser tests run against the REAL capture saved under evidence/fett-450/
on 2026-12-12:

* ``price-list-current.csv`` — the chain-wide price list
  https://www.ljekarna-fett.hr/dplan_price_list/download/current/
  (HTTP 200, 378,807 bytes, text/csv; charset=UTF-8, content-disposition
  filename "webshop_31953450102_MREZNA_TRGOVINA_https-www-ljekarna-fett-hr_
  webshop_ROBA_96_20261211_0709.csv"): 13 columns exactly as the ticket
  header, UTF-8 without BOM, LF line endings, ";" delimiter, dot decimal
  prices, 2,633 data rows. The ``Barkod`` and ``EAN barkod`` columns are
  empty on EVERY row (measured), so every product carries the synthesized
  ``fett:<Šifra>`` code (USE_CHAIN_ID_FOR_INVALID_GTIN, #416 pattern).
  ``Poseban oblik prodaje`` is DA on 300 rows (sale name "Akcijska
  prodaja", retail price below the anchor) and NE on the rest; one row
  carries a 0.00 price ("GRATIS ...") and is not for sale.

The census decision (issue #450, parent DECISION): TWO physical stores —
the 3 census rows dedupe to the Suhopolje HQ/dispensing-unit address plus
the Podravske Sesvete address; ONE chain-wide price list serves both (no
per-branch files, no invented price differences).

The network paths are mocked against the saved capture; no test touches
the network.
"""

import datetime
import runpy
from decimal import Decimal
from pathlib import Path

import pytest

from crawler.store.base import BaseCrawler, CrawlerBlocked
from crawler.store.ljekarna_fett import FettCrawler

FIXTURES = Path(__file__).resolve().parents[1] / "evidence" / "fett-450"
PRICE_LIST_FILE = FIXTURES / "price-list-current.csv"

PRICE_LIST_URL = "https://www.ljekarna-fett.hr/dplan_price_list/download/current/"

# The ticket's exact header (issue #450 body) and its sample row, completed
# with explicitly synthetic empty trailing fields (ENRICHED guide).
SAMPLE_HEADER = (
    '"Naziv";"Šifra";"Marka";"Neto količina";"Jedinica mjere";'
    '"Maloprodajna cijena";"Poseban oblik prodaje";'
    '"Naziv posebnog oblika prodaje";"Cijena za jedinicu mjere";'
    '"Barkod";"EAN barkod";"Bazna cijena";"Datum bazne cijene"'
)
SAMPLE_ROW = (
    '"Solaray Gymnema kapsule";"1001198";"Solaray";"1";"kom";"32.91";'
    '"NE";"";"32.91";"";"";"";""'
)

# The two census-confirmed physical stores (issue #450 DECISION): the
# pharmacies.csv rows, deduped (the sjedište and ljekarnička jedinica rows
# share S. Radića 8, Suhopolje) with their census coordinates.
EXPECTED_STORES = {
    "suhopolje": {
        "name": "Ljekarna Fett",
        "street_address": "S. Radića 8",
        "city": "Suhopolje",
        "zipcode": "33410",
        "lat": 45.802276,
        "lon": 17.497005,
    },
    "podravske-sesvete": {
        "name": "Ljekarna Fett",
        "street_address": "Ivana Mažuranića 1",
        "city": "Podravske Sesvete",
        "zipcode": "48363",
        "lat": 46.002374,
        "lon": 17.211688,
    },
}


def make_crawler():
    return FettCrawler()


def robots_ok():
    return "User-agent: *\nDisallow: /private\n"


# --- the ticket's sample row (red-first pin, ENRICHED guide) ---------------


def test_fett_sample_csv():
    """The ticket's sample row parses to exactly the expected product."""
    crawler = make_crawler()
    products = crawler.parse_csv(
        SAMPLE_HEADER + "\n" + SAMPLE_ROW + "\n", delimiter=";"
    )
    assert len(products) == 1
    p = products[0]
    assert p.product == "Solaray Gymnema kapsule"
    assert p.product_id == "1001198"
    assert p.brand == "Solaray"
    assert p.quantity == "1"
    assert p.unit == "kom"
    assert p.price == Decimal("32.91")
    assert p.unit_price == Decimal("32.91")
    # No barcode on the row (Barkod/EAN empty); Šifra is an internal code,
    # so the synthesized chain code carries it (#416 pattern, #719 charset).
    assert p.barcode == "fett:1001198"
    assert p.anchor_price is None
    assert p.special_sale_type is None
    # The NE sale flag and the empty anchor date stay as published.
    assert p.special_price is None
    assert p.anchor_price_date is None
    assert p.available is None


# --- the real chain-wide file ----------------------------------------------


@pytest.fixture(scope="module")
def real_products():
    crawler = make_crawler()
    text = PRICE_LIST_FILE.read_text(encoding="utf-8-sig")
    return crawler.parse_csv(text, delimiter=";")


def test_real_file_shape():
    """The measured capture: UTF-8 without BOM, LF, ";" delimited."""
    text = PRICE_LIST_FILE.read_bytes().decode("utf-8")
    assert not text.startswith("\ufeff")
    assert "\r\n" not in text
    header = text.splitlines()[0]
    assert header == SAMPLE_HEADER


def test_real_file_parses_every_priced_row(real_products):
    """2,633 data rows, one 0.00 row not for sale, the rest all parse."""
    # Measured on the 2026-12-12 capture (evidence/fett-450/): 2,633 data
    # rows; the single "GRATIS ..." row carries 0.00 and is skipped by
    # keep_row, so 2,632 products remain.
    assert len(real_products) == 2632


def test_price_matches_the_published_value(real_products):
    by_id = {p.product_id: p for p in real_products}
    assert by_id["1001198"].price == Decimal("32.91")
    assert by_id["0009882"].price == Decimal("8.95")


def test_barcode_synthesized_from_chain_id(real_products):
    """Barkod/EAN barkod are empty on every measured row: each product
    carries the synthesized fett:<Šifra> code (the base strips quotes from
    the barcode, so the 4 rows whose Šifra contains an apostrophe lose it
    — the base contract, not a guess)."""
    for p in real_products:
        assert p.barcode == "fett:" + p.product_id.replace("'", "").replace('"', "")


def test_anchor_price_and_date_from_published_columns(real_products):
    """Bazna cijena is the anchor price; Datum bazne cijene its date
    ("2026-09-14" on 2,516 kept rows, empty on the other 116)."""
    with_anchor = [p for p in real_products if p.anchor_price is not None]
    assert len(with_anchor) == 2516
    for p in with_anchor:
        assert p.anchor_price_date == "2026-09-14"
    without = [p for p in real_products if p.anchor_price is None]
    assert len(without) == 116
    for p in without:
        assert p.anchor_price_date is None


def test_sale_rows_carry_the_sale_name_and_special_price(real_products):
    """Poseban oblik prodaje DA rows (300 measured) publish the sale name
    "Akcijska prodaja"; the retail price on those rows is the sale price
    (measured below the anchor), so special_price equals price (the
    deichmann/boso pattern)."""
    sale = [p for p in real_products if p.special_sale_type == "Akcijska prodaja"]
    assert len(sale) == 300
    for p in sale:
        assert p.special_price == p.price


def test_zero_price_row_is_skipped(real_products):
    """The single 0.00 row ("GRATIS Dietpharm Magnezij 300 šumeće
    tablete", Šifra "GRATIS 1") is not for sale and is skipped."""
    names = {p.product for p in real_products}
    ids = {p.product_id for p in real_products}
    assert not any(n.startswith("GRATIS ") for n in names)
    assert "GRATIS 1" not in ids


def test_unit_price_falls_back_to_price_when_empty(real_products):
    """Cijena za jedinicu mjere is empty on the rows with no Neto
    količina/Jedinica mjere (400 among the kept rows); the base fills
    unit_price from the price."""
    missing_unit_price = [p for p in real_products if p.unit == ""]
    assert len(missing_unit_price) == 400
    for p in missing_unit_price:
        assert p.unit_price == p.price


# --- rejection cases (ENRICHED edge cases) ---------------------------------


def test_html_is_rejected():
    crawler = make_crawler()
    with pytest.raises(ValueError):
        crawler.parse_csv("<html><body><h1>Cjenik</h1></body></html>", delimiter=";")


def test_missing_required_header_rejected():
    crawler = make_crawler()
    header = '"Naziv";"Marka";"Neto količina"'
    with pytest.raises(ValueError, match="Missing required column"):
        crawler.parse_csv(header + "\n", delimiter=";")


def test_empty_download_rejected():
    crawler = make_crawler()
    with pytest.raises(ValueError, match="header row"):
        crawler.parse_csv("", delimiter=";")


def test_quoted_semicolons_and_diacritics():
    crawler = make_crawler()
    # A quoted field containing a semicolon and doubled inner quotes, as
    # the CSV format publishes them.
    row = '"Čaj ""limun""; 100 g";"123";"Marka";"1";"kom";"1.50";"NE";"";"1.50";"";"";"";""'
    products = crawler.parse_csv(SAMPLE_HEADER + "\n" + row + "\n", delimiter=";")
    assert len(products) == 1
    assert products[0].product == 'Čaj "limun"; 100 g'
    assert products[0].price == Decimal("1.50")


# --- robots / politeness -----------------------------------------------------


def test_robots_disallow_blocks_chain(monkeypatch):
    crawler = make_crawler()

    def fake_fetch(url, **kwargs):
        if url.endswith("/robots.txt"):
            return "User-agent: *\nDisallow: /\n"
        raise OSError(f"unexpected URL requested: {url}")

    monkeypatch.setattr(crawler, "fetch_text", fake_fetch)
    with pytest.raises(CrawlerBlocked):
        list(crawler.iter_stores(datetime.date(2026, 12, 12)))
    assert crawler.blocked is True


def test_robots_403_blocks_chain(monkeypatch):
    """A robots.txt refused with 403 is an upstream ban (the zadar/PR #468
    regression pattern): the fetch goes through the base client and the
    CrawlerBlocked propagates instead of the crawl proceeding."""
    crawler = make_crawler()

    def fake_fetch(url, **kwargs):
        if url.endswith("/robots.txt"):
            crawler.blocked = True
            raise CrawlerBlocked(f"fett: blocked with HTTP 403 on {url}")
        raise OSError(f"unexpected URL requested: {url}")

    monkeypatch.setattr(crawler, "fetch_text", fake_fetch)
    with pytest.raises(CrawlerBlocked):
        list(crawler.iter_stores(datetime.date(2026, 12, 12)))
    assert crawler.blocked is True


def test_robots_missing_allows_all(monkeypatch):
    """A robots.txt that cannot be fetched publishes no rules: the crawl
    proceeds (the price list is a public download, NN 132/2026)."""
    crawler = make_crawler()
    csv_text = (
        "\n".join(PRICE_LIST_FILE.read_text(encoding="utf-8").splitlines()[:4]) + "\n"
    )

    def fake_fetch(url, **kwargs):
        if url.endswith("/robots.txt"):
            raise OSError("no robots.txt")
        if url == PRICE_LIST_URL:
            return csv_text
        raise OSError(f"unexpected URL requested: {url}")

    monkeypatch.setattr(crawler, "fetch_text", fake_fetch)
    stores = list(crawler.iter_stores(datetime.date(2026, 12, 12)))
    assert len(stores) == 2


def test_robots_transient_failure_retries(monkeypatch):
    """A transient robots.txt fetch failure leaves the crawler retry-eligible
    on the next crawl (the diabpharm convention, PR #481: mark loaded only
    after a successful fetch AND parse). The old bug set _robots_loaded
    True BEFORE the fetch, so one hiccup left _robots None with loaded
    stuck True — _robots_allow then failed open forever for the instance's
    life. The fail-open-on-transient-fetch-failure behaviour itself is
    kept; only the no-retry state was wrong."""
    crawler = make_crawler()
    calls: list[str] = []

    def fake_fetch(url, **kwargs):
        if url.endswith("/robots.txt"):
            calls.append(url)
            if len(calls) == 1:
                raise OSError("transient robots.txt hiccup")
            return robots_ok()
        raise OSError(f"unexpected URL requested: {url}")

    monkeypatch.setattr(crawler, "fetch_text", fake_fetch)

    crawler._ensure_robots()  # transient failure
    # The failure must leave the crawler retry-eligible, not stuck loaded.
    assert crawler._robots_loaded is False
    assert crawler._robots is None

    # The next crawl retries and the rules then apply.
    crawler._ensure_robots()
    assert len(calls) == 2  # retried, not cached-failed
    assert crawler._robots_loaded is True
    assert crawler._robots is not None
    # The Disallow rule now governs instead of a permanent fail-open.
    assert crawler._robots_allow("https://www.ljekarna-fett.hr/private/x") is False
    assert crawler._robots_allow("https://www.ljekarna-fett.hr/otvoreno") is True


# --- store crawl (the census decision) --------------------------------------


def test_iter_stores_yields_the_two_census_stores(monkeypatch):
    """The DECISION: two distinct physical stores, one chain-wide price
    list serving both; the CSV is fetched exactly once (politeness)."""
    crawler = make_crawler()
    csv_text = PRICE_LIST_FILE.read_text(encoding="utf-8-sig")
    pages = {
        "https://www.ljekarna-fett.hr/robots.txt": robots_ok(),
        PRICE_LIST_URL: csv_text,
    }
    fetches = []

    def fake_fetch(url, **kwargs):
        fetches.append(url)
        if url not in pages:
            raise OSError(f"unexpected URL requested: {url}")
        return pages[url]

    monkeypatch.setattr(crawler, "fetch_text", fake_fetch)
    stores = list(crawler.iter_stores(datetime.date(2026, 12, 12)))
    assert len(stores) == 2
    assert [s.store_id for s in stores] == list(EXPECTED_STORES)
    for store in stores:
        want = EXPECTED_STORES[store.store_id]
        assert store.chain == "fett"
        assert store.name == want["name"]
        assert store.store_type == "pharmacy"
        assert store.street_address == want["street_address"]
        assert store.city == want["city"]
        assert store.zipcode == want["zipcode"]
        assert store.lat == want["lat"]
        assert store.lon == want["lon"]
        # Both stores carry the SAME chain-wide price list (2,632 products);
        # no per-branch price differences are invented.
        assert len(store.items) == 2632
        assert all(p.source_url == PRICE_LIST_URL for p in store.items)
    # The two stores' product lists are independent objects.
    assert stores[0].items is not stores[1].items
    # Exactly one download of the price list (plus robots.txt).
    assert fetches.count(PRICE_LIST_URL) == 1


def test_failed_download_marks_chain_incomplete(monkeypatch):
    crawler = make_crawler()

    def fake_fetch(url, **kwargs):
        if url.endswith("/robots.txt"):
            return robots_ok()
        raise OSError("site down")

    monkeypatch.setattr(crawler, "fetch_text", fake_fetch)
    with pytest.raises(CrawlerBlocked):
        list(crawler.iter_stores(datetime.date(2026, 12, 12)))
    assert crawler.blocked is True


def test_malformed_csv_marks_chain_incomplete(monkeypatch):
    crawler = make_crawler()

    def fake_fetch(url, **kwargs):
        if url.endswith("/robots.txt"):
            return robots_ok()
        if url == PRICE_LIST_URL:
            return "<html>not a csv</html>"
        raise OSError(f"unexpected URL requested: {url}")

    monkeypatch.setattr(crawler, "fetch_text", fake_fetch)
    with pytest.raises(CrawlerBlocked):
        list(crawler.iter_stores(datetime.date(2026, 12, 12)))
    assert crawler.blocked is True


def test_get_all_products_returns_list(monkeypatch):
    crawler = make_crawler()
    csv_text = (
        "\n".join(PRICE_LIST_FILE.read_text(encoding="utf-8").splitlines()[:4]) + "\n"
    )

    def fake_fetch(url, **kwargs):
        if url.endswith("/robots.txt"):
            return robots_ok()
        if url == PRICE_LIST_URL:
            return csv_text
        raise OSError(f"unexpected URL requested: {url}")

    monkeypatch.setattr(crawler, "fetch_text", fake_fetch)
    stores = crawler.get_all_products(datetime.date(2026, 12, 12))
    assert isinstance(stores, list)
    assert len(stores) == 2


# --- registration -----------------------------------------------------------


def test_registration():
    from crawler.crawl import CRAWLERS
    from service.chain_categories import CHAIN_CATEGORIES
    from service.chain_names import CHAIN_DISPLAY_NAMES

    assert "fett" in CRAWLERS
    assert CRAWLERS["fett"] is FettCrawler
    assert CHAIN_DISPLAY_NAMES["fett"] == "Ljekarna Fett"
    assert CHAIN_CATEGORIES["fett"] == "pharmacy"


def test_expected_entry_exists():
    from crawler.cli.daily import EXPECTED

    assert "fett" in EXPECTED
    stores, products, prices = EXPECTED["fett"]
    assert stores == 2
    assert products == 2632
    assert prices == 2 * products


def test_main_block_runs(monkeypatch, capsys):
    csv_text = (
        "\n".join(PRICE_LIST_FILE.read_text(encoding="utf-8").splitlines()[:4]) + "\n"
    )

    robots_url = f"{FettCrawler.BASE_URL}/robots.txt"
    pages = {robots_url: robots_ok(), PRICE_LIST_URL: csv_text}
    requested = []

    def fake_fetch(self, url, **kwargs):
        requested.append(url)
        return pages[url]

    # runpy defines a fresh FettCrawler that inherits the same base method.
    monkeypatch.setattr(BaseCrawler, "fetch_text", fake_fetch)
    runpy.run_module("crawler.store.ljekarna_fett", run_name="__main__")
    out = capsys.readouterr().out
    assert requested == [robots_url, PRICE_LIST_URL]
    assert "Ljekarna Fett" in out
    assert "Chain incomplete" not in out
    assert "No products" not in out
