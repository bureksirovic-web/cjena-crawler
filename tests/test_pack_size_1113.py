"""Case-format pack sizes — cjena-hr #1113 (S2: sugar case unit price).

Live family trial 2026-12-10: Studenac EAN 3850291049489 "SECER 600*4 g"
sold as a case of 600 sachets of 4 g. The name-size scan matched only the
trailing "4 g" token, publishing a 0.004 kg pack badge and €1,500.00/kg
from €6.00 instead of 2.4 kg and €2.50/kg. The case format "<cases> <sep>
<size> <unit>" must be read as cases × size.

Quoted fixture values from the issue text; the Vrutak row is the second
observed case. No database, no network, no clock.
"""

from __future__ import annotations

from decimal import Decimal

from service.pack_size import QuantityFamily, canonicalise_pack


def test_sugar_case_600x4g_reads_2_4kg() -> None:
    pack = canonicalise_pack("SECER 600*4 g STUDENAC", "0,004", "kg")
    assert pack.trusted is True
    assert pack.family == QuantityFamily.MASS
    assert pack.size == Decimal("2.4")
    # unit price from a €6.00 case: 6.00 / 2.4 = 2.50 €/kg
    size = pack.size
    assert size is not None
    assert Decimal("6.00") / size == Decimal("2.5")


def test_vrutak_case_600_sachets_reads_2_4kg() -> None:
    pack = canonicalise_pack("SECER VRUTAK 600*4 G", "0,004", "kg")
    assert pack.trusted is True
    assert pack.size == Decimal("2.4")


def test_case_format_with_x_separator_and_comma() -> None:
    pack = canonicalise_pack("CAJ 12 x 0,5 L", None, None)
    assert pack.trusted is True
    assert pack.family == QuantityFamily.VOLUME
    assert pack.size == Decimal("6")


def test_case_format_cross_separator_ml() -> None:
    pack = canonicalise_pack("MLIJEKO 6×330 ml", None, None)
    assert pack.trusted is True
    assert pack.size == Decimal("1.98")


def test_plain_size_token_still_wins_without_case_format() -> None:
    pack = canonicalise_pack("SECER 1 KG", "1 KG", "kg")
    assert pack.trusted is True
    assert pack.size == Decimal("1")


def test_unknown_letter_after_case_format_never_guessed() -> None:
    # "2 x 1 m" — "m" is not a known unit alias: no case candidate, and
    # the dimension fall-through must not invent a size.
    pack = canonicalise_pack("CIJEV 2 x 1 m", None, None)
    assert pack.trusted is False
