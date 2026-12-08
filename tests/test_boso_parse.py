"""Tests for BosoCrawler.parse_store_from_option (cjena-crawler, cjena-hr#77).

The parser used to map dropdown-option parts positionally from the LEFT with
a fixed 4-part expectation. The 5-part option seen in the live dropdown,

    'minimarket, NASELJE A. HEBRANGA, BLOK 4, Slavonski Brod, SB-SENA'

mis-parsed to city='BLOK 4' (a block token) and store_code='Slavonski Brod'
(a city name), silently dropping the true code 'SB-SENA'. The fix anchors
from the RIGHT: the store code is the last part, the city the second-to-last,
and any middle parts are address continuations. 4-part options keep their
old output byte-identically.

All inputs are fixture strings; no network, no database.
"""

import logging

import pytest

from crawler.store.boso import BosoCrawler


def test_four_part_option_old_behavior_preserved():
    """The parser's own docstring example must parse exactly as before."""
    crawler = BosoCrawler()
    option = "supermarket, M.J.ZAGORKE BB, Slavonski brod, SB-ZVEČEVO"
    assert crawler.parse_store_from_option(option) == {
        "store_type": "supermarket",
        "street_address": "M.J.ZAGORKE BB",
        "city": "Slavonski brod",
        "store_code": "SB-ZVEČEVO",
        "option_value": option,
    }


def test_five_part_option_right_anchored():
    """The 5-part option must yield the TRUE city and store code (cjena-hr#77)."""
    crawler = BosoCrawler()
    option = "minimarket, NASELJE A. HEBRANGA, BLOK 4, Slavonski Brod, SB-SENA"
    result = crawler.parse_store_from_option(option)
    assert result == {
        "store_type": "minimarket",
        "street_address": "NASELJE A. HEBRANGA, BLOK 4",
        "city": "Slavonski Brod",
        "store_code": "SB-SENA",
        "option_value": option,
    }
    # Explicit guards against the old left-anchored misparse.
    assert result["city"] != "BLOK 4"
    assert result["store_code"] != "Slavonski Brod"


@pytest.mark.parametrize(
    "option",
    [
        "1",  # placeholder line seen in the live dropdown
        "minimarket, NASELJE A. HEBRANGA",  # 2 parts
    ],
)
def test_fewer_than_four_parts_returns_none_with_warning(option, caplog):
    """Short options are rejected with a warning, same as before the fix."""
    crawler = BosoCrawler()
    with caplog.at_level(logging.WARNING, logger="crawler.store.boso"):
        assert crawler.parse_store_from_option(option) is None
    assert f"Invalid store option format: {option}" in caplog.text
