"""Pivac's egg tray notation and legacy NETO evidence (#229)."""

import re
from decimal import Decimal, InvalidOperation


_EGG_NAME = re.compile(r"\bjaj[ae]\b", re.IGNORECASE)
_EGG_ACCESSORY = re.compile(r"\b(?:bez|za)\s+(?:\w+\s+)?jaja\b", re.IGNORECASE)
_TRAY_COUNT = re.compile(
    r"(?<![\d.,/])(\d{1,3})\s*(?:/1(?![\d/])|kom(?:ada?)?\b)", re.IGNORECASE
)


def pivac_egg_tray_count(name: str) -> int | None:
    if _EGG_NAME.search(name) and not _EGG_ACCESSORY.search(name):
        if match := _TRAY_COUNT.search(name):
            return int(match.group(1))
    return None


def is_pivac_piece_placeholder(name: str, quantity: str) -> bool:
    """Distinguish piece prices from *PIVAC tray totals encoded as count/100."""
    count = pivac_egg_tray_count(name)
    if count is None:
        return False
    try:
        value = Decimal(quantity.replace(",", "."))
    except InvalidOperation:
        return False
    return (
        value.is_finite()
        and 0 < value < 1
        and not (count >= 2 and "pivac" in name.casefold() and value * 100 == count)
    )
