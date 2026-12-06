"""Unit tests for service.pack_size — cjena-hr issue #106, Phase 2 P4.

All fixtures are SYNTHETIC except where a test explicitly quotes a value
measured from the live cjena database (read-only, 2026-12-07): those are
labelled in the test docstring. The live data holds a single price_date
and 52,691 of 232,237 chain_products rows without quantity, so the
multi-size scenarios are synthetic by necessity. The tests are pure — no
database, no network, no clock — and must pass without any infrastructure.

Falsification (issue #106 AC3): with the comparison logic replaced by a
stub that always answers "first offer, comparable whenever there are two
offers", the tests below fail; with the real logic they all pass. Both
runs are recorded in evidence/pack-size/.
"""

from decimal import Decimal

import pytest

from service.pack_size import (
    OfferEvaluation,
    PackComparison,
    ProductOffer,
    QuantityFamily,
    compare_pack_sizes,
)

# Synthetic stand-ins for crawled rows. Values are INVENTED except the
# unit strings "bez (1 kom.)", "g (1kg)", "ml (1 L)", "KG", "KOM", "ko",
# "L", "l", "LT", "PZ", which are quoted from the live unit distribution
# (measured 2026-12-07, read-only on cjena).


def offer(
    price: str,
    quantity: str | None,
    unit: str | None,
    name: str = "MLIJEKO 2,8% DUKAT 1 l",
) -> ProductOffer:
    return ProductOffer(
        name=name,
        price=Decimal(price),
        quantity=quantity,
        unit=unit,
    )


# --- the common case: bigger pack is cheaper per litre -----------------


def test_milk_1l_vs_2l_two_litre_is_cheaper_per_litre():
    one = offer("1.10", "1", "L")
    two = offer("1.99", "2", "L")
    result = compare_pack_sizes([one, two])
    assert result.comparable is True
    assert result.family is QuantityFamily.VOLUME
    assert result.best is two
    assert result.best_unit_price == Decimal("0.995")
    assert result.dearest is one
    assert result.dearest_unit_price == Decimal("1.10")
    assert result.saving_per_unit == Decimal("0.105")
    # 0.105 / 1.10 * 100 = 9.5454...% -> 9.55 (half-up, 2 decimals)
    assert result.saving_percent == Decimal("9.55")
    assert result.reason is None


def test_small_pack_costs_more_per_kg():
    small = offer("2.00", "250", "g")
    large = offer("3.50", "500", "g")
    result = compare_pack_sizes([small, large])
    assert result.comparable is True
    assert result.family is QuantityFamily.MASS
    assert result.best is large
    assert result.best_unit_price == Decimal("7")
    assert result.saving_per_unit == Decimal("1")
    assert result.saving_percent == Decimal("12.50")


def test_ml_is_converted_to_litre():
    half = offer("0.90", "500", "ml")
    litre = offer("1.60", "1", "l")
    result = compare_pack_sizes([half, litre])
    assert result.best is litre
    # 0.90 / 0.5 = 1.80 per litre vs 1.60 per litre
    assert result.best_unit_price == Decimal("1.60")
    assert result.saving_per_unit == Decimal("0.20")


def test_piece_family_multipack_is_cheaper_per_piece():
    single = offer("2.50", "1", "kom")
    multipack = offer("6.90", "3", "KOM")
    result = compare_pack_sizes([single, multipack])
    assert result.comparable is True
    assert result.family is QuantityFamily.PIECE
    assert result.best is multipack
    assert result.best_unit_price == Decimal("2.3")
    assert result.saving_percent == Decimal("8.00")


# --- crawling mess: commas, embedded units, casing, annotations --------


def test_croatian_decimal_comma_quantities():
    half = offer("0.60", "0,5", "L")
    whole = offer("1.05", "1,0", "l")
    result = compare_pack_sizes([half, whole])
    assert result.comparable is True
    assert result.best is whole
    assert result.best_unit_price == Decimal("1.05")


def test_quantity_without_leading_digit():
    # the live data contains ",2" (measured 2026-12-07)
    small = offer("0.40", ",2", "l")
    large = offer("1.60", "1", "l")
    result = compare_pack_sizes([small, large])
    assert result.comparable is True
    # 0.40 / 0.2 = 2.00 per litre vs 1.60 per litre
    assert result.best is large
    assert result.best_unit_price == Decimal("1.6")
    assert result.evaluations[0].unit_price == Decimal("2")


def test_quantity_with_embedded_unit_suffix():
    # live quantity forms like "1.00 l" (measured 2026-12-07)
    a = offer("1.10", "1.00 l", "L")
    b = offer("1.99", "2", "L")
    result = compare_pack_sizes([a, b])
    assert result.comparable is True
    assert result.best is b


def test_unit_casing_variants_land_in_the_same_family():
    # live units include KG/kg, L/l/LT, KOM/ko (measured 2026-12-07)
    a = offer("2.00", "1", "KG")
    b = offer("3.50", "2", "kg")
    result = compare_pack_sizes([a, b])
    assert result.comparable is True
    assert result.family is QuantityFamily.MASS
    assert result.best is b


def test_annotated_live_unit_strings_are_normalised():
    # "bez (1 kom.)", "g (1kg)", "ml (1 L)" occur in the live data
    # (measured 2026-12-07)
    a = offer("2.50", "1", "bez (1 kom.)")
    b = offer("6.90", "3", "bez (1 kom.)")
    result = compare_pack_sizes([a, b])
    assert result.comparable is True
    assert result.family is QuantityFamily.PIECE
    assert result.best is b


# --- edge cases: missing / zero / negative / unparseable ----------------


def test_missing_quantity_is_excluded_with_reason():
    good = offer("1.99", "2", "L")
    bad = offer("1.10", None, "L")
    result = compare_pack_sizes([good, bad])
    assert result.comparable is False
    assert "only one comparable offer" in (result.reason or "")
    excluded = [e for e in result.evaluations if e.excluded_reason]
    assert len(excluded) == 1
    assert excluded[0].excluded_reason == "missing quantity"
    assert excluded[0].unit_price is None


def test_missing_unit_is_excluded_with_reason():
    good = offer("1.99", "2", "L")
    bad = offer("1.10", "1", None)
    result = compare_pack_sizes([good, bad])
    assert result.comparable is False
    excluded = [e for e in result.evaluations if e.excluded_reason]
    assert excluded[0].excluded_reason == "missing unit"


def test_zero_quantity_is_excluded():
    good = offer("1.99", "2", "L")
    zero = offer("1.10", "0", "L")
    zero_comma = offer("1.10", "0,0", "l")
    result = compare_pack_sizes([good, zero, zero_comma])
    assert result.comparable is False
    reasons = [e.excluded_reason for e in result.evaluations]
    assert reasons.count("zero quantity") == 2


def test_negative_quantity_is_excluded():
    good = offer("1.99", "2", "L")
    bad = offer("1.10", "-1", "L")
    result = compare_pack_sizes([good, bad])
    assert result.comparable is False
    excluded = [e for e in result.evaluations if e.excluded_reason]
    assert excluded[0].excluded_reason == "negative quantity '-1'"


def test_non_numeric_quantity_is_excluded():
    good = offer("1.99", "2", "L")
    bad = offer("1.10", "oko 1", "L")
    result = compare_pack_sizes([good, bad])
    assert result.comparable is False
    excluded = [e for e in result.evaluations if e.excluded_reason]
    assert excluded[0].excluded_reason == "unparseable quantity 'oko 1'"


def test_missing_or_non_positive_price_is_excluded():
    good = offer("1.99", "2", "L")
    no_price = ProductOffer(
        name="MLIJEKO 2,8% DUKAT 1 l", price=None, quantity="1", unit="L"
    )
    zero_price = offer("0", "1", "L")
    result = compare_pack_sizes([good, no_price, zero_price])
    assert result.comparable is False
    reasons = [e.excluded_reason for e in result.evaluations]
    assert "missing price" in reasons
    assert "non-positive price" in reasons


def test_unknown_unit_is_excluded_not_guessed():
    # "PZ" occurs 560 times in the live data but is undocumented
    # (measured 2026-12-07); the module must not guess its meaning.
    good = offer("1.99", "2", "L")
    pz = offer("1.10", "1", "PZ")
    result = compare_pack_sizes([good, pz])
    assert result.comparable is False
    excluded = [e for e in result.evaluations if e.excluded_reason]
    assert excluded[0].excluded_reason == "unknown unit 'PZ'"


def test_all_offers_excluded():
    result = compare_pack_sizes([offer("1.10", None, "L"), offer("1.99", "0", "kg")])
    assert result.comparable is False
    assert result.reason == "no offer has a usable price, quantity and unit"
    assert result.best is None
    assert result.saving_per_unit is None


def test_empty_input():
    result = compare_pack_sizes([])
    assert result.comparable is False
    assert result.reason == "no offers supplied"
    assert result.evaluations == ()


def test_single_offer_is_not_a_comparison():
    result = compare_pack_sizes([offer("1.99", "2", "L")])
    assert result.comparable is False
    assert result.best is None
    # the lone offer still gets its unit price reported
    assert result.evaluations[0].unit_price == Decimal("0.995")
    assert result.evaluations[0].compared is False


# --- family discipline ---------------------------------------------------


def test_kg_and_litre_never_cross_compare():
    flour = offer("2.00", "1", "kg", name="BRAŠNO 500")
    milk = offer("1.10", "1", "L", name="BRAŠNO 500")
    result = compare_pack_sizes([flour, milk])
    assert result.comparable is False
    assert "only one comparable offer" in (result.reason or "")
    # both still carry their unit price, neither is compared
    assert result.evaluations[0].unit_price == Decimal("2")
    assert result.evaluations[1].unit_price == Decimal("1.1")
    assert all(not e.compared for e in result.evaluations)


def test_family_with_most_offers_wins_and_others_are_marked():
    mass_a = offer("5.00", "1", "kg")
    mass_b = offer("9.00", "2", "kg")
    volume = offer("3.00", "1", "L")
    result = compare_pack_sizes([mass_a, mass_b, volume])
    assert result.comparable is True
    assert result.family is QuantityFamily.MASS
    assert result.best is mass_b
    compared = [e for e in result.evaluations if e.compared]
    assert len(compared) == 2
    volume_eval = result.evaluations[2]
    assert volume_eval.compared is False
    assert volume_eval.unit_price == Decimal("3")


def test_ties_resolve_to_the_first_offer():
    a = offer("1.00", "1", "L")
    b = offer("2.00", "2", "L")
    result = compare_pack_sizes([a, b])
    assert result.comparable is True
    assert result.best is a
    assert result.saving_per_unit == Decimal("0")
    assert result.saving_percent == Decimal("0.00")


def test_different_product_names_raise():
    with pytest.raises(ValueError, match="same product"):
        compare_pack_sizes(
            [
                offer("1.00", "1", "L", name="MLIJEKO"),
                offer("2.00", "2", "L", name="KAVA"),
            ]
        )


# --- result shape --------------------------------------------------------


def test_result_types_and_evaluation_completeness():
    result = compare_pack_sizes([offer("1.10", "1", "L"), offer("1.99", "2", "L")])
    assert isinstance(result, PackComparison)
    assert all(isinstance(e, OfferEvaluation) for e in result.evaluations)
    assert len(result.evaluations) == 2
    for evaluation in result.evaluations:
        assert evaluation.excluded_reason is None
        assert evaluation.unit_price is not None
        assert evaluation.family is QuantityFamily.VOLUME
        assert evaluation.compared is True
