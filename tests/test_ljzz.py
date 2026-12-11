"""Tests for the Ljekarne Zagrebačke županije adapter (issue #430).

The guide's failing test pins the ticket's exact seven-row sample of the
chain's legacy ten-column CSV shape; it is reproduced below verbatim. The
real saved files under evidence/ljzz/ (the BIOTEKA legacy file and the
P01 Velika Gorica ROBA file, both fetched 2026-12-11 from the published
index) pin the two column shapes the chain publishes; the network paths
are mocked against the saved index page, so no test touches the network.
"""

import csv
import datetime
from decimal import Decimal
from io import StringIO
from pathlib import Path

import pytest

from crawler.store.base import CrawlerBlocked
from crawler.store.ljzz import LjzzCrawler
from crawler.store.models import Store

FIXTURES = Path(__file__).resolve().parents[1] / "evidence" / "ljzz"

# The ticket's exact sample (issue #430): the chain's legacy ten-column
# header and its first seven rows, verbatim. C004276, C048662 and
# C040420 are the rows the guide pins.
TICKET_SAMPLE = (
    "sifra;naziv;vrsta;maloprodajna_cijena;jedinica_mjere;"
    "cijena_za_jedinicu_mjere;sidrena_cijena;sidrena_cijena_datum;"
    "barkod;dostupnost\n"
    "C004276;ABBOTT FREESTYLE OPTIUM TRAKE  (50) A1;proizvod;34.34;;;;;"
    "5021791988761;nedostupno\n"
    "C048662;ABILAR 10 % MAST ZA RANE 20 G;proizvod;19.17;;;;;;"
    "nedostupno\n"
    "C040420;ABOCA GRINTUSS ADULT SIRUP 128 G;proizvod;9.99;1 KG;78.05;"
    ";;;nedostupno\n"
    "C040421;ABOCA GRINTUSS PED SIRUP 128 G;proizvod;9.99;1 KG;78.05;"
    ";;;nedostupno\n"
    "C039986;ABOCA NEOBIANACID ACID REFL TBL A 14;proizvod;7.96;1 kom;"
    "0.57;;;;nedostupno\n"
    "C037491;ABUXAR FILM TBL 28 X 120 MG;proizvod;18.62;;;;;;"
    "nedostupno\n"
    "C009415;ACEROLA ALK TBL ŽVAK 30 X 180 MG deak;proizvod;9.98;;;;;"
    "5310001217495;nedostupno\n"
)


@pytest.fixture(scope="module")
def crawler():
    return LjzzCrawler()


def raw_rows(text):
    return list(csv.DictReader(StringIO(text), delimiter=";"))


def test_real_csv_preserves_prices_availability_and_sku(crawler):
    """The guide's failing test: the ticket's exact ten-column header and
    seven rows parse to seven products, every row published
    "nedostupno" (available=False), with the pinned prices and barcodes."""
    products = crawler.parse_csv(TICKET_SAMPLE, delimiter=";")
    assert len(products) == 7
    assert all(p.available is False for p in products)

    by_id = {p.product_id: p for p in products}
    assert set(by_id) == {
        "C004276",
        "C048662",
        "C040420",
        "C040421",
        "C039986",
        "C037491",
        "C009415",
    }

    # C004276: full EAN-13 in barkod, price 34.34, unit price falls back.
    p = by_id["C004276"]
    assert p.barcode == "5021791988761"
    assert p.price == Decimal("34.34")
    assert p.unit_price == Decimal("34.34")

    # C048662: no barcode column value, so the synthesized chain code.
    p = by_id["C048662"]
    assert p.barcode == "ljzz:C048662"
    assert p.price == Decimal("19.17")

    # C040420: unit "1 KG", unit price 78.05, price 9.99, no anchor.
    p = by_id["C040420"]
    assert p.unit == "1 KG"
    assert p.unit_price == Decimal("78.05")
    assert p.price == Decimal("9.99")
    assert p.anchor_price is None
    assert p.anchor_price_date is None


def test_chain_constants():
    assert LjzzCrawler.CHAIN == "ljzz"
    assert LjzzCrawler.BASE_URL == "https://shop.ljekarne-zz.hr"
    assert LjzzCrawler.INDEX_URL == "https://shop.ljekarne-zz.hr/ljzz-cjenici/"
    # Polite to the retailer: the guide requires >= 1 s between requests.
    assert LjzzCrawler.REQUEST_DELAY >= 1.0


def test_legacy_shape_preserves_anchor_date_and_availability(crawler):
    """The legacy shape publishes sidrena_cijena_datum (ISO) and
    dostupnost; both are parsed. The ticket sample leaves the reference
    date empty, so it stays None there; a dated row keeps its date."""
    text = (
        "sifra;naziv;vrsta;maloprodajna_cijena;jedinica_mjere;"
        "cijena_za_jedinicu_mjere;sidrena_cijena;sidrena_cijena_datum;"
        "barkod;dostupnost\n"
        "C99901;Sintetika Test;proizvod;5.00;;;10.00;2025-05-02;;"
        "dostupno\n"
    )
    products = crawler.parse_csv(text, delimiter=";")
    assert len(products) == 1
    p = products[0]
    assert p.anchor_price == Decimal("10.00")
    assert p.anchor_price_date == "2025-05-02"
    assert p.available is True
    # No barcode published: synthesized chain code (base contract).
    assert p.barcode == "ljzz:C99901"


def test_keep_row_rejects_missing_malformed_and_zero_prices(crawler):
    """Nonpositive or malformed retail prices are rejected; a valid
    positive price is kept."""
    assert crawler.keep_row({"maloprodajna_cijena": "3.50"})
    assert not crawler.keep_row({"maloprodajna_cijena": "0.00"})
    assert not crawler.keep_row({"maloprodajna_cijena": "0"})
    assert not crawler.keep_row({"maloprodajna_cijena": ""})
    assert not crawler.keep_row({"maloprodajna_cijena": "abc"})
    assert not crawler.keep_row({"maloprodajna_cijena": None})


def test_use_chain_id_for_invalid_gtin_enabled(crawler):
    """The binding implementation decision: invalid or non-GTIN barcode
    column values fall back to the synthesized chain code."""
    assert LjzzCrawler.USE_CHAIN_ID_FOR_INVALID_GTIN is True
    text = (
        "sifra;naziv;vrsta;maloprodajna_cijena;jedinica_mjere;"
        "cijena_za_jedinicu_mjere;sidrena_cijena;sidrena_cijena_datum;"
        "barkod;dostupnost\n"
        "C99902;Sintetika Test;proizvod;5.00;;;;;12864711;nedostupno\n"
    )
    products = crawler.parse_csv(text, delimiter=";")
    assert len(products) == 1
    assert products[0].barcode == "ljzz:C99902"


def test_current_roba_shape_parses(crawler):
    """The current ROBA shape (eleven columns) parses: bazna_cijena is
    the anchor price, the sale flag and ean_barkod are read."""
    text = (
        "naziv;sifra;marka;neto_kolicina;jedinica_mjere;"
        "maloprodajna_cijena;poseban_oblik_prodaje;"
        "cijena_za_jedinicu_mjere;barkod;ean_barkod;bazna_cijena\n"
        "Sintetika ROBA;C99903;;;kom;5.00;NE;;4006381333931;"
        "4006381333931;4.50\n"
    )
    products = crawler.parse_csv(text, delimiter=";")
    assert len(products) == 1
    p = products[0]
    assert p.barcode == "4006381333931"
    assert p.price == Decimal("5.00")
    assert p.anchor_price == Decimal("4.50")
    assert p.anchor_price_date is None


@pytest.mark.parametrize(
    "name",
    [
        "BIOTEKA_MOKRICKA-54-10290-ZAPRESIC_101_001_20261123T125842.CSV",
        "71623616932_P01-PODRUZNICA-VELIKA-GORICA_MATICE-HRVATSKE-5-10410"
        "-VELIKA-GORICA_001_ROBA_001_20261210_0801.CSV",
    ],
)
def test_real_files_parse_without_dropping_rows(crawler, name):
    """Both published column shapes parse every row of the real saved
    files: no zero prices in either file today, so every row is kept."""
    text = (FIXTURES / name).read_text(encoding="utf-8-sig")
    rows = raw_rows(text)
    products = crawler.parse_csv(text, delimiter=";")
    assert len(products) == len(rows)
    assert len(products) > 100  # the files really are price lists


def test_index_page_parses_fixed_pharmacies_only(crawler):
    """The saved index page yields exactly the chain's fixed pharmacies:
    the warehouse (CENTRALNO-SKLADISTE), the mobile pharmacy
    (MOBILNA-LJEKARNA-1) and Bioteka are excluded, the remaining tabs
    (P01-P23, 22 of them) are all present with their published metadata."""
    html = (FIXTURES / "index-20261211.html").read_text(encoding="utf-8")
    entries = crawler.get_index_page(html, datetime.date(2026, 12, 10))
    store_ids = {store.store_id for _url, store, _published in entries}
    assert len(entries) == 22
    # The warehouse (033), mobile pharmacy (060) and Bioteka (101) tabs
    # are excluded before their files are even read.
    assert not any(i in store_ids for i in ("033", "060", "101"))
    assert "P033" not in store_ids
    assert "P060" not in store_ids
    assert "P101" not in store_ids
    # Same-town branches stay distinct: the three Velika Gorica P01-P03
    # branches are separate stores, as are the two Samobor P07/P08.
    assert {"P01", "P02", "P03"} <= store_ids
    assert {"P07", "P08"} <= store_ids
    for _url, store, published in entries:
        assert store.chain == "ljzz"
        assert store.store_type == "pharmacy"
        # The chain publishes no coordinates; never invented (#93).
        assert store.lat is None
        assert store.lon is None
        assert published == datetime.date(2026, 12, 10)


def test_index_page_selects_requested_date_latest_timestamp(crawler):
    """For a date the chain published, the newest timestamp per branch is
    chosen; a date no branch published raises ValueError."""
    html = (FIXTURES / "index-20261211.html").read_text(encoding="utf-8")
    entries = crawler.get_index_page(html, datetime.date(2026, 12, 10))
    # 2026-12-10 is the newest date on the saved page; every entry is it.
    assert all(
        published == datetime.date(2026, 12, 10) for *_rest, published in entries
    )
    with pytest.raises(ValueError, match="No ljzz price list"):
        crawler.get_index_page(html, datetime.date(2026, 12, 11))


def test_index_links_must_be_https_on_the_chain_host(crawler):
    """Only links resolving to exactly shop.ljekarne-zz.hr over HTTPS are
    accepted; an off-chain or plain-HTTP link whose path ends in .CSV is
    rejected before it can be fetched or turned into a store."""
    good = (
        "https://shop.ljekarne-zz.hr/cjenici/71623616932_P01-PODRUZNICA-"
        "VELIKA-GORICA_MATICE-HRVATSKE-5-10410-VELIKA-GORICA_001_ROBA_001"
        "_20261210_0801.CSV"
    )
    evil = (
        "https://evil.example.org/cjenici/71623616932_P01-PODRUZNICA-"
        "VELIKA-GORICA_MATICE-HRVATSKE-5-10410-VELIKA-GORICA_001_ROBA_001"
        "_20261210_0801.CSV"
    )
    plain = good.replace("https://", "http://")

    def pane(tab_id, pane_id, href):
        return (
            f'<button type="button" class="cjenici-tab-btn" role="tab" '
            f'id="apl-cjenici-1-tab-{tab_id}" '
            f'aria-controls="apl-cjenici-1-pane-{pane_id}">p01 - Test</button>'
            f'<div class="cjenici-tab-pane" id="apl-cjenici-1-pane-{pane_id}" '
            f'role="tabpanel" aria-labelledby="apl-cjenici-1-tab-{tab_id}">'
            f'<div class="cjenici-list"><div class="cjenici-item">'
            f'<a class="cjenici-link" href="{href}">x</a>'
            f"</div></div></div>"
        )

    html = pane(4, 4, good) + pane(5, 5, evil) + pane(6, 6, plain)
    entries = crawler.get_index_page(html, datetime.date(2026, 12, 10))
    assert len(entries) == 1
    assert entries[0][0] == good


def test_usluga_files_are_not_product_lists(crawler):
    """The services files (_USLUGA_) publish a different shape without a
    product code and are skipped, like the other chains' services lists."""
    html = (FIXTURES / "index-20261211.html").read_text(encoding="utf-8")
    entries = crawler.get_index_page(html, datetime.date(2026, 12, 10))
    urls = [url for url, _store, _published in entries]
    assert not any("_USLUGA_" in url for url in urls)
    assert all("_ROBA_" in url for url in urls)


def test_iter_stores_marks_chain_incomplete_on_download_failure(crawler, monkeypatch):
    """A branch file that fails to download marks the chain incomplete
    (blocked flag + CrawlerBlocked), the mueller/cakovec pattern; the
    stores yielded before it are kept."""
    entries = [
        (
            "https://shop.ljekarne-zz.hr/cjenici/71623616932_P01-PODRUZNICA-"
            "VELIKA-GORICA_MATICE-HRVATSKE-5-10410-VELIKA-GORICA_001_ROBA_001"
            "_20261210_0801.CSV",
            None,
            datetime.date(2026, 12, 10),
        )
    ]
    # The store object is built by iter_stores' index step; patch
    # get_index to return one entry whose URL download fails.
    store = Store(
        chain="ljzz",
        store_id="001",
        name="Test",
        store_type="pharmacy",
        city="Velika Gorica",
        street_address="Testna 1",
        zipcode="10410",
    )
    monkeypatch.setattr(
        crawler, "get_index", lambda date: [(entries[0][0], store, date)]
    )

    def fail(url, **kwargs):
        raise RuntimeError("site down")

    monkeypatch.setattr(crawler, "fetch_text", fail)
    with pytest.raises(CrawlerBlocked):
        list(crawler.iter_stores(datetime.date(2026, 12, 10)))
    assert crawler.blocked is True


def test_iter_stores_no_files_for_date_is_a_normal_gap(crawler, monkeypatch):
    """No file for the wanted date is a normal gap, not a format break:
    iter_stores yields nothing and does not mark the chain incomplete."""
    monkeypatch.setattr(
        crawler,
        "get_index",
        lambda date: (_ for _ in ()).throw(
            ValueError("No ljzz price list for 2026-12-11")
        ),
    )
    stores = list(crawler.iter_stores(datetime.date(2026, 12, 11)))
    assert stores == []
    assert crawler.blocked is False
