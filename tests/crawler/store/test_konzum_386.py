"""
Regression tests for #386: Konzum's price-list CSV changed shape on 2026-12-09.

Three changes broke every crawl since then (the chain was discarded as
"exit 0, no data"):

1. the delimiter switched from "," to ";" (the parser read the whole header
   as a single field and check_columns rejected all required columns);
2. "SIDRENA CIJENA NA 2.5.2025" became "BAZNA CIJENA";
3. a new "EAN BARKOD" column appeared alongside "BARKOD".

The header below is quoted verbatim from the issue's evidence
(crawl-root/logs/2026-12-11/konzum.log). The rows are constructed inline
from that header -- no live data, no scraped bytes beyond this file.
"""

import datetime
from decimal import Decimal

import pytest

from crawler.store.konzum import KonzumCrawler

# Header as published since 2026-12-09 (issue #386 evidence, verbatim).
TODAY_HEADER = (
    "NAZIV PROIZVODA;ŠIFRA PROIZVODA;MARKA PROIZVODA;NETO KOLIČINA;"
    "JEDINICA MJERE;MALOPRODAJNA CIJENA;POSEBAN OBLIK PRODAJE;"
    "CIJENA ZA JEDINICU MJERE;BARKOD;EAN BARKOD;BAZNA CIJENA"
)

# A representative row in today's shape. BARKOD and EAN BARKOD deliberately
# differ so the preference between them is observable.
TODAY_ROW = (
    "Mlijeko cijelo 1l;123456;Konzum;1 l;kom;"
    "1.29;NE;1.29;3800011112223;3850011112224;1.19"
)

# The pre-2026-12-09 shape: comma-delimited, the dated anchor column, no
# EAN BARKOD. Mirrors tests/fixtures/provenance/konzum_sample.csv, with the
# dated "SIDRENA CIJENA NA 2.5.2025" column the adapter expected then.
OLD_HEADER = (
    "MALOPRODAJNA CIJENA,CIJENA ZA JEDINICU MJERE,"
    "SIDRENA CIJENA NA 2.5.2025,NAZIV PROIZVODA,"
    "ŠIFRA PROIZVODA,MARKA PROIZVODA,JEDINICA MJERE,BARKOD"
)
OLD_ROW = "2.50,2.50,2.79,Mlijeko cijelo 1l,10001,Dukat,l,3850102030405"


def parse(text: str):
    [product] = KonzumCrawler().parse_csv(text)
    return product


def test_today_format_parses():
    """The 2026-12-09+ ';' file parses: this was the silent failure."""
    product = parse(TODAY_HEADER + "\n" + TODAY_ROW + "\n")

    assert product.product == "Mlijeko cijelo 1l"
    assert product.product_id == "123456"
    assert product.brand == "Konzum"
    assert product.unit == "kom"
    assert product.price == Decimal("1.29")
    assert product.unit_price == Decimal("1.29")


def test_today_format_maps_ean_barkod_over_barkod():
    """EAN BARKOD is preferred over BARKOD when both are present."""
    product = parse(TODAY_HEADER + "\n" + TODAY_ROW + "\n")

    assert product.barcode == "3850011112224"  # EAN BARKOD, not BARKOD


def test_today_format_accepts_bazna_cijena():
    """BAZNA CIJENA is the anchor price; it carries no date (#386)."""
    product = parse(TODAY_HEADER + "\n" + TODAY_ROW + "\n")

    assert product.anchor_price == Decimal("1.19")
    assert product.anchor_price_date is None


def test_old_comma_format_still_parses():
    """The pre-2026-12-09 ',' format must not regress."""
    product = parse(OLD_HEADER + "\n" + OLD_ROW + "\n")

    assert product.product == "Mlijeko cijelo 1l"
    assert product.product_id == "10001"
    assert product.price == Decimal("2.50")
    assert product.barcode == "3850102030405"
    assert product.anchor_price == Decimal("2.79")
    # The dated column still carries its 2.5.2025 anchor date
    assert product.anchor_price_date == datetime.date(2025, 5, 2).isoformat()


def test_barkod_only_file_still_parses():
    """A file with BARKOD but no EAN BARKOD keeps using BARKOD."""
    header = ";".join(c for c in TODAY_HEADER.split(";") if c != "EAN BARKOD")
    row = ";".join(
        v
        for v, c in zip(TODAY_ROW.split(";"), TODAY_HEADER.split(";"))
        if c != "EAN BARKOD"
    )
    product = parse(header + "\n" + row + "\n")

    assert product.barcode == "3800011112223"


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-v"]))
