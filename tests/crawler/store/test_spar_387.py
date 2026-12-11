"""
Tests for the Spar store filename pattern (issue #387).

Since 2026-12-10 Spar prefixes every price-list filename with an 11-digit
company ID (OIB-like) and appends ``_roba_NNNN_``. The old
``ADDRESS_PATTERN`` expected the store type first, so every file was skipped
and the crawler imported 0 stores while exiting 0.

The fixture filename below is the real 2026-12-11 name quoted in the ticket
log. The old-format names are the two documented in
``parse_store_from_filename``; they must keep parsing (no regression).
"""

import pytest

from crawler.store.spar import SparCrawler

# The real filename from the 2026-12-11 crawl log (issue #387 evidence).
NEW_FORMAT_FILENAME = (
    "46108893754_supermarket_rijeka_ul.viktora_cara_emina_10c"
    "_87184_spar_87184_ri_v.c.emina_roba_0589_20261211_0330.csv"
)

# Old-format names documented in the adapter; must still parse after the fix.
OLD_FORMAT_FILENAMES = [
    "hipermarket_zadar_bleiburskih_zrtava_18_8701_interspar_8701_zd_bleib."
    "_0564_20261116_0330.csv",
    "hipermarket_zadar_bleiburskih_zrtava_18_8701_interspar_zadar_0017_"
    "20250518_0330.csv",
]


@pytest.fixture(scope="module")
def crawler():
    return SparCrawler()


def test_new_format_filename_parses(crawler):
    """Today's company-ID-prefixed filename must parse into a store (#387)."""
    store = crawler.parse_store_from_filename(NEW_FORMAT_FILENAME)
    assert store is not None
    assert store.chain == "spar"
    assert store.store_id == "87184"
    assert store.store_type == "supermarket"
    assert store.city == "Rijeka"
    assert store.street_address == "Ul.Viktora Cara Emina 10C"
    assert store.name == "Spar Rijeka"


@pytest.mark.parametrize("filename", OLD_FORMAT_FILENAMES)
def test_old_format_filenames_still_parse(crawler, filename):
    """No regression: pre-2026-12-10 filenames must keep parsing."""
    store = crawler.parse_store_from_filename(filename)
    assert store is not None
    assert store.chain == "spar"
    assert store.store_id == "8701"
    assert store.store_type == "hipermarket"
    assert store.city == "Zadar"
    assert store.street_address == "Bleiburskih Zrtava 18"


def test_nonmatching_filename_returns_none(crawler):
    """The pattern stays scoped: arbitrary names are still rejected."""
    assert crawler.parse_store_from_filename("random.csv") is None
    assert crawler.parse_store_from_filename("12345_tooshort_store_1_1.csv") is None
