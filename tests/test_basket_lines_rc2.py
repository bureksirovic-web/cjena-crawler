"""RC2-T2c tests — wet-wipes exclusion must catch every vlažn* inflection.

Issue #353 (cjena-hr#1502 defect 2, epic cjena-crawler#265): the owner bought
"BI HOME MINI VLAŽANI TOALETNI PAPIR 10/1" as toilet paper because the
basket-side exclusion list ("vl vlazni vlazne maramice") missed the inflected
"VLAŽANI", so wet wipes passed `_passes_accessory_guard` and won as the
cheapest "toaletni papir" candidate.

Offline by construction: pure guard tests, no DB, no HTTP.
"""

from __future__ import annotations

import service.basket_lines as bl


def test_wet_wipes_inflected_vlazani_excluded():
    # Bug #353 fixture: before the fix this returned True and wet wipes won
    # as cheapest for "toaletni papir".
    assert (
        bl._passes_accessory_guard(
            "BI HOME MINI VLAŽANI TOALETNI PAPIR 10/1", "toaletni papir"
        )
        is False
    )


def test_wet_wipes_exact_vlazni_excluded():
    # Regression guard: the exact form the old exclusion list caught must
    # stay excluded after the stem change.
    assert (
        bl._passes_accessory_guard(
            "BI HOME MINI VLAŽNI TOALETNI PAPIR 10/1", "toaletni papir"
        )
        is False
    )


def test_dry_roll_passes():
    assert bl._passes_accessory_guard("TOALETNI PAPIR 8 KOM", "toaletni papir") is True


def test_other_wet_wipe_wordings_stay_excluded():
    assert bl._passes_accessory_guard("VLAŽNE MARAMICE", "toaletni papir") is False
    assert bl._passes_accessory_guard("VL VLAŽNI", "toaletni papir") is False


def test_vlazn_stem_scoped_to_toaletni_papir():
    # The vlazn stem demotes wet wipes only for "toaletni papir"; the same
    # name must not be excluded for an unrelated query.
    assert bl._passes_accessory_guard("VLAŽNE MARAMICE", "ulje") is True
