"""Tests for the stored-row data repair path (cjena-crawler, cjena-hr#875).

#814's fix (crawler PR #157, merged) repairs the boso feed at crawl time.
Rows already stored in the demo DB before that fix still carry the mojibake
(~58 boso chain_products rows, all created 2026-12-06; e.g. EAN 3859888112049
stored as 'ŠEÆER KRIST 1 kg VIRO'). The one-time live repair reuses the same
pure function ``crawler.store.boso.repair_cp1252_misread`` on the stored text.

These tests pin the two properties #875's live-window runbook depends on,
text-level only (no database, no network):

1. every known mojibake sequence maps back to the correct Croatian letter;
2. the function is idempotent — ``repair(repair(x)) == repair(x)`` — so the
   repair is safe to re-run after any future crawl (the #814 report's
   "no-op on already-correct names" claim).

The stored-row fixtures are verbatim from the rows measured in the demo DB
by the fix-814 lane and cited in cjena-hr#875, not invented prose.
"""

import pytest

from crawler.store.boso import CP1252_MISREAD, repair_cp1252_misread

# Mojibake sequences measured in the demo DB / live feed by the fix-814 lane
# and cited in cjena-hr#875, verbatim (left) and their correct Croatian form
# (right). 'ŠEÆER KRIST 1 kg VIRO' is the issue's EAN 3859888112049 example.
STORED_ROW_FIXTURES = [
    ("ŠEÆER KRIST 1 kg VIRO", "ŠEĆER KRIST 1 kg VIRO"),
    ("PIÆE FANTA", "PIĆE FANTA"),
    ("BOŽIÆ ZVIJEZDE 7,5 cm 6/1 ZLAT.2", "BOŽIĆ ZVIJEZDE 7,5 cm 6/1 ZLAT.2"),
    ("SVIJEÆA ROÐENDAN", "SVIJEĆA ROĐENDAN"),  # Æ and Ð in one stored row
    ("IGRAÈ KAMION FARMA GQS201425", "IGRAČ KAMION FARMA GQS201425"),
    ("ÈOKOL MILKA 100 g KARAMELA PUNJ", "ČOKOL MILKA 100 g KARAMELA PUNJ"),
    ("KOŠARICA PLET.OKR.SMEÐA 23x9 cm", "KOŠARICA PLET.OKR.SMEĐA 23x9 cm"),
]

# Correct stored rows from the same outputs: contain Ć/Č/Đ/Š/Ž (and lowercase
# ć/š/đ) but none of the six misread characters, so they must pass through.
CLEAN_FIXTURES = [
    "ŠEĆER KRIST 1 kg VIRO",
    "PIĆE FANTA 330 ml LIM.",
    "BOŽIĆ ZVIJEZDE 7,5 cm 6/1 ZLAT.2",
    "SVIJEĆA ROĐENDAN 9",
    "DJEČJI",
    "DR.SCHÄR",  # legitimate foreign Ä, not a misread
    "€ – Ñ Ø",  # other non-ASCII feed characters pass through
    "",
    "3859888112049",  # ASCII/EAN untouched
]


@pytest.mark.parametrize(("misread", "correct"), sorted(CP1252_MISREAD.items()))
def test_each_known_mojibake_char_maps_to_croatian_letter(misread, correct):
    """Every entry of the mapping table repairs to its Croatian letter."""
    assert repair_cp1252_misread(misread) == correct


@pytest.mark.parametrize(("stored", "repaired"), STORED_ROW_FIXTURES)
def test_stored_row_mojibake_repairs(stored, repaired):
    """The exact sequences stored in the demo DB repair to correct names."""
    assert repair_cp1252_misread(stored) == repaired


@pytest.mark.parametrize("clean", CLEAN_FIXTURES)
def test_clean_rows_untouched(clean):
    """Correct Croatian (and foreign/ASCII) text is a no-op — re-run safe."""
    assert repair_cp1252_misread(clean) == clean


@pytest.mark.parametrize(
    "text", [s for s, _ in STORED_ROW_FIXTURES] + list(CLEAN_FIXTURES)
)
def test_idempotent(text):
    """repair(repair(x)) == repair(x): the #875 runbook's re-run-safety."""
    once = repair_cp1252_misread(text)
    assert repair_cp1252_misread(once) == once


def test_mapping_covers_exactly_the_six_cp1250_cp1252_confusions():
    """The map is exactly the six pairs the runbook's SQL translate uses.

    boso-repair-875-report.md's live-repair command is
    ``translate(name, 'ÆÈÐæèð', 'ĆČĐćčđ')``; this pins that the SQL and the
    Python function apply the identical mapping, in the same order.
    """
    assert CP1252_MISREAD == dict(zip("ÆÈÐæèð", "ĆČĐćčđ"))


@pytest.mark.parametrize(("misread", "correct"), sorted(CP1252_MISREAD.items()))
def test_each_pair_is_a_real_cp1250_cp1252_byte_confusion(misread, correct):
    """Mechanism proof per pair: the misread IS the correct char's cp1250
    byte read as cp1252, so the mapping cannot invent Croatian prose."""
    byte = correct.encode("cp1250")  # the Central-European byte
    assert len(byte) == 1  # single-byte confusion, not a multi-byte sequence
    assert byte.decode("cp1252") == misread
    # And the repaired char is not itself encodable in cp1252 (it is a
    # cp1250-only letter), so a second repair pass cannot re-corrupt it.
    with pytest.raises(UnicodeEncodeError):
        correct.encode("cp1252")
