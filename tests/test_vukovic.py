"""Tests for the Ljekarne Vuković adapter (necesrazbojnice-crawler#444).

The parser tests run offline: the network paths are mocked (including a
permissive robots.txt), no test touches the network. The CSV fixture is the
BOM-prefixed header plus the first data row of the live makarska.csv,
captured 2026-12-12 (HTTP 200) verbatim. The published column order is the
one the live sample carries (barkod_robe;ean_barkod_robe before
bazna_cijena_robe;datum_sidrene_cijene); parsing is column-name based, so
the header order the ticket lists does not change the parse.

The chain publishes exactly two priced branches (makarska, tucepi); the
census holds four pharmacy records, but only these two files are verified
price lists. Makarska prices are never copied to another location: each
branch is parsed from its own file.
"""

import datetime
from decimal import Decimal

import pytest

from crawler.store.base import CrawlerBlocked
from crawler.store.vukovic import VukovicCrawler

ROBOTS_URL = "https://www.ljekarne-vukovic.hr/robots.txt"
MAKARSKA_URL = "https://www.ljekarne-vukovic.hr/cjenici/makarska.csv"
TUCEPI_URL = "https://www.ljekarne-vukovic.hr/cjenici/tucepi.csv"

# The live makarska.csv header (BOM-prefixed) + its first data row, verbatim
# as captured 2026-12-12.
CSV_SAMPLE = (
    "\ufeffnaziv_robe;sifra_robe;marka_robe;neto_kolicina;jedinica_mjere;"
    "maloprodajna_cijena;posebni_oblik_prodaje;cijena_za_jedinicu_mjere;"
    "barkod_robe;ean_barkod_robe;bazna_cijena_robe;datum_sidrene_cijene\n"
    '"CARVELOL TBL 30X25 mg";"32";;;"pak";5.29;;;"3850343031820";'
    '"3850343031820";5.29;2026-09-10\n'
)

HEADER = (
    "naziv_robe;sifra_robe;marka_robe;neto_kolicina;jedinica_mjere;"
    "maloprodajna_cijena;posebni_oblik_prodaje;cijena_za_jedinicu_mjere;"
    "barkod_robe;ean_barkod_robe;bazna_cijena_robe;datum_sidrene_cijene\n"
)


def make_crawler():
    return VukovicCrawler()


def permissive_robots():
    return "User-agent: *\nDisallow:\n"


# --- the ticket's sample ----------------------------------------------------


def test_vukovic_makarska_csv(monkeypatch):
    """The ticket's BOM-prefixed header + first row parse to one product with
    the published values; both branches are mapped stores."""
    crawler = make_crawler()
    pages = {
        ROBOTS_URL: permissive_robots(),
        MAKARSKA_URL: CSV_SAMPLE,
        TUCEPI_URL: CSV_SAMPLE,
    }

    def fake_fetch(url, **kwargs):
        if url not in pages:
            raise OSError(f"unexpected URL requested: {url}")
        return pages[url]

    monkeypatch.setattr(crawler, "fetch_text", fake_fetch)

    stores = list(crawler.iter_stores(datetime.date(2026, 12, 12)))
    assert len(stores) == 2, "exactly the two verified priced branches"

    by_id = {store.store_id: store for store in stores}
    assert set(by_id) == {"makarska", "tucepi"}

    item = by_id["makarska"].items[0]
    assert item.product == "CARVELOL TBL 30X25 mg"
    assert item.product_id == "32"
    assert item.unit == "pak"
    assert item.barcode == "3850343031820"
    assert item.price == Decimal("5.29")
    assert item.unit_price == Decimal("5.29")
    assert item.anchor_price == Decimal("5.29")
    assert item.anchor_price_date == "2026-09-10"
    assert item.special_price is None
    # The chain publishes brand, quantity and no category on this row.
    assert item.brand == ""
    assert item.quantity == ""
    assert item.category == ""

    # Both stores are mapped from enrichment/stores.csv (census data).
    makarska = by_id["makarska"]
    assert makarska.chain == "vukovic"
    assert makarska.store_type == "pharmacy"
    assert makarska.street_address == "S. Radića 7"
    assert makarska.city == "Makarska"
    assert makarska.zipcode == "21300"
    assert makarska.lat == pytest.approx(43.295740)
    assert makarska.lon == pytest.approx(17.017177)

    tucepi = by_id["tucepi"]
    assert tucepi.chain == "vukovic"
    assert tucepi.store_type == "pharmacy"
    assert tucepi.street_address == "Donji Ratac 30"
    assert tucepi.city == "Tučepi"
    assert tucepi.zipcode == "21325"
    assert tucepi.lat == pytest.approx(43.264902)
    assert tucepi.lon == pytest.approx(17.057198)


def test_branches_keep_their_own_items(monkeypatch):
    """Makarska prices are never copied to another location: each branch is
    parsed from its own file."""
    crawler = make_crawler()
    other_row = '"SULFUR PRAEPICITATUM";"57";;;"g";0.17;;;"";"";0.17;2025-05-02\n'
    pages = {
        ROBOTS_URL: permissive_robots(),
        MAKARSKA_URL: CSV_SAMPLE,
        TUCEPI_URL: HEADER + other_row,
    }
    monkeypatch.setattr(crawler, "fetch_text", lambda url, **kw: pages[url])

    stores = {s.store_id: s for s in crawler.iter_stores(datetime.date(2026, 12, 12))}
    assert [p.product for p in stores["makarska"].items] == ["CARVELOL TBL 30X25 mg"]
    assert [p.product for p in stores["tucepi"].items] == ["SULFUR PRAEPICITATUM"]


# --- BOM handling -----------------------------------------------------------


def test_bom_prefixed_header_parses():
    """The BOM is stripped before header matching."""
    crawler = make_crawler()
    products = crawler.parse_csv(CSV_SAMPLE, delimiter=";")
    assert len(products) == 1
    assert products[0].product == "CARVELOL TBL 30X25 mg"


def test_plain_header_also_parses():
    """A file the chain serves without the BOM still parses."""
    crawler = make_crawler()
    products = crawler.parse_csv(CSV_SAMPLE.lstrip("\ufeff"), delimiter=";")
    assert len(products) == 1


# --- barcode rules ----------------------------------------------------------


def parse_one_row(crawler, row: str):
    """Parse a single data row under the published header."""
    return crawler.parse_csv(HEADER + row, delimiter=";")[0]


def test_barcode_prefers_valid_ean():
    """A valid ean_barkod_robe wins over a different barkod_robe."""
    crawler = make_crawler()
    row = '"X";"1";;;"kom";1.00;;;5901234123457;3850343031820;1.00;2026-09-10\n'
    assert parse_one_row(crawler, row).barcode == "3850343031820"


def test_barcode_falls_back_to_barkod():
    """An empty ean_barkod_robe falls through to a valid barkod_robe."""
    crawler = make_crawler()
    row = '"X";"1";;;"kom";1.00;;;3850343031820;;;1.00;2026-09-10\n'
    assert parse_one_row(crawler, row).barcode == "3850343031820"


def test_barcode_synthesized_when_no_valid_ean():
    """No valid barcode in either column: the synthesized chain code."""
    crawler = make_crawler()
    row = '"X";"57";;;"g";0.17;;;;;0.17;2025-05-02\n'
    assert parse_one_row(crawler, row).barcode == "vukovic:57"


def test_invalid_ean_exports_chain_id():
    """An invalid GTIN in the barcode columns exports the chain product ID
    (USE_CHAIN_ID_FOR_INVALID_GTIN, the #416 pattern)."""
    crawler = make_crawler()
    # "12345" is not a valid GTIN in either column.
    row = '"X";"42";;;"kom";2.00;;;"12345";"12345";2.00;2026-09-10\n'
    assert parse_one_row(crawler, row).barcode == "vukovic:42"


def test_valid_ean_overrides_invalid_barkod():
    """A valid ean_barkod_robe is preferred even when barkod_robe is invalid."""
    crawler = make_crawler()
    row = '"X";"1";;;"kom";1.00;;;"abc";5901234123457;1.00;2026-09-10\n'
    assert parse_one_row(crawler, row).barcode == "5901234123457"


# --- keep_row ---------------------------------------------------------------


def test_keep_row_rejects_missing_malformed_nonpositive_prices():
    crawler = make_crawler()
    assert crawler.keep_row({"maloprodajna_cijena": "5.29"}) is True
    assert crawler.keep_row({"maloprodajna_cijena": "5,29"}) is True
    assert crawler.keep_row({"maloprodajna_cijena": ""}) is False
    assert crawler.keep_row({"maloprodajna_cijena": "x"}) is False
    assert crawler.keep_row({"maloprodajna_cijena": "0.00"}) is False
    assert crawler.keep_row({"maloprodajna_cijena": "-1.00"}) is False


# --- robots and politeness --------------------------------------------------


def test_robots_disallow_blocks_chain(monkeypatch):
    crawler = make_crawler()
    pages = {
        ROBOTS_URL: "User-agent: *\nDisallow: /cjenici/\n",
        MAKARSKA_URL: CSV_SAMPLE,
        TUCEPI_URL: CSV_SAMPLE,
    }
    monkeypatch.setattr(crawler, "fetch_text", lambda url, **kw: pages[url])

    with pytest.raises(CrawlerBlocked):
        list(crawler.iter_stores(datetime.date(2026, 12, 12)))
    assert crawler.blocked is True


def test_robots_404_allows_all(monkeypatch):
    """The live site answers robots.txt with 404 (measured 2026-12-12): no
    rules are published and all requests proceed."""
    import httpx

    crawler = make_crawler()
    request = httpx.Request("GET", ROBOTS_URL)
    response = httpx.Response(404, request=request)

    def fake_fetch(url, **kwargs):
        if url == ROBOTS_URL:
            raise httpx.HTTPStatusError("404", request=request, response=response)
        return CSV_SAMPLE

    monkeypatch.setattr(crawler, "fetch_text", fake_fetch)
    stores = list(crawler.iter_stores(datetime.date(2026, 12, 12)))
    assert len(stores) == 2
    assert crawler.blocked is False


def test_robots_unavailable_allows_all(monkeypatch):
    crawler = make_crawler()

    def fake_fetch(url, **kwargs):
        if url == ROBOTS_URL:
            raise OSError("connection refused")
        return CSV_SAMPLE

    monkeypatch.setattr(crawler, "fetch_text", fake_fetch)
    stores = list(crawler.iter_stores(datetime.date(2026, 12, 12)))
    assert len(stores) == 2


def test_robots_fetch_failure_is_retryable(monkeypatch):
    """Luna r1 (PR #477): a failed robots.txt fetch must not lock out later
    runs. The first run proceeds without rules (the site was unreachable);
    the second run re-attempts robots.txt and must honour a Disallow rule
    that appeared in the meantime — not proceed unchecked."""
    crawler = make_crawler()
    attempts = []

    def fake_fetch(url, **kwargs):
        if url == ROBOTS_URL:
            attempts.append(url)
            if len(attempts) == 1:
                raise OSError("connection refused")  # first attempt fails
            return "User-agent: *\nDisallow: /cjenici/\n"  # later: rules
        return CSV_SAMPLE

    monkeypatch.setattr(crawler, "fetch_text", fake_fetch)

    # First run: robots.txt unavailable -> proceeds, stores yielded.
    stores = list(crawler.iter_stores(datetime.date(2026, 12, 12)))
    assert len(stores) == 2
    assert crawler.blocked is False

    # Second run: robots.txt now reachable with a disallow -> the chain is
    # blocked; a cached "unavailable" result would let it through unchecked.
    with pytest.raises(CrawlerBlocked):
        list(crawler.iter_stores(datetime.date(2026, 12, 12)))
    assert crawler.blocked is True
    assert len(attempts) == 2, "robots.txt must be re-attempted, not cached"


def test_request_spacing_constant():
    """Politeness: at least one second between requests (ticket)."""
    assert VukovicCrawler.REQUEST_DELAY >= 1.0
    assert VukovicCrawler.CHAIN == "vukovic"
    assert VukovicCrawler.USE_CHAIN_ID_FOR_INVALID_GTIN is True


# --- failure handling (the Čakovec rule) ------------------------------------


def test_failed_branch_marks_incomplete_keeping_prior(monkeypatch):
    """A branch that fails to download marks the chain incomplete; the
    stores yielded before it are kept."""
    crawler = make_crawler()

    def fake_fetch(url, **kwargs):
        if url == ROBOTS_URL:
            return permissive_robots()
        if url == MAKARSKA_URL:
            return CSV_SAMPLE
        raise OSError("connection reset")

    monkeypatch.setattr(crawler, "fetch_text", fake_fetch)

    stores = crawler.iter_stores(datetime.date(2026, 12, 12))
    first = next(stores)
    assert first.store_id == "makarska"
    with pytest.raises(CrawlerBlocked):
        next(stores)
    assert crawler.blocked is True


def test_empty_branch_marks_incomplete(monkeypatch):
    """A branch file that parses to zero products marks the chain incomplete;
    the stores yielded before it are kept."""
    crawler = make_crawler()

    def fake_fetch(url, **kwargs):
        if url == ROBOTS_URL:
            return permissive_robots()
        if url == MAKARSKA_URL:
            return CSV_SAMPLE
        return HEADER  # header only: no products

    monkeypatch.setattr(crawler, "fetch_text", fake_fetch)

    stores = crawler.iter_stores(datetime.date(2026, 12, 12))
    first = next(stores)
    assert first.store_id == "makarska"
    with pytest.raises(CrawlerBlocked):
        next(stores)
    assert crawler.blocked is True


def test_malformed_branch_marks_incomplete(monkeypatch):
    """A branch file that fails to parse marks the chain incomplete."""
    crawler = make_crawler()
    pages = {
        ROBOTS_URL: permissive_robots(),
        MAKARSKA_URL: CSV_SAMPLE,
        TUCEPI_URL: "potpuno;drugačiji;header\n1;2\n",
    }
    monkeypatch.setattr(crawler, "fetch_text", lambda url, **kw: pages[url])

    stores = crawler.iter_stores(datetime.date(2026, 12, 12))
    first = next(stores)
    assert first.store_id == "makarska"
    with pytest.raises(CrawlerBlocked):
        next(stores)
    assert crawler.blocked is True


def test_get_all_products_returns_list(monkeypatch):
    crawler = make_crawler()
    pages = {
        ROBOTS_URL: permissive_robots(),
        MAKARSKA_URL: CSV_SAMPLE,
        TUCEPI_URL: CSV_SAMPLE,
    }
    monkeypatch.setattr(crawler, "fetch_text", lambda url, **kw: pages[url])
    stores = crawler.get_all_products(datetime.date(2026, 12, 12))
    assert isinstance(stores, list)
    assert len(stores) == 2


# --- registration -----------------------------------------------------------


def test_registered_everywhere():
    """The chain is registered in the crawl registry, the display-name and
    category maps, and the daily EXPECTED table."""
    from crawler.cli.daily import EXPECTED
    from crawler.crawl import CRAWLERS
    from service.chain_categories import CHAIN_CATEGORIES
    from service.chain_names import CHAIN_DISPLAY_NAMES

    assert CRAWLERS["vukovic"] is VukovicCrawler
    assert CHAIN_DISPLAY_NAMES["vukovic"] == "Ljekarne Vuković"
    assert CHAIN_CATEGORIES["vukovic"] == "pharmacy"
    stores, products, prices = EXPECTED["vukovic"]
    assert stores == 2
    assert products > 0
    assert prices > 0
