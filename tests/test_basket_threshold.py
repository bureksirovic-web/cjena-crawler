"""tests/test_basket_threshold.py — the issue #147 familiarity threshold
and the three-store evaluation in ``service/basket_opt.py``.

Falsification standard: each test here fails against the pre-#147
optimiser (it recommended a pair on a €0.15 saving) and passes with it;
and each threshold assertion fails if the comparison flips from >= to >
or the threshold formula changes.

The rule under test (owner ruling, issue #147):

    recommend "pair" only when the saving is >=
        max(min_pair_saving_eur, min_pair_saving_fraction * best single total)
    (defaults €2.00 and 5 %); below that recommend "single". A three-store
    visit is recommended only when it beats the best two-store visit by
    the same threshold (or, in completion territory, ungated like the
    pair's completion claim).

Pure-function tests: no database, no network.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Any

import pytest

from service.basket_opt import (
    DEFAULT_MIN_PAIR_SAVING_EUR,
    DEFAULT_MIN_PAIR_SAVING_FRACTION,
    TRIPLE_SCAN_MAX_STORES,
    StorePrices,
    ThreeStoreOption,
    optimize_basket,
)

# ---------------------------------------------------------------------------
# The pair threshold: >= max(€2.00, 5 % of the best single total)
# ---------------------------------------------------------------------------


def test_defaults_are_the_owner_rule():
    assert DEFAULT_MIN_PAIR_SAVING_EUR == Decimal("2.00")
    assert DEFAULT_MIN_PAIR_SAVING_FRACTION == Decimal("0.05")
    assert TRIPLE_SCAN_MAX_STORES == 80


def test_saving_exactly_two_euros_is_recommended():
    # Single: A = 10.00. Pair: x@B (6.00) + y@A (2.00) = 8.00 -> saves 2.00.
    # Threshold = max(2.00, ceil(5 % * 10.00) = 0.50) = 2.00 -> 2.00 >= 2.00.
    stores = [
        StorePrices("A", "A", "alpha", {"x": 8.00, "y": 2.00}),
        StorePrices("B", "B", "beta", {"x": 6.00, "y": 8.00}),
    ]
    res = optimize_basket(stores, {"x": 1, "y": 1})
    assert res.recommendation == "pair"
    assert res.pair is not None
    assert res.pair.saving_vs_single == Decimal("2.00")
    assert res.min_saving_required_eur == Decimal("2.00")


def test_saving_one_cent_below_two_euros_is_not_recommended():
    # The #147 bug shape: a trivial saving must NOT fire the pair.
    stores = [
        StorePrices("A", "A", "alpha", {"x": 8.00, "y": 2.00}),
        StorePrices("B", "B", "beta", {"x": 6.01, "y": 8.00}),
    ]
    res = optimize_basket(stores, {"x": 1, "y": 1})
    assert res.recommendation == "single"
    assert res.pair is not None  # still computed and reported ...
    assert res.pair.saving_vs_single == Decimal("1.99")  # ... just not acted on
    assert res.min_saving_required_eur == Decimal("2.00")
    assert "below the" in res.note


def test_percentage_term_governs_for_large_baskets():
    # A and B tie as the best single total (60.00); the tie breaks to A by
    # scan order. 5 % of 60.00 = 3.00 > the 2.00 floor. The pair saves
    # exactly 3.00 -> recommended at the boundary.
    stores = [
        StorePrices("A", "A", "alpha", {"x": 30.00, "y": 30.00}),
        StorePrices("B", "B", "beta", {"x": 27.00, "y": 33.00}),
    ]
    res = optimize_basket(stores, {"x": 1, "y": 1})
    assert res.single is not None
    assert res.single.total == Decimal("60.00")
    assert res.min_saving_required_eur == Decimal("3.00")
    assert res.recommendation == "pair"  # 3.00 >= 3.00 (boundary clears)
    assert res.pair is not None
    assert res.pair.saving_vs_single == Decimal("3.00")


def test_one_cent_below_the_percentage_term_is_not_recommended():
    # Same shape, saving 2.99 < 3.00 -> single stands.
    stores = [
        StorePrices("A", "A", "alpha", {"x": 30.00, "y": 30.00}),
        StorePrices("B", "B", "beta", {"x": 27.01, "y": 33.00}),
    ]
    res = optimize_basket(stores, {"x": 1, "y": 1})
    assert res.min_saving_required_eur == Decimal("3.00")
    assert res.recommendation == "single"
    assert res.pair is not None
    assert res.pair.saving_vs_single == Decimal("2.99")


def test_the_issue_147_example_is_single_not_pair():
    """The live Virovitica shape: a second visit saves €0.15 — a trivial
    amount that must not be presented as a saving worth a trip."""
    stores = [
        StorePrices("A", "A", "alpha", {"x": 1.50, "y": 1.50}),
        StorePrices("B", "B", "beta", {"x": 1.35, "y": 1.65}),
    ]
    res = optimize_basket(stores, {"x": 1, "y": 1})
    assert res.recommendation == "single"
    assert res.pair is not None
    assert res.pair.saving_vs_single == Decimal("0.15")
    assert res.min_saving_required_eur == Decimal("2.00")
    assert "0.15" in res.note
    assert "below the" in res.note


def test_threshold_zero_restores_the_old_any_positive_saving_semantics():
    # With both terms zeroed, any strictly positive saving is a pair claim
    # (the pre-#147 rule), and a zero saving still is NOT (old invariant:
    # "never render najjeftinije over an empty set").
    stores_win = [
        StorePrices("A", "A", "alpha", {"x": 8.00, "y": 2.00}),
        StorePrices("B", "B", "beta", {"x": 6.00, "y": 8.00}),
    ]
    res = optimize_basket(
        stores_win,
        {"x": 1, "y": 1},
        min_pair_saving_eur=0,
        min_pair_saving_fraction=0,
    )
    assert res.recommendation == "pair"
    assert res.min_saving_required_eur == Decimal("0.00")

    stores_tie = [
        StorePrices("A", "A", "alpha", {"x": 1.00, "y": 2.00}),
        StorePrices("B", "B", "beta", {"x": 5.00, "y": 3.00}),
    ]
    res_tie = optimize_basket(
        stores_tie,
        {"x": 1, "y": 1},
        min_pair_saving_eur=0,
        min_pair_saving_fraction=0,
    )
    assert res_tie.recommendation == "single"
    assert res_tie.pair is not None
    assert res_tie.pair.saving_vs_single == Decimal("0.00")
    assert "saves nothing" in res_tie.note


def test_threshold_is_reported_even_when_single_is_none():
    """Completion territory: the percentage term is vacuous, so the
    threshold degrades to the EUR floor and is still reported."""
    stores = [
        StorePrices("A", "Only X", "alpha", {"x": 2.00}),
        StorePrices("B", "Only Y", "beta", {"y": 3.00}),
        StorePrices("C", "Only Z", "gamma", {"z": 4.00}),
    ]
    res = optimize_basket(stores, {"x": 1, "y": 1, "z": 1})
    assert res.min_saving_required_eur == Decimal("2.00")


# ---------------------------------------------------------------------------
# Threshold validation
# ---------------------------------------------------------------------------


def test_threshold_validation():
    stores = [StorePrices("A", "A", "alpha", {"x": 1.00})]
    basket = {"x": 1}
    with pytest.raises(ValueError):
        optimize_basket(stores, basket, min_pair_saving_eur=-1)
    with pytest.raises(ValueError):
        optimize_basket(stores, basket, min_pair_saving_fraction=Decimal("1.5"))
    with pytest.raises(ValueError):
        optimize_basket(stores, basket, min_pair_saving_eur=Decimal("NaN"))
    bad_eur: Any = "2.00"
    with pytest.raises(TypeError):
        optimize_basket(stores, basket, min_pair_saving_eur=bad_eur)
    with pytest.raises(TypeError):
        optimize_basket(stores, basket, min_pair_saving_fraction=True)


def test_max_triple_stores_validation():
    stores = [StorePrices("A", "A", "alpha", {"x": 1.00})]
    basket = {"x": 1}
    with pytest.raises(ValueError):
        optimize_basket(stores, basket, max_triple_stores=0)
    with pytest.raises(ValueError):
        optimize_basket(stores, basket, max_triple_stores=-3)
    bad_triple: Any = "3"
    with pytest.raises(TypeError):
        optimize_basket(stores, basket, max_triple_stores=bad_triple)
    with pytest.raises(TypeError):
        optimize_basket(stores, basket, max_triple_stores=True)


# ---------------------------------------------------------------------------
# The three-store evaluation
# ---------------------------------------------------------------------------


def _three_store_stores(z_d):
    """3 items. A is complete but pricey (30.00, the best single). B is
    cheapest on x, C on y, D on z. No pair reaches the per-item minimum
    (each cheap store misses an item another cheap store carries), so the
    triple (B, C, D) strictly beats the best pair — the shape issue #147's
    three-store evaluation is for."""
    return [
        StorePrices("A", "A", "alpha", {"x": 10.00, "y": 10.00, "z": 10.00}),
        StorePrices("B", "B", "beta", {"x": 5.00, "y": 10.00, "z": 10.00}),
        StorePrices("C", "C", "gamma", {"x": 10.00, "y": 5.00, "z": 10.00}),
        StorePrices("D", "D", "delta", {"x": 10.00, "y": 10.00, "z": z_d}),
    ]


def test_three_store_recommended_only_when_it_beats_the_pair_by_the_threshold():
    # D (10+10+1) is the best single at 21.00; the best pair (B, D) or
    # (C, D) = 16.00; the triple (B, C, D) = 5 + 5 + 1 = 11.00.
    # Improvement 5.00 >= 2.00 -> "three_store".
    res = optimize_basket(_three_store_stores(1.00), {"x": 1, "y": 1, "z": 1})
    assert res.recommendation == "three_store"
    assert res.three_store is not None
    assert isinstance(res.three_store, ThreeStoreOption)
    assert res.three_store.total == Decimal("11.00")
    assert res.three_store.improvement_vs_pair == Decimal("5.00")
    assert res.three_store.saving_vs_single == Decimal("10.00")  # 21 - 11
    assert {
        res.three_store.store_a_id,
        res.three_store.store_b_id,
        res.three_store.store_c_id,
    } == {"B", "C", "D"}
    assert "cheaper than the best two-store visit" in res.note
    # The pair is still reported underneath (additive contract).
    assert res.pair is not None
    assert res.pair.total == Decimal("16.00")


def test_three_store_below_threshold_improvement_keeps_the_pair():
    # D at z=9.00: best pair (B, C) = 20.00; best triple = 19.00,
    # improvement 1.00 < 2.00 -> the pair stands; the triple is still
    # computed and reported, just not recommended.
    res = optimize_basket(_three_store_stores(9.00), {"x": 1, "y": 1, "z": 1})
    assert res.recommendation == "pair"
    assert res.three_store is not None  # computed and reported ...
    assert res.three_store.improvement_vs_pair == Decimal("1.00")  # ... not acted on
    assert res.three_store_reason is None


def test_three_store_zero_improvement_is_not_recommended():
    # D at z=10.00 ties A's vector on z: the best triple can only tie the
    # best pair (20.00); a tie must not be presented as an improvement.
    res = optimize_basket(_three_store_stores(10.00), {"x": 1, "y": 1, "z": 1})
    assert res.recommendation == "pair"
    assert res.three_store is not None
    assert res.three_store.improvement_vs_pair == Decimal("0.00")


def test_three_store_completion_when_no_single_and_no_pair():
    # Three stores, one item each: only the triple completes the basket.
    # Completion claim: ungated by the threshold, caveat attached.
    stores = [
        StorePrices("A", "Only X", "alpha", {"x": 2.00}),
        StorePrices("B", "Only Y", "beta", {"y": 3.00}),
        StorePrices("C", "Only Z", "gamma", {"z": 4.00}),
    ]
    res = optimize_basket(stores, {"x": 1, "y": 1, "z": 1})
    assert res.recommendation == "three_store"
    assert res.three_store is not None
    assert res.three_store.total == Decimal("9.00")
    assert res.degraded is True  # thin coverage -> caveat
    assert "Caveat" in res.note


def test_three_store_scan_cap_is_reported_not_crashed():
    # Four distinct complete stores; cap the scan at 2 distinct vectors.
    stores = [
        StorePrices("A", "A", "alpha", {"x": 1.00}),
        StorePrices("B", "B", "beta", {"x": 2.00}),
        StorePrices("C", "C", "gamma", {"x": 3.00}),
        StorePrices("D", "D", "delta", {"x": 4.00}),
    ]
    res = optimize_basket(stores, {"x": 1}, max_triple_stores=2)
    assert res.three_store is None
    assert res.three_store_reason is not None
    assert "cap" in res.three_store_reason
    # Exact expected value, derived from the fixture (issue #44: this used to
    # be `in {"single", "pair"}`, which passes whatever the optimiser decides):
    #   * best single: A carries x at €1.00 — the cheapest complete option;
    #   * best pair: A+B still totals €1.00 (A already covers x, B adds
    #     nothing), so pair.saving_vs_single = €0.00;
    #   * threshold = max(€2.00 floor, 5 % * €1.00 = €0.05) = €2.00, and a
    #     zero saving never clears it (basket_opt: "never claim a zero
    #     saving" — saving must be > 0 AND >= threshold);
    #   * three-store: capped out (three_store is None), so no three_store
    #     claim is possible.
    # => the recommendation is exactly "single".
    assert res.recommendation == "single"
    assert res.single is not None
    assert res.single.total == Decimal("1.00")
    assert res.pair is not None
    assert res.pair.total == Decimal("1.00")
    assert res.pair.saving_vs_single == Decimal("0.00")
    assert res.min_saving_required_eur == Decimal("2.00")


def test_three_store_impossible_with_two_stores():
    stores = [
        StorePrices("A", "A", "alpha", {"x": 1.00, "y": 2.00}),
        StorePrices("B", "B", "beta", {"x": 3.00, "y": 1.00}),
    ]
    res = optimize_basket(stores, {"x": 1, "y": 1})
    assert res.three_store is None
    assert res.three_store_reason is not None
    assert "three-store visit is impossible" in res.three_store_reason
