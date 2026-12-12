"""Tests for the Ljekarna Rijeka adapter (issue #440).

The parser test runs against a REAL published fragment: the first complete
<Proizvod> of the branch-3 price list (Cambierijeva 11, P-2), captured from
the chain's own file on 2026-12-12 and saved under
evidence/ljekarna-rijeka/sample.xml with its UTF-8 BOM preserved. The maps
are pinned to what the chain actually publishes: PascalCase tags, prices
with a dot decimal separator, the SidrenaCijena anchor (NN 132/2026), the
Dostupnost availability flag (NN 101/2026) and the PosebanOblikProdaje
DA/NE sale flag. No test touches the network.
"""

import datetime
from decimal import Decimal
from pathlib import Path

import pytest

from crawler.store.ljekarna_rijeka import LjekarnaRijekaCrawler

FIXTURES = Path(__file__).resolve().parents[1] / "evidence" / "ljekarna-rijeka"
SAMPLE_FILE = FIXTURES / "sample.xml"
INDEX_FILE = FIXTURES / "index.html"


@pytest.fixture(scope="module")
def crawler():
    return LjekarnaRijekaCrawler()


def test_chain_and_index_url():
    assert LjekarnaRijekaCrawler.CHAIN == "ljekarna_rijeka"
    assert LjekarnaRijekaCrawler.BASE_URL == "https://ljekarna-rijeka.hr"
    assert LjekarnaRijekaCrawler.INDEX_URL == "https://ljekarna-rijeka.hr/cjenik/"


def test_real_xml_rijeka_3(crawler):
    """The first real <Proizvod> of the branch-3 list parses to the exact
    published values: Sifra -> product_id, Naziv -> product, Marka -> brand,
    JedinicaMjere -> unit, MaloprodajnaCijena -> price, SidrenaCijena ->
    anchor_price, Barkod -> barcode, Dostupnost=nedostupno -> available
    False, PosebanOblikProdaje=NE -> not on special (special_price None)."""
    content = SAMPLE_FILE.read_bytes()
    products = crawler.parse_xml_content(content)
    assert len(products) == 1
    product = products[0]
    assert product.product_id == "48765"
    assert product.product == "10 HDA Royal kr. hid.50ml Radošević"
    assert product.brand == "Njega lica"
    assert product.unit == "kom"
    assert product.price == Decimal("52.58")
    assert product.anchor_price == Decimal("52.58")
    assert product.barcode == "3859893471032"
    assert product.available is False
    # PosebanOblikProdaje is NE: no special price, no special-sale name.
    assert product.special_price is None
    assert product.special_sale_type is None
    # Unit price is not published; the base fallback sets it to the price.
    assert product.unit_price == Decimal("52.58")


def test_index_page_selects_all_published_branches(crawler):
    """The saved index page selects the six published branches (P-2..P-7),
    the headquarters is not a feed, and the single malformed link — the one
    that carries the file name in the host position — is recovered under
    /wp-content/cjenici/ on the chain's own HTTPS host. Offline: this reads
    the saved index page, it never touches the network."""
    html = INDEX_FILE.read_text(encoding="utf-8")
    entries = crawler.get_index_page(html, datetime.date(2026, 12, 12))

    assert len(entries) == 6
    store_ids = {store.store_id for _url, store, _pub in entries}
    assert store_ids == {"P-2", "P-3", "P-4", "P-5", "P-6", "P-7"}

    # Every selected list carries the chain's publication date.
    assert {pub for _url, _store, pub in entries} == {datetime.date(2026, 11, 17)}

    # The malformed branch P-3 link is recovered onto the chain's own HTTPS
    # host under the published file directory (not dropped, not left off-host).
    p3 = next(store for _url, store, _pub in entries if store.store_id == "P-3")
    p3_url = next(url for url, store, _pub in entries if store.store_id == "P-3")
    assert p3_url.startswith(crawler.BASE_URL + crawler.FILE_DIR)
    assert p3_url.startswith("https://ljekarna-rijeka.hr/")
    assert p3.store_id == "P-3"
    assert p3.city == "Rijeka"
    assert p3.street_address == "Zametska 44"


def test_index_page_before_publication_raises(crawler):
    """A date earlier than every publication is a normal empty gap: the
    index raises ValueError and the crawl yields no stores (the daily
    completeness gate reports it), rather than fetching another day."""
    html = INDEX_FILE.read_text(encoding="utf-8")
    with pytest.raises(ValueError):
        crawler.get_index_page(html, datetime.date(2026, 11, 1))
