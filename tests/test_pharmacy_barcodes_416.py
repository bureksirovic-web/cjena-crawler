from decimal import Decimal

import pytest

from common.barcodes import global_ean_key
from crawler.store.farmacia import FarmaciaCrawler
from crawler.store.ljekarnesmz import LjekarnesmzCrawler
from crawler.store.models import Store
from crawler.store.output import price_row, product_row


@pytest.mark.parametrize(
    ("crawler_class", "product_id", "barcode", "name"),
    [
        (FarmaciaCrawler, "C000182", "838989512231", "Neofen"),
        (LjekarnesmzCrawler, "C000080", "385885557426", "Lupocet"),
    ],
)
def test_invalid_pharmacy_gtin_exports_as_chain_local_listing(
    crawler_class: type[FarmaciaCrawler] | type[LjekarnesmzCrawler],
    product_id: str,
    barcode: str,
    name: str,
):
    crawler = crawler_class()
    rows = crawler.parse_csv(
        "sifra;naziv;maloprodajna_cijena;barkod;marka;cijena_za_jedinicu_mjere;"
        "bazna_cijena;jedinica_mjere;neto_kolicina\n"
        f"{product_id};{name};4.25;{barcode};;;;;\n"
        f"VALID;{name} Forte;5.25;3859889425032;;;;;\n"
        f"DEFECT;{name} Extra;;{barcode};;;;;\n",
        delimiter=";",
    )

    invalid, valid = rows
    product = product_row(crawler.CHAIN, invalid)
    assert product["barcode"] == f"{crawler.CHAIN}:{product_id}"
    assert global_ean_key(product["barcode"]) is None
    assert product["name"] == name
    store = Store(
        chain=crawler.CHAIN,
        store_id="001",
        name=crawler.CHAIN,
        store_type="pharmacy",
        city="Osijek",
        street_address="Trg 1",
    )
    price = price_row(store, invalid)
    assert (price["store_id"], price["product_id"], price["price"]) == (
        "001",
        product["product_id"],
        Decimal("4.25"),
    )
    assert product_row(crawler.CHAIN, valid)["barcode"] == "3859889425032"
