"""Tests for the Ljekarna Bjelovar price-list adapter (necesrazbojnice-crawler#437).

Fix round (refuter findings 1 and 2, 2026-12-12):

* FINDING 2 — the parser tests no longer assert against hand-typed rows.
  They read the REAL captured price list, kept byte-identical to the live
  file https://ljekarna-bjelovar.hr/sidrena-cijena-robe.csv (captured
  2026-12-12) under ``tests/fixtures/bjelovar/sidrena-cijena-robe.csv``
  (same bytes as ``evidence/impl-437-bjelovar/sidrena-cijena-robe.csv``).
  Row count, the published rows (C008245, C000084), decimal-comma
  parsing, BOM handling and empty-field tolerance are all asserted FROM
  that fixture, so drift in the real capture is detectable.
* FINDING 1 — the branch-count test derives its expectation from the
  census snapshot ``evidence/impl-437-bjelovar/census-branches.txt``
  (the eight Bjelovar-chain rows of pharmacies-20261211/pharmacies.csv
  plus the price_list_sources.csv row), not from a hard-coded 7. The
  Preradovićeva 4 dedup rationale (sjedište + ljekarnička jedinica at
  one address = ONE store, parent DECISION 2026-12-12) is asserted from
  the snapshot as well.

Synthetic edge-case rows (DA sale flag, barcode fallbacks, repriced
anchor, populated unit price) are kept in a clearly separated section at
the bottom; they cover cases the real file does not exercise.

All tests run offline; every network path is mocked.
"""

import csv
import datetime
import io
import logging
import re
from decimal import Decimal
from pathlib import Path
from typing import cast

import httpx
import pytest

from crawler.store.base import BaseCrawler, CrawlerBlocked
from crawler.store.bjelovar import BjelovarCrawler

REPO_ROOT = Path(__file__).resolve().parents[1]

# The real captured price list (fix round, finding 2): byte-identical to
# the 2026-12-12 live capture; UTF-8 WITH BOM, CRLF, ";" delimited.
FIXTURE_CSV = REPO_ROOT / "tests" / "fixtures" / "bjelovar" / "sidrena-cijena-robe.csv"

# The census snapshot (fix round, finding 1): the eight Bjelovar-chain
# rows of pharmacies-20261211/pharmacies.csv plus the ljekarna-bjelovar.hr
# row of price_list_sources.csv, verbatim with headers.
CENSUS_EVIDENCE = REPO_ROOT / "evidence" / "impl-437-bjelovar" / "census-branches.txt"

# The live robots.txt, captured 2026-12-12
# (evidence/impl-437-bjelovar/robots.txt): no Disallow rule touches
# /sidrena-cijena-robe.csv, so the price list is allowed.
ROBOTS_LIVE = (REPO_ROOT / "evidence" / "impl-437-bjelovar" / "robots.txt").read_text(
    encoding="utf-8"
)

EXPECTED_HEADER = (
    "naziv;sifra;marka;neto_kolicina;jedinica_mjere;maloprodajna_cijena;"
    "poseban_oblik;cijena_jedinice_mjere;barkod;ean_barkod;bazna_cijena"
)

# The DECISION records these coordinates for V.Paljetka 1 (the census row
# carries none); OSM confirms the street. Never invented otherwise (#93).
DECISION_PALJETKA_COORDS = (45.90473, 16.85167)


# --- fixture and census loading --------------------------------------------


def fixture_raw_bytes() -> bytes:
    return FIXTURE_CSV.read_bytes()


def fixture_text_with_bom() -> str:
    """The fixture decoded WITHOUT stripping the BOM (as the live site
    serves it); the adapter must cope with the BOM."""
    return fixture_raw_bytes().decode("utf-8")


def fixture_rows() -> list[dict[str, str]]:
    """The fixture parsed as CSV (BOM stripped), for raw-field checks."""
    return list(
        csv.DictReader(
            io.StringIO(fixture_text_with_bom().lstrip("\ufeff")), delimiter=";"
        )
    )


def load_census_evidence():
    """Parse census-branches.txt into (census rows, price_list_sources row).

    The file carries two verbatim CSV blocks separated by comments; the
    census block header starts with "name,owner," and the sources block
    header with "host,owners,".
    """
    lines = [
        line
        for line in CENSUS_EVIDENCE.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]
    census_lines: list[str] = []
    sources_lines: list[str] = []
    block = None
    for line in lines:
        if line.startswith("name,owner,"):
            block = "census"
        elif line.startswith("host,owners,"):
            block = "sources"
        assert block is not None, f"line before any header: {line!r}"
        (census_lines if block == "census" else sources_lines).append(line)
    census = list(csv.DictReader(census_lines))
    sources = list(csv.DictReader(sources_lines))
    assert len(sources) == 1, "price_list_sources block must hold exactly one row"
    return census, sources[0]


def mock_network(monkeypatch, crawler, csv_text=None):
    """Mock the robots and the price-list download, offline. The default
    price text is the REAL fixture, BOM included (as the live site serves
    it)."""
    if csv_text is None:
        csv_text = fixture_text_with_bom()

    def fake_fetch_text(url, **kw):
        if url.endswith("robots.txt"):
            return ROBOTS_LIVE
        assert url == BjelovarCrawler.PRICE_URL
        return csv_text

    monkeypatch.setattr(crawler, "fetch_text", fake_fetch_text)


# --- fixture provenance and shape (finding 2) -------------------------------


def test_fixture_is_the_real_capture():
    """The fixture IS the live capture: UTF-8 BOM, the published header,
    and the measured row count (4048 data rows, 2026-12-12)."""
    raw = fixture_raw_bytes()
    assert raw.startswith(b"\xef\xbb\xbf"), "the live file carries a UTF-8 BOM"
    header = raw.decode("utf-8-sig").splitlines()[0]
    assert header == EXPECTED_HEADER
    rows = fixture_rows()
    assert len(rows) == 4048, "measured data-row count of the live capture"


# --- parser tests driven by the real fixture (finding 2) --------------------


def test_published_rows_parse_to_their_published_values():
    """The rows named in the issue #437 body parse to exactly what the
    chain publishes: C008245 @ 16,99 with EAN 4004148047039 and C000084
    @ 14,00 with EAN 3858881243439 (barkod empty on both)."""
    crawler = BjelovarCrawler()
    products = crawler.parse_csv(
        fixture_text_with_bom().lstrip("\ufeff"), delimiter=";"
    )
    by_id = {p.product_id: p for p in products}
    assert "C008245" in by_id and "C000084" in by_id

    p = by_id["C008245"]
    assert p.product == "ALPENKRAFT SIRUP Á 250 ML"
    assert p.price == Decimal("16.99")
    assert p.barcode == "4004148047039"
    assert p.anchor_price == Decimal("16.99")
    assert p.special_price is None
    assert p.anchor_price_date is None

    p = by_id["C000084"]
    assert p.product == "ANTISKLERIN KAPSULE Á 60"
    assert p.price == Decimal("14.00")
    assert p.barcode == "3858881243439"
    assert p.anchor_price == Decimal("14.00")
    assert p.special_price is None


def test_every_parsed_price_matches_its_raw_comma_decimal():
    """Decimal-comma parsing holds for EVERY parsed product: the raw
    column is comma-decimal ("16,99") and the parsed price is the same
    value as a Decimal. The sifra is unique across the file (measured),
    so the raw row is identifiable."""
    raw_by_sifra = {
        r["sifra"]: r["maloprodajna_cijena"]
        for r in fixture_rows()
        if r["sifra"].strip() and r["maloprodajna_cijena"].strip()
    }
    assert len(raw_by_sifra) == len(
        [
            r
            for r in fixture_rows()
            if r["sifra"].strip() and r["maloprodajna_cijena"].strip()
        ]
    ), "sifra must be unique for this check"
    assert all(re.fullmatch(r"\d+,\d{2}", v) for v in raw_by_sifra.values()), (
        "every published price uses the comma-decimal format"
    )

    crawler = BjelovarCrawler()
    products = crawler.parse_csv(
        fixture_text_with_bom().lstrip("\ufeff"), delimiter=";"
    )
    assert products, "the real capture must parse to products"
    for product in products:
        raw = raw_by_sifra[product.product_id]
        assert product.price == Decimal(raw.replace(",", "."))


def test_bom_is_handled_end_to_end(monkeypatch):
    """The live file carries a UTF-8 BOM. Fed through the fetch path
    (mocked, BOM included as the server sends it) the adapter strips it:
    the first column parses as "naziv", not "\\ufeffnaziv". Parsing the
    BOM-bearing text directly WITHOUT the strip fails loudly instead."""
    crawler = BjelovarCrawler()
    mock_network(monkeypatch, crawler)  # default: the real fixture, BOM in
    stores = list(crawler.iter_stores(datetime.date(2026, 12, 12)))
    assert stores and stores[0].items

    # The strip is load-bearing: raw BOM text breaks the schema check
    # (the base parser raises ValueError on a missing required column;
    # iter_stores wraps it as CrawlerBlocked, asserted in the failure
    # tests below).
    with pytest.raises(ValueError, match="Missing required column"):
        crawler.parse_csv(fixture_text_with_bom(), delimiter=";")


def test_empty_fields_are_tolerated():
    """The sample columns that are empty in the real file (marka,
    neto_kolicina, jedinica_mjere on every row but one, barkod on most,
    cijena_jedinice_mjere on every row) parse without abandoning rows:
    empty optional fields yield empty/None values and the unit_price
    falls back to the price."""
    rows = fixture_rows()
    # The emptiness these tests tolerate is a property of the real file:
    assert sum(1 for r in rows if r["marka"].strip()) == 0
    assert sum(1 for r in rows if r["neto_kolicina"].strip()) == 0
    assert sum(1 for r in rows if r["cijena_jedinice_mjere"].strip()) == 0

    crawler = BjelovarCrawler()
    products = crawler.parse_csv(
        fixture_text_with_bom().lstrip("\ufeff"), delimiter=";"
    )
    assert products
    for product in products:
        assert product.brand in ("", None)
        assert product.quantity in ("", None)
        # cijena_jedinice_mjere is empty on every row: unit_price falls
        # back to the price (base contract).
        assert product.unit_price == product.price


def test_full_fixture_parse_count_matches_the_measured_rejections():
    """The whole real capture parses to the measured product count. The
    rejections are derived from the raw rows (never hand-typed): rows
    with an empty price and rows with a 0 price are dropped by keep_row;
    rows with an empty sifra are dropped by the required product_id."""
    rows = fixture_rows()
    empty_price = [r for r in rows if not r["maloprodajna_cijena"].strip()]
    zero_price = [
        r
        for r in rows
        if r["maloprodajna_cijena"].strip()
        and Decimal(r["maloprodajna_cijena"].replace(",", ".")) == 0
    ]
    empty_sifra_with_price = [
        r for r in rows if not r["sifra"].strip() and r["maloprodajna_cijena"].strip()
    ]
    expected = (
        len(rows) - len(empty_price) - len(zero_price) - len(empty_sifra_with_price)
    )

    crawler = BjelovarCrawler()
    products = crawler.parse_csv(
        fixture_text_with_bom().lstrip("\ufeff"), delimiter=";"
    )
    assert len(products) == expected
    # The measured breakdown of the 2026-12-12 capture (documented in the
    # report): 31 empty-price, 11 zero-price, 33 empty-sifra rows.
    assert (len(empty_price), len(zero_price), len(empty_sifra_with_price)) == (
        31,
        11,
        33,
    )


# --- branch count derived from the census snapshot (finding 1) --------------


def test_census_snapshot_holds_eight_chain_records():
    """The evidence snapshot holds the eight census records of the chain,
    all with owner 'Ljekarna "Bjelovar" Bjelovar'."""
    census, _ = load_census_evidence()
    assert len(census) == 8
    assert {r["owner"] for r in census} == {'Ljekarna "Bjelovar" Bjelovar'}
    # The snapshot's own price_list_sources row agrees on the count.
    _, source = load_census_evidence()
    assert source["host"] == "ljekarna-bjelovar.hr"
    assert source["pharmacies_in_census"] == "8"
    assert source["format"] == "csv"
    assert source["example_url"] == BjelovarCrawler.PRICE_URL
    assert source["sample_first_line"] == EXPECTED_HEADER


def test_branch_count_and_addresses_derive_from_the_census():
    """The adapter's branch list matches the census snapshot: eight
    records collapse to seven distinct addresses because the
    Preradovićeva 4 pair (sjedište + ljekarnička jedinica, one address)
    is ONE store (parent DECISION 2026-12-12). Every adapter street is a
    census address; the deduplicated address appears exactly once."""
    census, _ = load_census_evidence()
    addresses = {r["address"] for r in census}
    assert len(addresses) == 7, "eight records, seven distinct addresses"
    # The dedup rationale, stated by the snapshot itself: the address
    # Preradovićeva 4 carries two records (sjedište + ljekarnička
    # jedinica) and no coordinates on the second.
    prerad = [r for r in census if r["address"] == "Preradovićeva 4"]
    assert len(prerad) == 2
    assert {r["form"] for r in prerad} == {"sjedište", "ljekarnička jedinica"}

    adapter_streets = [
        street for _id, _n, street, _z, _c, _la, _lo in BjelovarCrawler.STORES
    ]
    assert len(adapter_streets) == len(addresses)
    assert set(adapter_streets) == addresses
    assert adapter_streets.count("Preradovićeva 4") == 1


def test_store_coordinates_come_from_the_census_or_the_decision(monkeypatch):
    """Each adapter store's coordinates are the census row's when the
    census publishes them; V.Paljetka 1 keeps the DECISION's coordinates
    (the census row is empty there); A.Šenoe 12 stays None (census/OSM
    discrepancy, hr#1650 — never invented)."""
    census, _ = load_census_evidence()
    # Preradovićeva 4 has two census rows (sjedište with coordinates +
    # ljekarnička jedinica without); keep the row that carries them.
    census_by_address: dict[str, dict[str, str]] = {}
    for row in census:
        prev = census_by_address.get(row["address"])
        if prev is None or (row["lat"] and not prev["lat"]):
            census_by_address[row["address"]] = row

    crawler = BjelovarCrawler()
    mock_network(monkeypatch, crawler)
    stores = list(crawler.iter_stores(datetime.date(2026, 12, 12)))
    assert len(stores) == 7

    for store in stores:
        row = census_by_address[store.street_address]
        if store.store_id == "vlahe-paljetka-1":
            # Census empty; the DECISION records these coords.
            assert row["lat"] == "" and row["lon"] == ""
            assert (store.lat, store.lon) == DECISION_PALJETKA_COORDS
        elif row["lat"]:
            assert store.lat == pytest.approx(float(row["lat"]))
            assert store.lon == pytest.approx(float(row["lon"]))
        else:
            # No census coordinate and no DECISION override: None.
            assert store.lat is None and store.lon is None
        assert store.chain == "bjelovar"
        assert store.store_type == "pharmacy"


def test_shared_price_list_attached_to_every_branch(monkeypatch):
    """The DECISION: one shared anchor price list for all branches. Every
    store yielded from the real fixture carries the same product count."""
    crawler = BjelovarCrawler()
    mock_network(monkeypatch, crawler)
    stores = list(crawler.iter_stores(datetime.date(2026, 12, 12)))
    assert len(stores) == 7
    counts = {len(store.items) for store in stores}
    assert len(counts) == 1, "every branch carries the same shared list"
    assert counts.pop() == 3973  # the measured parse count of the capture


# --- chain metadata ----------------------------------------------------------


def test_chain_and_price_url():
    assert BjelovarCrawler.CHAIN == "bjelovar"
    assert BjelovarCrawler.PRICE_URL == (
        "https://ljekarna-bjelovar.hr/sidrena-cijena-robe.csv"
    )
    # Polite: at least one second between requests.
    assert BjelovarCrawler.REQUEST_DELAY >= 1.0


# =============================================================================
# SYNTHETIC EDGE CASES — rows the real capture does not exercise (DA sale
# flag, barcode fallbacks, repriced anchor, populated unit price, zero and
# malformed prices). Clearly separated from the fixture-driven tests above.
# =============================================================================

SYN_HEADER = EXPECTED_HEADER


def test_sale_flag_da_sets_special_price():
    """poseban_oblik DA (304 rows on the real file): on sale rows the
    published price is the sale price, stored as both regular and special
    (the Čakovec sale semantics, issue #37)."""
    row = "Sintetika Akcija;C999997;;;;5,00;DA;;4004148047039;;7,80"
    crawler = BjelovarCrawler()
    products = crawler.parse_csv(SYN_HEADER + "\n" + row, delimiter=";")
    assert len(products) == 1
    assert products[0].price == Decimal("5.00")
    assert products[0].special_price == Decimal("5.00")
    assert products[0].anchor_price == Decimal("7.80")


def test_barkod_only_row_keeps_its_barcode():
    """Rows where the chain publishes only barkod (no ean_barkod) keep
    the barkod (247 such rows on the real file, measured 2026-12-12)."""
    row = "COLOSAL želučanootporne tablete;c025644;;;;23,98;NE;;793596770838;;23,98"
    crawler = BjelovarCrawler()
    products = crawler.parse_csv(SYN_HEADER + "\n" + row, delimiter=";")
    assert len(products) == 1
    assert products[0].barcode == "793596770838"


def test_no_barcode_at_all_synthesizes_chain_code():
    """Rows with neither barkod nor ean_barkod get the synthesized chain
    code (base contract)."""
    row = "Sintetika BezBarkoda;C999999;;;;5,00;NE;;;5,00"
    crawler = BjelovarCrawler()
    products = crawler.parse_csv(SYN_HEADER + "\n" + row, delimiter=";")
    assert len(products) == 1
    assert products[0].barcode == "bjelovar:C999999"


def test_invalid_gtin_uses_chain_id():
    """USE_CHAIN_ID_FOR_INVALID_GTIN: a barcode that is not a valid GTIN
    is cleared and replaced by the chain product ID (base contract)."""
    row = "Sintetika LosGtin;C999998;;;;5,00;NE;;881240865;;5,00"
    crawler = BjelovarCrawler()
    assert BjelovarCrawler.USE_CHAIN_ID_FOR_INVALID_GTIN is True
    products = crawler.parse_csv(SYN_HEADER + "\n" + row, delimiter=";")
    assert len(products) == 1
    assert products[0].barcode == "bjelovar:C999998"


def test_populated_unit_price_is_parsed_not_overwritten():
    """cijena_jedinice_mjere is empty on every row of the real file, so
    the base unit_price = price fallback applies there (asserted above).
    Synthetic row with the column POPULATED: the unit price is parsed
    from it and the retail price is untouched."""
    row = "Sintetika Vaga;C999995;;;;10,00;NE;1,25;4004148047039;;10,00"
    crawler = BjelovarCrawler()
    products = crawler.parse_csv(SYN_HEADER + "\n" + row, delimiter=";")
    assert len(products) == 1
    assert products[0].price == Decimal("10.00")
    assert products[0].unit_price == Decimal("1.25")


def test_zero_price_row_is_skipped():
    """Rows published at 0 are not for sale and are skipped silently."""
    assert not BjelovarCrawler().keep_row({"maloprodajna_cijena": "0,00"})
    assert not BjelovarCrawler().keep_row({"maloprodajna_cijena": "0.00"})
    assert BjelovarCrawler().keep_row({"maloprodajna_cijena": "16,99"})


def test_missing_or_malformed_price_is_rejected(caplog):
    """A missing or malformed price is rejected with a warning, never
    emitted as a product without a valid price (31 such rows on the real
    file, measured 2026-12-12)."""
    crawler = BjelovarCrawler()
    with caplog.at_level(logging.WARNING, logger="crawler.store.bjelovar"):
        assert not crawler.keep_row({"maloprodajna_cijena": ""})
        # DictReader can hand keep_row a None value (restval); the base
        # signature says dict[str, str], so cast the synthetic None.
        assert not crawler.keep_row(
            cast("dict[str, str]", {"maloprodajna_cijena": None})
        )
        assert not crawler.keep_row({"maloprodajna_cijena": "abc"})
        assert not crawler.keep_row({"maloprodajna_cijena": "12.34.56"})
    warned = [
        r.getMessage() for r in caplog.records if "no valid price" in r.getMessage()
    ]
    assert len(warned) == 4


def test_anchor_price_differs_from_price_when_repriced():
    """The real file reprices 513 rows against bazna_cijena (measured
    2026-12-12): the anchor is parsed as published, not copied from the
    price."""
    row = "Sintetika Reprirano;C999996;;;;9,99;NE;;4004148047039;;9,30"
    crawler = BjelovarCrawler()
    products = crawler.parse_csv(SYN_HEADER + "\n" + row, delimiter=";")
    assert len(products) == 1
    assert products[0].price == Decimal("9.99")
    assert products[0].anchor_price == Decimal("9.30")
    # No reference date is published anywhere in the file.
    assert products[0].anchor_price_date is None


# =============================================================================
# FAILURE MODES — robots.txt gate, download failure, broken schema.
# =============================================================================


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
