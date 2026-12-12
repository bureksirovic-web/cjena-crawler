"""Ljekarne Diabpharm price-list adapter tests.

Issue bureksirovic-web/necesrazbojnice-crawler#452. The chain publishes one
shared CSV for all of its retail units:
``https://ljekarne-diabpharm.hr/?sidrena_cijena_file=csv`` — UTF-8 with a
BOM, ";" delimiter, quoted product names, comma decimal separators, EUR
currency. The tests are offline: ``fetch_text`` is monkeypatched, and the
fixtures are byte-identical captures of the published file (saved under
``evidence/diabpharm/``).

Store coverage follows the issue's binding decision: the shared list is
assigned only to units confirmed as retail and geocoded. Knin is
census-geocoded and OSM-verified; the Zagreb "Dugi dol 4a" unit is
retail-confirmed by the publisher and house-number-geocoded; the "Hodlova 2"
census row is the company's registered office (``sjedište``), not a retail
unit, and fails closed (no store row, no coordinates — issue #93).
"""

import csv
from datetime import date
from decimal import Decimal

import pytest

from common.barcodes import synthesize_chain_code
from crawler.store.base import CrawlerBlocked
from crawler.store.diabpharm import DiabpharmCrawler
from crawler.store.models import Store
from crawler.store.output import ChainWriter
from crawler.store.utils import load_store_map

HEADER = (
    "sifra;naziv;jedinica_mjere;aktualna_cijena;"
    "sidrena_cijena;valuta;datum_sidrenja;"
    "posebni_oblik_prodaje;dostupnost"
)

# The synthetic fixture from the issue's implementation guide (section 2),
# kept verbatim: BOM, quoted name containing ";" and ",", comma decimals,
# a leading-zero SKU and a negative sale flag.
CSV_SAMPLE = (
    "\ufeff" + HEADER + "\n"
    '000123;"Test; proizvod, 10 mg";kom;12,34;13,50;'
    "EUR;02.05.2025.;NE;DA\n"
)

# Rows 1-2 of the published shared CSV, byte-identical to
# evidence/diabpharm/shared-csv-20261212.csv (fetched 2026-12-12),
# without the BOM so the BOM/plain equivalence is tested separately.
PUBLISHED_SAMPLE = (
    HEADER + "\n"
    '0142046;"CONTOUR TRAKE A 50";kom;17,50;17,50;EUR;2026-09-10;;dostupno\n'
    '0142050;"OMNICAN IGLE 4mm 100 KOM";kom;11,65;11,65;EUR;2026-09-10;;dostupno\n'
)

# Row 6 of the published file: a leading-zero SKU and a non-ASCII name.
PUBLISHED_LEADING_ZERO_ROW = (
    HEADER + "\n"
    '0000009;"Omnipod DASH® Pod";kom;323,31;323,31;EUR;2026-09-10;;dostupno\n'
)


def _csv_crawler(monkeypatch, csv_text=PUBLISHED_SAMPLE, robots_text=None):
    """A crawler whose fetch_text serves canned robots/CSV content."""
    crawler = DiabpharmCrawler()
    calls = []

    def fake_fetch(url, **kwargs):
        calls.append(url)
        if url.endswith("/robots.txt"):
            if robots_text is None:
                # The real file only disallows AI crawlers; our UA is free.
                return (
                    "User-agent: AhrefsBot\nDisallow: /\n"
                    "User-agent: Claude-SearchBot\nDisallow: /\n"
                    "User-agent: ClaudeBot\nDisallow: /\n"
                )
            return robots_text
        return csv_text

    monkeypatch.setattr(crawler, "fetch_text", fake_fetch)
    return crawler, calls


def test_chain_and_urls():
    assert DiabpharmCrawler.CHAIN == "diabpharm"
    assert DiabpharmCrawler.BASE_URL == "https://ljekarne-diabpharm.hr"
    assert DiabpharmCrawler.CSV_URL == (
        "https://ljekarne-diabpharm.hr/?sidrena_cijena_file=csv"
    )
    # The sifra column is a pharmacy-internal code, not a GTIN (#416 pattern).
    assert DiabpharmCrawler.USE_CHAIN_ID_FOR_INVALID_GTIN is True
    # The anchor date is published per row; no chain-wide reference date.
    assert DiabpharmCrawler.ANCHOR_PRICE_DATE is None


def test_diabpharm_csv():
    """The guide's synthetic fixture parses to the expected Product."""
    crawler = DiabpharmCrawler()
    items = crawler.parse_csv(CSV_SAMPLE, delimiter=";")
    assert len(items) == 1
    item = items[0]
    assert item.product_id == "000123"
    assert item.product == "Test; proizvod, 10 mg"
    assert item.unit == "kom"
    assert item.price == Decimal("12.34")
    assert item.unit_price == Decimal("12.34")
    assert item.anchor_price == Decimal("13.50")
    assert item.anchor_price_date == "2025-05-02"
    assert item.barcode == synthesize_chain_code("diabpharm", "000123")
    assert item.available is True
    assert item.special_price is None


def test_parse_published_diabpharm_csv():
    """The genuine published rows parse with their published values."""
    crawler = DiabpharmCrawler()
    items = crawler.parse_csv(PUBLISHED_SAMPLE, delimiter=";")
    assert len(items) == 2
    first, second = items
    assert first.product_id == "0142046"
    assert first.product == "CONTOUR TRAKE A 50"
    assert first.unit == "kom"
    # aktualna_cijena == sidrena_cijena on every published row, and the
    # unit price falls back to the price (the file has no unit-price column).
    assert first.price == Decimal("17.50")
    assert first.unit_price == Decimal("17.50")
    assert first.anchor_price == Decimal("17.50")
    assert first.anchor_price_date == "2026-09-10"
    assert first.barcode == synthesize_chain_code("diabpharm", "0142046")
    assert first.available is True
    assert first.special_sale_type is None
    assert second.product_id == "0142050"
    assert second.price == Decimal("11.65")
    assert second.anchor_price == Decimal("11.65")
    assert second.barcode == synthesize_chain_code("diabpharm", "0142050")


def test_leading_zero_sku_and_non_ascii_name():
    """Leading zeroes survive as strings; the ® character is kept."""
    crawler = DiabpharmCrawler()
    items = crawler.parse_csv(PUBLISHED_LEADING_ZERO_ROW, delimiter=";")
    assert len(items) == 1
    item = items[0]
    assert item.product_id == "0000009"
    assert item.product == "Omnipod DASH® Pod"
    assert item.barcode == synthesize_chain_code("diabpharm", "0000009")
    assert item.barcode == "diabpharm:0000009"
    assert item.price == Decimal("323.31")


def test_bom_prefixed_and_plain_headers_parse_identically():
    crawler = DiabpharmCrawler()
    with_bom = crawler.parse_csv("\ufeff" + PUBLISHED_SAMPLE, delimiter=";")
    plain = crawler.parse_csv(PUBLISHED_SAMPLE, delimiter=";")
    assert len(with_bom) == len(plain) == 2
    for a, b in zip(with_bom, plain):
        assert a.product_id == b.product_id
        assert a.product == b.product
        assert a.price == b.price


def test_quoted_field_with_escaped_quote_keeps_boundaries():
    crawler = DiabpharmCrawler()
    text = (
        HEADER + '\n0000001;"GEL ""Classic""";kom;9,99;9,99;EUR;2026-09-10;;dostupno\n'
    )
    items = crawler.parse_csv(text, delimiter=";")
    assert len(items) == 1
    assert items[0].product == 'GEL "Classic"'
    assert items[0].price == Decimal("9.99")


def test_keep_row_rejects_missing_malformed_nonpositive_prices():
    crawler = DiabpharmCrawler()
    base = {
        "sifra": "0000001",
        "naziv": "Test",
        "sidrena_cijena": "9,99",
        "valuta": "EUR",
    }
    assert crawler.keep_row({**base, "aktualna_cijena": "12,34"}) is True
    # Missing, empty, malformed, zero and negative prices are all rejected.
    assert crawler.keep_row(dict(base)) is False
    assert crawler.keep_row({**base, "aktualna_cijena": ""}) is False
    assert crawler.keep_row({**base, "aktualna_cijena": "abc"}) is False
    assert crawler.keep_row({**base, "aktualna_cijena": "0,00"}) is False
    assert crawler.keep_row({**base, "aktualna_cijena": "-3,50"}) is False


def test_keep_row_rejects_non_eur_currency():
    """Only the published EUR representation is accepted; anything else
    (including an empty value) fails closed with a diagnostic."""
    crawler = DiabpharmCrawler()
    base = {
        "sifra": "0000001",
        "naziv": "Test",
        "aktualna_cijena": "12,34",
        "sidrena_cijena": "12,34",
    }
    assert crawler.keep_row({**base, "valuta": "EUR"}) is True
    assert crawler.keep_row({**base, "valuta": " eur "}) is True
    assert crawler.keep_row({**base, "valuta": "USD"}) is False
    assert crawler.keep_row({**base, "valuta": "HRK"}) is False
    assert crawler.keep_row({**base, "valuta": ""}) is False
    # A row without the valuta column at all also fails closed.
    assert crawler.keep_row({k: v for k, v in base.items() if k != "valuta"}) is False


def test_availability_values():
    """dostupno/nedostupno map to True/False; unknown values stay None."""
    crawler = DiabpharmCrawler()
    assert crawler.parse_bool("dostupno") is True
    assert crawler.parse_bool("DA") is True
    assert crawler.parse_bool("nedostupno") is False
    assert crawler.parse_bool("NE") is False
    assert crawler.parse_bool("možda") is None
    assert crawler.parse_bool("") is None
    assert crawler.parse_bool(None) is None
    # An unavailable product with a valid price is kept, flag preserved.
    items = crawler.parse_csv(
        HEADER + "\n"
        "0000002;Nedostupan proizvod;kom;5,00;5,00;EUR;2026-09-10;;"
        "nedostupno\n",
        delimiter=";",
    )
    assert len(items) == 1
    assert items[0].available is False
    assert items[0].price == Decimal("5.00")


def test_missing_required_column_abandons_file():
    crawler = DiabpharmCrawler()
    text = (
        "sifra;naziv;jedinica_mjere;aktualna_cijena;sidrena_cijena;"
        "datum_sidrenja;posebni_oblik_prodaje;dostupnost\n"
        "0000001;Test;kom;12,34;12,34;2026-09-10;;dostupno\n"
    )
    with pytest.raises(ValueError, match="valuta"):
        crawler.parse_csv(text, delimiter=";")


def test_empty_file_fails():
    crawler = DiabpharmCrawler()
    with pytest.raises(ValueError):
        crawler.parse_csv("", delimiter=";")


def test_iter_stores_yields_verified_stores_once(monkeypatch):
    """The shared CSV is downloaded once per crawl; every verified store
    gets its own independent product collection."""
    crawler, calls = _csv_crawler(monkeypatch)
    stores = list(crawler.iter_stores(date(2026, 12, 12)))
    assert [s.store_id for s in stores] == ["dugi-dol", "knin"]
    # One robots.txt fetch and one CSV fetch for the whole crawl.
    assert calls.count(DiabpharmCrawler.CSV_URL) == 1
    assert sum(1 for url in calls if url.endswith("/robots.txt")) == 1
    assert crawler.blocked is False
    # Independent collections: mutating one store's items must not affect
    # the other (the guide's deep-copy requirement).
    assert len(stores[0].items) == len(stores[1].items) == 2
    assert stores[0].items is not stores[1].items
    assert stores[0].items[0] is not stores[1].items[0]
    stores[0].items[0].price = Decimal("0.01")
    assert stores[1].items[0].price == Decimal("17.50")


def test_stores_have_complete_address_and_coordinates(monkeypatch):
    """Every mapped store carries a full address, postcode and verified
    coordinates from enrichment/stores.csv (issue #93: never invented)."""
    crawler, _ = _csv_crawler(monkeypatch)
    stores = {s.store_id: s for s in crawler.iter_stores(date(2026, 12, 12))}
    assert set(stores) == {"dugi-dol", "knin"}
    for store in stores.values():
        assert store.name
        assert store.store_type == "pharmacy"
        assert store.street_address
        assert store.zipcode
        assert store.city
        assert store.lat is not None and -90 <= store.lat <= 90
        assert store.lon is not None and -180 <= store.lon <= 180
    # Knin: the census coordinates, reverse-verified against OSM node
    # n2688734186 (amenity=pharmacy, "Ljekarne Prima Pharme", Knin).
    assert stores["knin"].city == "Knin"
    assert stores["knin"].zipcode == "22300"
    assert stores["knin"].lat == pytest.approx(44.041116)
    assert stores["knin"].lon == pytest.approx(16.193461)
    # Zagreb Dugi dol 4a: house-number-level geocode of the published
    # address (OSM way 170283356, "4A, Dugi dol, 10000 Zagreb").
    assert stores["dugi-dol"].city == "Zagreb"
    assert stores["dugi-dol"].zipcode == "10000"
    assert stores["dugi-dol"].lat == pytest.approx(45.8204015)
    assert stores["dugi-dol"].lon == pytest.approx(15.9966282)


def test_unverified_hq_address_is_not_mapped():
    """The "Hodlova 2" census row is the company's registered office
    (sjedište), not a retail unit: no enrichment row, no coordinates
    (fail-closed per the issue's binding decision and #93)."""
    codes = set(load_store_map("diabpharm"))
    assert codes == {"dugi-dol", "knin"}


def test_provenance_source_url_and_no_publication_date(monkeypatch):
    crawler, _ = _csv_crawler(monkeypatch)
    stores = list(crawler.iter_stores(date(2026, 12, 12)))
    for store in stores:
        for product in store.items:
            # The exact shared CSV URL; the endpoint publishes no filename,
            # so source_file stays unset, and the anchor date is not a
            # publication date, so published_date stays unset.
            assert product.source_url == DiabpharmCrawler.CSV_URL
            assert product.source_file is None
            assert product.published_date is None


def test_robots_disallow_of_query_endpoint_blocks_before_download(monkeypatch):
    """A Disallow rule covering the CSV query string blocks the crawl
    before the CSV is requested (the raw-pattern floor closes the gap the
    RobotFileParser leaves open on "=" inside rule patterns)."""
    crawler, calls = _csv_crawler(
        monkeypatch,
        robots_text="User-agent: *\nDisallow: /*sidrena_cijena_file=*\n",
    )
    with pytest.raises(CrawlerBlocked):
        list(crawler.iter_stores(date(2026, 12, 12)))
    assert crawler.blocked is True
    assert DiabpharmCrawler.CSV_URL not in calls
    assert sum(1 for url in calls if url.endswith("/robots.txt")) == 1


def test_robots_ai_crawler_groups_do_not_block_our_crawler(monkeypatch):
    """The live robots.txt disallows rules for AI crawlers only (the
    measured file: AhrefsBot/Claude-SearchBot/ClaudeBot groups). The raw
    floor applies only the groups addressing our USER_AGENT, so this
    crawler is not blocked even though another group disallows the query
    endpoint (PR #500 Luna finding)."""
    crawler, calls = _csv_crawler(
        monkeypatch,
        robots_text=(
            "User-agent: AhrefsBot\nDisallow: /*sidrena_cijena_file=*\n"
            "User-agent: Claude-SearchBot\nDisallow: /\n"
            "User-agent: ClaudeBot\nDisallow: /\n"
        ),
    )
    stores = list(crawler.iter_stores(date(2026, 12, 12)))
    assert len(stores) == 2
    assert crawler.blocked is False
    # No raw rules apply to our user agent: none of the AI-crawler-group
    # rules were collected.
    assert crawler._raw_disallows == []
    assert crawler._raw_allows == []
    assert DiabpharmCrawler.CSV_URL in calls


def test_robots_own_user_agent_group_disallow_blocks(monkeypatch):
    """Converse: a group addressing our USER_AGENT (matched
    case-insensitively) that disallows the query endpoint blocks the
    crawl before the CSV is requested."""
    crawler, calls = _csv_crawler(
        monkeypatch,
        robots_text=(
            "User-agent: AhrefsBot\nDisallow: /nonexistent\n"
            "User-agent: CJENA-HR-CRAWLER\nDisallow: /*sidrena_cijena_file=*\n"
        ),
    )
    with pytest.raises(CrawlerBlocked):
        list(crawler.iter_stores(date(2026, 12, 12)))
    assert crawler.blocked is True
    assert DiabpharmCrawler.CSV_URL not in calls


def test_robots_wildcard_group_applies_when_no_specific_match(monkeypatch):
    """When no specific group addresses our USER_AGENT, the "*" group's
    raw rules apply (the RFC 9309 group selection fallback)."""
    crawler, _ = _csv_crawler(
        monkeypatch,
        robots_text=(
            "User-agent: AhrefsBot\nDisallow: /nonexistent\n"
            "User-agent: *\nDisallow: /*sidrena_cijena_file=*\n"
        ),
    )
    with pytest.raises(CrawlerBlocked):
        list(crawler.iter_stores(date(2026, 12, 12)))


def test_robots_fetch_failure_is_retryable(monkeypatch):
    """A transient robots.txt failure must not be cached: the next crawl
    retries it, and a Disallow that appears later blocks (guide section 2)."""
    crawler = DiabpharmCrawler()
    attempts = []
    downloads = []

    def fake_fetch(url, **kwargs):
        if url.endswith("/robots.txt"):
            attempts.append(url)
            if len(attempts) == 1:
                raise OSError("connection refused")
            return "User-agent: *\nDisallow: /\n"
        downloads.append(url)
        return PUBLISHED_SAMPLE

    monkeypatch.setattr(crawler, "fetch_text", fake_fetch)

    assert list(crawler.iter_stores(date(2026, 12, 12)))
    assert crawler._robots_loaded is False
    assert crawler.blocked is False
    assert len(downloads) == 1

    with pytest.raises(CrawlerBlocked):
        list(crawler.iter_stores(date(2026, 12, 12)))

    assert crawler._robots_loaded is True
    assert crawler.blocked is True
    assert len(attempts) == 2
    assert len(downloads) == 1


def test_robots_404_allows_all(monkeypatch):
    # A 404 on robots.txt means "no rules published" (RFC 9309): the crawl
    # proceeds, and the absence is not cached as a block.
    import httpx

    crawler = DiabpharmCrawler()
    request = httpx.Request("GET", f"{DiabpharmCrawler.BASE_URL}/robots.txt")
    response = httpx.Response(404, request=request)

    def fake_fetch(url, **kwargs):
        if url.endswith("/robots.txt"):
            raise httpx.HTTPStatusError("404", request=request, response=response)
        return PUBLISHED_SAMPLE

    monkeypatch.setattr(crawler, "fetch_text", fake_fetch)
    stores = list(crawler.iter_stores(date(2026, 12, 12)))
    assert len(stores) == 2
    assert crawler._robots_loaded is False
    assert crawler.blocked is False


def test_request_spacing_constant():
    """Politeness: at least one second between requests to the host."""
    assert DiabpharmCrawler.REQUEST_DELAY >= 1.0


def test_download_failure_marks_incomplete(monkeypatch):
    crawler = DiabpharmCrawler()

    def fake_fetch(url, **kwargs):
        if url.endswith("/robots.txt"):
            # The real file only disallows AI crawlers; our UA is free.
            return "User-agent: AhrefsBot\nDisallow: /\n"
        raise OSError("connection refused")

    monkeypatch.setattr(crawler, "fetch_text", fake_fetch)
    with pytest.raises(CrawlerBlocked):
        list(crawler.iter_stores(date(2026, 12, 12)))
    assert crawler.blocked is True


def test_upstream_block_propagates(monkeypatch):
    crawler = DiabpharmCrawler()

    def fake_fetch(url, **kwargs):
        if url.endswith("/robots.txt"):
            return "User-agent: AhrefsBot\nDisallow: /\n"
        raise CrawlerBlocked("403 Client Error: Forbidden")

    monkeypatch.setattr(crawler, "fetch_text", fake_fetch)
    with pytest.raises(CrawlerBlocked):
        list(crawler.iter_stores(date(2026, 12, 12)))
    assert crawler.blocked is True


def test_html_response_fails_schema_validation(monkeypatch):
    """An HTTP 200 returning HTML instead of the CSV fails schema
    validation and marks the chain incomplete."""
    crawler, _ = _csv_crawler(
        monkeypatch, csv_text="<html><body><h1>Maloprodajni cjenici</h1></body></html>"
    )
    with pytest.raises(CrawlerBlocked):
        list(crawler.iter_stores(date(2026, 12, 12)))
    assert crawler.blocked is True


def test_zero_usable_products_marks_incomplete(monkeypatch):
    """Every row rejected (non-EUR) leaves zero products: incomplete."""
    crawler, _ = _csv_crawler(
        monkeypatch,
        csv_text=HEADER + "\n0000001;Test;kom;12,34;12,34;USD;2026-09-10;;dostupno\n",
    )
    with pytest.raises(CrawlerBlocked):
        list(crawler.iter_stores(date(2026, 12, 12)))
    assert crawler.blocked is True


def test_header_only_file_marks_incomplete(monkeypatch):
    crawler, _ = _csv_crawler(monkeypatch, csv_text=HEADER + "\n")
    with pytest.raises(CrawlerBlocked):
        list(crawler.iter_stores(date(2026, 12, 12)))
    assert crawler.blocked is True


def test_duplicate_sku_writer_keeps_first(tmp_path):
    """Two rows with the same SKU: the parser keeps both, but the writer
    emits one price row per (store_id, product_id), the first added
    (issue #65 semantics, mirrored by the importer's ON CONFLICT)."""
    crawler = DiabpharmCrawler()
    items = crawler.parse_csv(
        HEADER + "\n"
        "0000001;Prva cijena;kom;10,00;10,00;EUR;2026-09-10;;dostupno\n"
        "0000001;Druga cijena;kom;12,00;12,00;EUR;2026-09-10;;dostupno\n",
        delimiter=";",
    )
    assert len(items) == 2
    store = Store(
        chain="diabpharm",
        store_id="dugi-dol",
        name="Ljekarne Diabpharm Zagreb",
        store_type="pharmacy",
        city="Zagreb",
        street_address="Dugi dol 4a",
        zipcode="10000",
        lat=45.8204015,
        lon=15.9966282,
        items=items,
    )
    out = tmp_path / "diabpharm"
    writer = ChainWriter(out)
    writer.add(store)
    writer.finish()
    with (out / "prices.csv").open(encoding="utf-8", newline="") as stream:
        rows = list(csv.DictReader(stream))
    assert len(rows) == 1
    assert rows[0]["store_id"] == "dugi-dol"
    assert rows[0]["product_id"] == "0000001"
    assert rows[0]["price"] == "10.00"


def test_registered_everywhere():
    """The chain is registered in the crawl registry, the display-name and
    category maps, and the daily EXPECTED table."""
    from crawler.cli.daily import EXPECTED
    from crawler.crawl import CRAWLERS
    from service.chain_categories import CHAIN_CATEGORIES
    from service.chain_names import CHAIN_DISPLAY_NAMES

    assert CRAWLERS["diabpharm"] is DiabpharmCrawler
    assert CHAIN_DISPLAY_NAMES["diabpharm"] == "Ljekarne Diabpharm"
    assert CHAIN_CATEGORIES["diabpharm"] == "pharmacy"
    stores, products, prices = EXPECTED["diabpharm"]
    # Two verified retail units (the HQ census row fails closed); the shared
    # list gives every store the same product collection, so prices are
    # stores * products by construction.
    assert stores == 2
    assert products > 0
    assert prices == 2 * products
