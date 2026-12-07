"""Regression tests for cjena-hr #222 (JAJA M 10/1) and #170 (unit vocabulary).

#222: "JAJA M 10/1" (ean 3859890611158, pivac) was published with
base_quantity 0.01 kom — the crawler stored the per-piece fraction of the
pack notation. The parse functions now (a) quarantine implausible quantities
(zero publications and sub-1 kom rows) to None and (b) recover the pack size
from the product name when the unit is countable. #170: chains spell the same
unit many ways (kg/KG/KILOGRAM, ko/KOM/KOMAD, l/L/ml); the alias table must
fold them all onto one base unit so unit prices are comparable across chains.

All values below are quoted from the live cjena database (measured).
"""

import pytest


@pytest.fixture(scope="module")
def parsers():
    """Lazily import the parse functions.

    Importing service.routers.v2 at module level would build the module's
    rate limiter from the UNPATCHED settings during collection (before the
    session `client` fixture in tests/conftest.py raises the budget), and
    the limiter singleton is never rebuilt afterwards — later DB-driven
    tests would then 429 after 120 requests. The fixture defers the import
    to first test execution, by which point test_api_basket.py /
    test_fold_visibility.py (alphabetically earlier) have created the
    client fixture and the limiter already exists at the patched budget.
    """
    from service.routers.v2 import parse_base_quantity, parse_base_unit

    return parse_base_quantity, parse_base_unit


# ---------------------------------------------------------------------------
# #222 — "10/1"-style pack notation
# ---------------------------------------------------------------------------


def test_jaja_10_1_pack_notation_recovered_from_name(parsers):
    pq, _ = parsers
    # pivac stores NETO_KOLIČINA "0,01" for the 10-piece pack "JAJA M 10/1".
    # The quantity is a per-piece fraction; the name carries the pack.
    assert pq("0,01", unit="kom", name="JAJA M 10/1") == 10.0


def test_jaja_komada_name_recovery_when_quantity_below_one(parsers):
    pq, _ = parsers
    # pivac "JAJA M 10 komada*PIKO" stores "0,07" — a per-piece fraction;
    # the name's pack word wins for kom rows.
    assert pq("0,07", unit="kom", name="JAJA M 10 komada*PIKO") == 10.0


def test_pack_notation_recovered_when_quantity_missing(parsers):
    pq, _ = parsers
    # VRČ-style rows publish an empty quantity; a countable row whose name
    # carries a pack size still recovers it.
    assert pq(None, unit="kom", name="JAJA M 10/1") == 10.0


def test_valid_quantity_not_overridden_by_pack_notation(parsers):
    pq, _ = parsers
    # A consistent quantity (>= 1) is published as-is even when the name
    # also carries the pack notation.
    assert pq("10", unit="kom", name="JAJA M 10/1") == 10.0
    assert pq("20", unit="kom", name="JAJA M 20 komada*PIVAC") == 20.0


def test_zero_quantity_quarantined_without_pack_notation(parsers):
    pq, _ = parsers
    # "VRČ SA 4 ČAŠE PVC" (studenac) publishes "0.00"/"" — the 4 is the cup
    # count, not a pack size, so nothing is recoverable: quarantine to None.
    assert pq("0.00", unit="kom", name="VRČ SA 4 ČAŠE PVC") is None
    assert pq(None, unit="kom", name="VRČ SA 4 ČAŠE PVC") is None


def test_pack_size_range_guard(parsers):
    pq, _ = parsers
    # Only pack sizes in 2..99 are plausible; "230/1"-style noise quarantines.
    assert pq("0,01", unit="kom", name="SVJETLO 230/1") is None


def test_pack_recovery_only_for_countable_units(parsers):
    pq, _ = parsers
    # The recovery gate is unit == "kom"; a kg row keeps its published value
    # even when the name carries a "10/1" notation (0.01 kg spice sales are
    # real — measured — so no blanket numeric floor applies).
    assert pq("0,01", unit="kg", name="JAJA M 10/1") == 0.01


def test_no_kwargs_is_previous_behaviour(parsers):
    pq, pu = parsers
    # Strictly additive: without the kwargs a parseable non-zero quantity is
    # published exactly as before, and unit normalisation is unchanged.
    assert pq("0,01") == 0.01
    assert pq("1,5") == 1.5
    assert pu("KG") == ("kg", None, "KG")


# ---------------------------------------------------------------------------
# #222 — quantity string forms and the countable-goods quarantine gate
# ---------------------------------------------------------------------------


def test_quantity_with_embedded_unit_token(parsers):
    pq, _ = parsers
    # Chains append the unit to the number ("1.00 ko", "10 kom", "0,75 L").
    assert pq("1.00 ko") == 1.0
    assert pq("10 kom") == 10.0
    assert pq("0,75 L") == 0.75


def test_quantity_comma_decimal_and_garbage(parsers):
    pq, _ = parsers
    assert pq("1,000") == 1.0
    assert pq("abc") is None
    assert pq("") is None
    assert pq(None) is None


def test_zero_quarantined_and_small_mass_kept(parsers):
    pq, _ = parsers
    # Published zeros carry no quantity information (measured: 76,392 rows).
    assert pq("0,00") is None
    assert pq("0,0000") is None
    # Weight/volume rows keep their published value: 0.005–0.045 kg spice
    # sales are real (measured), so the gate is kom-only, not a numeric floor.
    assert pq("0,04", unit="kg") == 0.04
    assert pq("0,005", unit="kg") == 0.005
    assert pq("0,75", unit="L") == 0.75
    # A kom quantity below 1 without a recoverable pack size quarantines.
    assert pq("0,5", unit="kom", name="KLC.Čips sir i luk 150g") is None


# ---------------------------------------------------------------------------
# #170 — unit vocabulary normalisation
# ---------------------------------------------------------------------------


def test_unit_mass_variants_fold_to_kg(parsers):
    _, pu = parsers
    assert pu("kg")[0] == "kg"
    assert pu("KG")[0] == "kg"
    assert pu("KILOGRAM")[0] == "kg"
    assert pu("Kilograms")[0] == "kg"
    assert pu("gr")[0] == "g"


def test_unit_count_variants_fold_to_kom(parsers):
    _, pu = parsers
    for token in ("kom", "KOM", "kom.", "ko", "KO", "komad", "KOMADA", "bez", "pcs"):
        assert pu(token)[0] == "kom", token


def test_unit_volume_variants_fold_to_l(parsers):
    _, pu = parsers
    assert pu("l")[0] == "L"
    assert pu("L")[0] == "L"
    assert pu("lt")[0] == "L"
    assert pu("litar")[0] == "L"
    assert pu("ml")[0] == "L"


def test_unit_one_prefix_stripped(parsers):
    _, pu = parsers
    # Chains prefix the unit with a literal 1 ("1 kg", "1 L"); measured:
    # 5,188 + 571 rows. The row IS one base unit.
    assert pu("1 kg")[0] == "kg"
    assert pu("1 L")[0] == "L"


def test_paren_base_form_still_wins(parsers):
    _, pu = parsers
    # The existing paren contract ("g (1kg)" → kg) is unchanged by #170.
    assert pu("g (1kg)")[0] == "kg"
    assert pu("ml (1 L)")[0] == "L"
    assert pu("bez (1 kom.)")[0] == "kom"


def test_cross_chain_comparability(parsers):
    _, pu = parsers
    # The #170 complaint: the same unit spelled differently per chain made
    # unit prices incomparable. After folding, every spelling yields one base.
    bases = {pu(t)[0] for t in ("KG", "kg", "Kilogram")}
    assert bases == {"kg"}
    bases = {pu(t)[0] for t in ("ko", "KOM", "komad")}
    assert bases == {"kom"}


def test_category_text_and_none_unit(parsers):
    _, pu = parsers
    assert pu("PAKIRANA HRANA I PIĆE")[0] is None
    assert pu(None) == (None, None, None)


def test_unit_recovery_from_name_only_when_unit_unparseable(parsers):
    _, pu = parsers
    # The name is consulted ONLY when the unit column cannot be normalised.
    assert pu("PAKIRANA HRANA I PIĆE", name="SOK (1 L)")[0] == "L"
    # A parseable unit is never overridden by the name.
    assert pu("kom", name="SOK (1 L)")[0] == "kom"
    # No unit token in the name → nothing is published.
    assert pu("PAKIRANA HRANA I PIĆE", name="JAJA M 10/1")[0] is None
