"""Tests for the Istarske ljekarne adapter (issue #971).

Parser tests run against the REAL published files under
evidence/istarske-971/ (downloaded 2026-12-09 from
https://www.istarske-ljekarne.hr/cjenik/), so the maps are pinned to what
the chain actually publishes. Two file schemas are covered:

* the NN schema shared with Ljekarne Srce (ljekarna-centar fixture):
  bazna_cijena anchor with no reference date, no availability column;
* the Vodnjan variant (ljekarna-vodnjan fixture): sidrena_cijena anchor
  with a per-row sidrena_cijena_datum, and a dostupnost availability
  column (dostupno/nedostupno).

The index-page and network paths are mocked; no test touches the network.
"""

import csv
import datetime
from decimal import Decimal
from io import StringIO
from pathlib import Path

import pytest

from crawler.store.base import CrawlerBlocked
from crawler.store.istarske import IstarskeCrawler

FIXTURES = Path(__file__).resolve().parents[1] / "evidence" / "istarske-971"

STD_FIXTURE = "ljekarna-centar-083302573_roba_20261209.csv"
VAR_FIXTURE = "ljekarna-vodnjan-083902570_roba_20261209.csv"
INDEX_FIXTURE = "index_20261209.html"
XML_FIXTURE = "ljekarna-vodnjan-083902570_roba_excerpt.xml"


@pytest.fixture(scope="module")
def crawler():
    return IstarskeCrawler()


def raw_rows(name):
    text = (FIXTURES / name).read_text(encoding="utf-8")
    return list(csv.DictReader(StringIO(text), delimiter=";"))


def test_chain_and_index_url():
    assert IstarskeCrawler.CHAIN == "istarske"
    assert IstarskeCrawler.INDEX_URL == "https://www.istarske-ljekarne.hr/cjenik/"


# --- real-file parsing: the NN schema (twelve branches) -----------------


def test_std_real_file_parses_every_row(crawler):
    """Every row of the real Centar file parses; the chain publishes no
    zero-price rows today, so nothing is dropped."""
    rows = raw_rows(STD_FIXTURE)
    products = crawler.parse_csv(
        (FIXTURES / STD_FIXTURE).read_text(encoding="utf-8"), delimiter=";"
    )
    n_zero = sum(1 for r in rows if Decimal(r["maloprodajna_cijena"]) == 0)
    assert len(products) == len(rows) - n_zero
    assert len(products) > 9000  # the file really is a full price list


def test_std_price_matches_the_published_value(crawler):
    rows = raw_rows(STD_FIXTURE)
    products = crawler.parse_csv(
        (FIXTURES / STD_FIXTURE).read_text(encoding="utf-8"), delimiter=";"
    )
    assert len(products) == len(rows)
    for row, product in zip(rows, products):
        assert product.price == Decimal(row["maloprodajna_cijena"])
        assert product.price > 0


def test_std_product_id_and_name_from_file(crawler):
    rows = raw_rows(STD_FIXTURE)
    products = crawler.parse_csv(
        (FIXTURES / STD_FIXTURE).read_text(encoding="utf-8"), delimiter=";"
    )
    assert [p.product_id for p in products] == [r["sifra"] for r in rows]
    assert [p.product for p in products] == [r["naziv"].strip() for r in rows]


def test_std_anchor_has_no_date(crawler):
    """bazna_cijena is the NN 132/2026 base price; the header states no
    reference date, so anchor_price_date stays None on every row."""
    products = crawler.parse_csv(
        (FIXTURES / STD_FIXTURE).read_text(encoding="utf-8"), delimiter=";"
    )
    assert all(p.anchor_price is not None for p in products)
    assert all(p.anchor_price_date is None for p in products)


def test_std_has_no_availability_column(crawler):
    """The NN schema publishes no availability column, so available stays
    None (absent must not be read as "unavailable")."""
    products = crawler.parse_csv(
        (FIXTURES / STD_FIXTURE).read_text(encoding="utf-8"), delimiter=";"
    )
    assert all(p.available is None for p in products)


# --- real-file parsing: the Vodnjan variant -----------------------------


def test_var_real_file_parses_every_row(crawler):
    rows = raw_rows(VAR_FIXTURE)
    products = crawler.parse_csv(
        (FIXTURES / VAR_FIXTURE).read_text(encoding="utf-8"), delimiter=";"
    )
    n_zero = sum(1 for r in rows if Decimal(r["maloprodajna_cijena"]) == 0)
    assert len(products) == len(rows) - n_zero
    assert len(products) > 14000


def test_var_availability_from_dostupnost(crawler):
    """dostupnost drives the NN 101/2026 availability flag; the real file
    publishes both values."""
    rows = raw_rows(VAR_FIXTURE)
    products = crawler.parse_csv(
        (FIXTURES / VAR_FIXTURE).read_text(encoding="utf-8"), delimiter=";"
    )
    assert len(products) == len(rows)
    n_true = sum(1 for p in products if p.available is True)
    n_false = sum(1 for p in products if p.available is False)
    assert n_true > 0 and n_false > 0
    assert n_true + n_false == len(products)
    for row, product in zip(rows, products):
        assert product.available is (row["dostupnost"] == "dostupno")


def test_var_anchor_date_from_row(crawler):
    """sidrena_cijena_datum is the per-row anchor reference date (ISO);
    rows that publish it carry the date, rows that don't carry None."""
    rows = raw_rows(VAR_FIXTURE)
    products = crawler.parse_csv(
        (FIXTURES / VAR_FIXTURE).read_text(encoding="utf-8"), delimiter=";"
    )
    dated = [p for p in products if p.anchor_price_date is not None]
    assert len(dated) > 0
    for row, product in zip(rows, products):
        published = row["sidrena_cijena_datum"].strip()
        if published:
            assert product.anchor_price_date == published
        else:
            assert product.anchor_price_date is None


# --- barcode preference (measured rule, see the class docstring) --------


def test_barcode_prefers_ean_over_barkod(crawler):
    """Where ean_barkod carries a value it wins, even when barkod also
    carries a (shortened) value."""
    row = {
        "naziv": "ACIPAN TBL 28x20mg",
        "sifra": "C002650",
        "marka": "SANDOZ",
        "neto_kolicina": "",
        "jedinica_mjere": "",
        "maloprodajna_cijena": "2.75",
        "poseban_oblik_prodaje": "",
        "cijena_za_jedinicu_mjere": "",
        "barkod": "989512200",
        "ean_barkod": "3838989512200",
        "bazna_cijena": "2.75",
    }
    assert crawler.parse_csv_row(row).barcode == "3838989512200"


def test_barcode_falls_back_to_barkod(crawler):
    """Rows whose ean_barkod is empty read barkod instead."""
    row = {
        "naziv": "TEST",
        "sifra": "C000001",
        "marka": "",
        "neto_kolicina": "",
        "jedinica_mjere": "",
        "maloprodajna_cijena": "5.00",
        "poseban_oblik_prodaje": "",
        "cijena_za_jedinicu_mjere": "",
        "barkod": "768455087716",
        "ean_barkod": "",
        "bazna_cijena": "5.00",
    }
    assert crawler.parse_csv_row(row).barcode == "768455087716"


def test_barcode_synthesized_when_neither(crawler):
    """Rows with no barcode get the synthesized istarske:<sifra> code."""
    row = {
        "naziv": "TEST",
        "sifra": "C019587",
        "marka": "",
        "neto_kolicina": "",
        "jedinica_mjere": "",
        "maloprodajna_cijena": "12.05",
        "poseban_oblik_prodaje": "",
        "cijena_za_jedinicu_mjere": "",
        "barkod": "",
        "ean_barkod": "",
        "bazna_cijena": "12.05",
    }
    assert crawler.parse_csv_row(row).barcode == "istarske:C019587"


def test_std_real_file_barcode_rule_holds(crawler):
    """On the real Centar file the rule holds row by row: the parsed
    barcode is ean_barkod when present, else barkod, else the synthesis."""
    rows = raw_rows(STD_FIXTURE)
    products = crawler.parse_csv(
        (FIXTURES / STD_FIXTURE).read_text(encoding="utf-8"), delimiter=";"
    )
    assert len(products) == len(rows)

    def clean(value):
        # The base strips quotes from the barcode (some published values
        # carry a leading apostrophe as an Excel text marker); the
        # preference itself is decided on the cleaned value.
        return value.replace('"', "").replace("'", "").strip()

    for row, product in zip(rows, products):
        ean = clean(row["ean_barkod"])
        barkod = clean(row["barkod"])
        if ean:
            expected = ean
        elif barkod:
            expected = barkod
        else:
            expected = f"istarske:{row['sifra']}"
        assert product.barcode == expected


# --- XML fallback -------------------------------------------------------


def test_xml_excerpt_parses(crawler):
    """The XML mirror of a Vodnjan list parses through the same maps."""
    content = (FIXTURES / XML_FIXTURE).read_bytes()
    products = crawler.parse_xml_content(content)
    assert len(products) == 3
    # The first two rows publish an anchor with a date; the third publishes
    # no anchor at all, which stays None.
    assert products[0].anchor_price_date == "2026-09-10"
    assert products[2].anchor_price is None
    assert products[2].anchor_price_date is None


def test_load_items_falls_back_to_xml_when_csv_fails(monkeypatch):
    """The CSV-to-XML fallback itself: when the CSV fetch fails for any
    reason the XML mirror is fetched and its products are returned. The
    XML side is the real Vodnjan excerpt, so the fallback yields the
    same three products test_xml_excerpt_parses checks."""
    crawler = IstarskeCrawler()
    xml_bytes = (FIXTURES / XML_FIXTURE).read_bytes()
    tried = []

    def broken_csv(url, **kw):
        tried.append(url)
        raise OSError("CSV fetch failed")

    def xml_mirror(url, fp, attempts=None):
        tried.append(url)
        fp.write(xml_bytes)

    monkeypatch.setattr(crawler, "fetch_text", broken_csv)
    monkeypatch.setattr(crawler, "fetch_binary", xml_mirror)
    products = crawler._load_items(
        "https://www.istarske-ljekarne.hr/cjenik/x/roba.csv",
        "https://www.istarske-ljekarne.hr/cjenik/x/roba.xml",
    )
    assert products is not None
    assert len(products) == 3
    assert tried == [
        "https://www.istarske-ljekarne.hr/cjenik/x/roba.csv",
        "https://www.istarske-ljekarne.hr/cjenik/x/roba.xml",
    ]


def test_load_items_returns_none_when_both_formats_fail(monkeypatch):
    """When the CSV and the XML both fail the branch yields None: the
    caller skips that branch and the chain is not lost."""
    crawler = IstarskeCrawler()

    def broken(url, *args, **kw):
        raise OSError("unreachable")

    monkeypatch.setattr(crawler, "fetch_text", broken)
    monkeypatch.setattr(crawler, "fetch_binary", broken)
    assert (
        crawler._load_items(
            "https://www.istarske-ljekarne.hr/cjenik/x/roba.csv",
            "https://www.istarske-ljekarne.hr/cjenik/x/roba.xml",
        )
        is None
    )


def test_load_items_blocked_propagates_without_xml(monkeypatch):
    """CrawlerBlocked on the CSV is not swallowed by the fallback: it
    propagates and the XML mirror is never fetched."""
    crawler = IstarskeCrawler()
    tried = []

    def blocked(url, *args, **kw):
        tried.append(url)
        raise CrawlerBlocked("upstream refusing")

    monkeypatch.setattr(crawler, "fetch_text", blocked)
    monkeypatch.setattr(crawler, "fetch_binary", blocked)
    with pytest.raises(CrawlerBlocked):
        crawler._load_items(
            "https://www.istarske-ljekarne.hr/cjenik/x/roba.csv",
            "https://www.istarske-ljekarne.hr/cjenik/x/roba.xml",
        )
    assert tried == ["https://www.istarske-ljekarne.hr/cjenik/x/roba.csv"]


def test_missing_required_column_raises(crawler):
    text = "naziv;sifra\nA;1\n"
    with pytest.raises(ValueError, match="Missing required column"):
        crawler.parse_csv(text, delimiter=";")


# --- row filters --------------------------------------------------------


def test_zero_price_row_is_skipped(crawler):
    """Rows the chain publishes without a price (0.00) are not for sale;
    keep_row skips them. No branch publishes one today; the rule is armed
    as Ljekarne Srce's."""
    gift = {
        "naziv": "GAZA SWAB ADA 1m a 50",
        "sifra": "C023017",
        "marka": "",
        "neto_kolicina": "",
        "jedinica_mjere": "",
        "maloprodajna_cijena": "0.00",
        "cijena_za_jedinicu_mjere": "",
        "barkod": "",
        "ean_barkod": "",
        "bazna_cijena": "",
    }
    assert crawler.keep_row(gift) is False
    assert crawler.keep_row({**gift, "maloprodajna_cijena": "1.00"}) is True


def test_sale_flag_sets_special_price(crawler):
    """The DA/NE sale flag (poseban_oblik_prodaje) with no separate sale
    price column: on sale rows the published price is stored as both the
    regular and the special price (issue #37 shape). The chain publishes
    the flag empty so far, so the mechanism is tested here and armed for
    when values appear."""
    base = {
        "naziv": "A",
        "sifra": "1",
        "marka": "M",
        "neto_kolicina": "",
        "jedinica_mjere": "",
        "maloprodajna_cijena": "50.00",
        "cijena_za_jedinicu_mjere": "",
        "barkod": "1",
        "ean_barkod": "",
        "bazna_cijena": "60.00",
    }
    off = crawler.parse_csv_row({**base, "poseban_oblik_prodaje": "ne"})
    assert off.special_price is None
    on = crawler.parse_csv_row({**base, "poseban_oblik_prodaje": "da"})
    assert on.special_price == Decimal("50.00")
    assert on.price == Decimal("50.00")


# --- index page (mocked) ------------------------------------------------


def test_get_index_returns_all_thirteen_stores(monkeypatch):
    crawler = IstarskeCrawler()
    html = (FIXTURES / INDEX_FIXTURE).read_text(encoding="utf-8")
    monkeypatch.setattr(crawler, "fetch_text", lambda url, **kw: html)
    entries = crawler.get_index(datetime.date(2026, 12, 9))
    assert len(entries) == 13
    for csv_url, xml_url, store, published in entries:
        assert csv_url.endswith("/roba.csv")
        assert xml_url.endswith("/roba.xml")
        assert store.chain == "istarske"
        assert store.store_type == "pharmacy"
        assert store.city and store.zipcode and store.street_address
        # The store ID is the branch slug from the URL.
        assert store.store_id in csv_url
        # Every list is published on or before the wanted date.
        assert published <= datetime.date(2026, 12, 9)


def test_get_index_store_metadata(monkeypatch):
    crawler = IstarskeCrawler()
    html = (FIXTURES / INDEX_FIXTURE).read_text(encoding="utf-8")
    monkeypatch.setattr(crawler, "fetch_text", lambda url, **kw: html)
    entries = crawler.get_index(datetime.date(2026, 12, 9))
    by_id = {store.store_id: store for _c, _x, store, _p in entries}
    centar = by_id["ljekarna-centar-083302573"]
    assert centar.name == "Ljekarna Centar"
    assert centar.city == "Pula"
    assert centar.zipcode == "52100"
    assert centar.street_address == "Giardini 14"


def test_get_index_picks_archive_for_past_date(monkeypatch):
    """For a date before the current list's validity start, the newest
    archive file published on or before the date is chosen."""
    crawler = IstarskeCrawler()
    html = (FIXTURES / INDEX_FIXTURE).read_text(encoding="utf-8")
    monkeypatch.setattr(crawler, "fetch_text", lambda url, **kw: html)
    entries = crawler.get_index(datetime.date(2026, 12, 7))
    assert len(entries) == 13
    # Twelve branches republished on 07.12; their archive file names carry
    # that date. (Vodnjan's current list is older, 01.12, so it stays.)
    archive = [e for e in entries if "/arhiva/" in e[0]]
    assert len(archive) == 12
    for csv_url, _xml, _store, published in archive:
        assert published == datetime.date(2026, 12, 7)
        assert "roba-20261207-" in csv_url


def test_get_index_raises_when_date_not_published(monkeypatch):
    crawler = IstarskeCrawler()
    html = (FIXTURES / INDEX_FIXTURE).read_text(encoding="utf-8")
    monkeypatch.setattr(crawler, "fetch_text", lambda url, **kw: html)
    with pytest.raises(ValueError, match="No price list found"):
        crawler.get_index(datetime.date(2026, 11, 1))


# --- Luna review fixes (PR #210) -----------------------------------------


def test_uppercase_csv_suffix_is_accepted(monkeypatch):
    """A branch that publishes its links with an uppercase .CSV suffix
    is not dropped; its current and historical price lists are still
    found (Luna finding 1)."""
    crawler = IstarskeCrawler()
    html = (FIXTURES / INDEX_FIXTURE).read_text(encoding="utf-8")
    upper = html.replace('.csv"', '.CSV"')
    monkeypatch.setattr(crawler, "fetch_text", lambda url, **kw: upper)
    entries = crawler.get_index(datetime.date(2026, 12, 9))
    assert len(entries) == 13
    assert all(csv_url.upper().endswith(".CSV") for csv_url, _x, _s, _p in entries)
    # For a date before the current list's validity start the archive
    # file is chosen; its uppercase suffix must match too.
    past = crawler.get_index(datetime.date(2026, 12, 7))
    archive = [e for e in past if "/arhiva/" in e[0]]
    assert len(archive) == 12
    assert all(url.upper().endswith(".CSV") for url, _x, _s, _p in archive)


def test_off_chain_links_are_rejected(monkeypatch):
    """Links that do not point at the chain's own HTTPS host are
    rejected before they can be fetched or turned into a store (Luna
    finding 2): with every list link off-chain no store remains."""
    crawler = IstarskeCrawler()
    html = (FIXTURES / INDEX_FIXTURE).read_text(encoding="utf-8")
    hostile = html.replace(
        "https://www.istarske-ljekarne.hr/cjenik/", "https://evil.example/cjenik/"
    )
    monkeypatch.setattr(crawler, "fetch_text", lambda url, **kw: hostile)
    with pytest.raises(ValueError, match="No price list found"):
        crawler.get_index(datetime.date(2026, 12, 9))


def test_one_off_chain_card_is_skipped(monkeypatch):
    """A single compromised card is dropped while the other twelve
    branches are kept (Luna finding 2)."""
    crawler = IstarskeCrawler()
    html = (FIXTURES / INDEX_FIXTURE).read_text(encoding="utf-8")
    slug = "ljekarna-vodnjan-083902570"
    hostile = html.replace(
        f"https://www.istarske-ljekarne.hr/cjenik/{slug}/",
        f"https://evil.example/cjenik/{slug}/",
    )
    monkeypatch.setattr(crawler, "fetch_text", lambda url, **kw: hostile)
    entries = crawler.get_index(datetime.date(2026, 12, 9))
    assert len(entries) == 12
    assert all(store.store_id != slug for _c, _x, store, _p in entries)


def test_is_chain_url(crawler):
    """The host validation accepts only HTTPS on the chain's own host,
    with or without www, and rejects everything else."""
    assert crawler._is_chain_url("https://www.istarske-ljekarne.hr/cjenik/x/roba.csv")
    assert crawler._is_chain_url("https://istarske-ljekarne.hr/cjenik/x/roba.csv")
    assert not crawler._is_chain_url(
        "http://www.istarske-ljekarne.hr/cjenik/x/roba.csv"
    )
    assert not crawler._is_chain_url("https://evil.example/roba.csv")
    # A suffix trick on the host name must not pass.
    assert not crawler._is_chain_url("https://www.istarske-ljekarne.hr.evil.example/x")
    # A relative URL carries no host at all.
    assert not crawler._is_chain_url("/cjenik/x/roba.csv")


def test_card_store_rejects_off_chain_url(crawler):
    """The store ID is derived from the CSV URL, so an off-chain URL
    yields no store (Luna finding 2)."""
    from bs4 import BeautifulSoup

    card = BeautifulSoup(
        '<section class="ilj-card"><h2 class="ilj-name">X</h2></section>',
        "html.parser",
    ).select_one("section")
    good = "https://www.istarske-ljekarne.hr/cjenik/branch-1/roba.csv"
    evil = "https://evil.example/cjenik/branch-1/roba.csv"
    plain = "http://www.istarske-ljekarne.hr/cjenik/branch-1/roba.csv"
    assert crawler._card_store(card, good) is not None
    assert crawler._card_store(card, evil) is None
    assert crawler._card_store(card, plain) is None


@pytest.mark.filterwarnings("ignore::RuntimeWarning")  # runpy re-import notice
def test_main_block_empty_stores_does_not_crash(monkeypatch, capsys):
    """The __main__ block must not raise IndexError when no stores come
    back (Luna finding 3)."""
    import runpy

    from crawler.store.base import BaseCrawler

    # An index page without cards yields no stores for the date.
    monkeypatch.setattr(
        BaseCrawler, "fetch_text", lambda self, url, **kw: "<html></html>"
    )
    runpy.run_module("crawler.store.istarske", run_name="__main__")
    assert "No stores returned." in capsys.readouterr().out


@pytest.mark.filterwarnings("ignore::RuntimeWarning")  # runpy re-import notice
def test_main_block_empty_items_does_not_crash(monkeypatch, capsys):
    """The __main__ block must not raise IndexError when the first store
    carries no products (Luna finding 3)."""
    import runpy

    from crawler.store.base import BaseCrawler

    html = (FIXTURES / INDEX_FIXTURE).read_text(encoding="utf-8")
    # A header with every required column but no data rows: the stores
    # are yielded, each with an empty items list.
    header_only = "naziv;sifra;maloprodajna_cijena;bazna_cijena;barkod\n"

    def fake_fetch(self, url, **kw):
        if url == IstarskeCrawler.INDEX_URL:
            return html
        return header_only

    monkeypatch.setattr(BaseCrawler, "fetch_text", fake_fetch)
    runpy.run_module("crawler.store.istarske", run_name="__main__")
    out = capsys.readouterr().out
    # Either guard message proves the block ran to completion without
    # an IndexError; the items message is the one this fixture reaches.
    assert "No stores returned." in out or "No products in the first store." in out


def test_iter_stores_stamps_published_date(monkeypatch):
    """Each product carries the publication date of the list it came from
    (per-price provenance, issue #581); the index supplies it, the file
    does not."""
    from crawler.store.models import Product

    crawler = IstarskeCrawler()
    html = (FIXTURES / INDEX_FIXTURE).read_text(encoding="utf-8")
    monkeypatch.setattr(crawler, "fetch_text", lambda url, **kw: html)

    def fake_load(csv_url, xml_url):
        return [
            Product(
                product="A",
                product_id="1",
                brand="",
                quantity="",
                unit="",
                price=Decimal("1.00"),
                unit_price=Decimal("1.00"),
                barcode="istarske:1",
                category="",
            )
        ]

    monkeypatch.setattr(crawler, "_load_items", fake_load)
    expected = {
        store.store_id: published
        for _c, _x, store, published in crawler.get_index(datetime.date(2026, 12, 9))
    }
    stores = list(crawler.iter_stores(datetime.date(2026, 12, 9)))
    assert len(stores) == 13
    for store in stores:
        assert len(store.items) == 1
        assert store.items[0].published_date == expected[store.store_id]


# ci re-trigger 2026-12-09 (PR #210; empty commit 53e2f72 did not fire pull_request synchronize)
