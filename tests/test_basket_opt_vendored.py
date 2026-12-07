"""tests/test_basket_opt.py — the cross-store basket optimiser (basket-engine lane).

Pure-function tests: no database, no network, no conftest interaction.
Run::

    uv run --frozen pytest tests/test_basket_opt.py -q

These tests were written against the contract in ``cjena_etl/basket_opt.py``
and were proven by falsification (see ``basket-engine-report.md`` §Falsification):
each mutation of the implementation listed there must fail at least one test
here. A test that passes both with and without the implementation is
decoration.
"""

from __future__ import annotations

from decimal import Decimal

import pytest
from typing import Any

# Vendored from bureksirovic-web/cjena-hr tests/test_basket_opt.py (issue #89):
# the upstream optimiser suite, run against the VENDORED copy in this repo
# (service/basket_opt.py) to prove the vendoring is faithful. Deltas vs
# upstream: this header, the import module path below, and type-narrowing
# fixes required by this repo's `ty check` (assert-not-None before attribute
# access; Any-annotated locals for the deliberately-wrong-type inputs —
# NO semantic change). ISSUE #147 DELTA (f8-threshold, 2026-12-07): the
# optimiser now gates a two-store SAVING claim behind a familiarity
# threshold — max(€2.00, 5 % of the best single-store total) — and evaluates
# a three-store visit; tests whose fixtures save less than the threshold
# now expect recommendation == "single" (the pair is still computed and
# reported). The threshold behaviour itself is tested in
# tests/test_basket_threshold.py. Upstream mirror of the logic change is
# pending; changes go to the job repo and are re-vendored.
from service.basket_opt import (
    BasketOptimization,
    StorePrices,
    optimize_basket,
)

# ---------------------------------------------------------------------------
# Fixtures from the brief's required-case list
# ---------------------------------------------------------------------------

# Two-store wins: C is the cheapest single store (11.00), but the pair
# (B, C) covers everything for 3.00 + 7.00 = 10.00 -> save 1.00.
TWO_STORE_WINS = [
    StorePrices("A", "Store A", "alpha", {"x": 5.00, "y": 8.00}),
    StorePrices("B", "Store B", "beta", {"x": 3.00, "y": 9.00}),
    StorePrices("C", "Store C", "gamma", {"x": 4.00, "y": 7.00}),
]
TWO_STORE_WINS_BASKET = {"x": 1, "y": 1}


def test_two_store_visit_wins_and_the_saving_is_reported():
    # Issue #147 delta: the pair saves €1.00 over the €11.00 single, which
    # is below the €2.00 familiarity floor — so the recommendation is
    # "single", while the pair is still computed and reported in full.
    res = optimize_basket(TWO_STORE_WINS, TWO_STORE_WINS_BASKET)
    assert isinstance(res, BasketOptimization)
    assert res.recommendation == "single"
    assert res.degraded is False
    # The single store is still computed and reported (C, 11.00).
    assert res.single is not None
    assert res.single.store_id == "C"
    assert res.single.total == Decimal("11.00")
    # The pair: B for x (3.00), C for y (7.00) -> 10.00, saving 1.00.
    assert res.pair is not None
    assert {res.pair.store_a_id, res.pair.store_b_id} == {"B", "C"}
    assert res.pair.total == Decimal("10.00")
    assert res.pair.saving_vs_single == Decimal("1.00")
    assert res.pair.trustworthy is True
    # The split says which item goes where.
    split = {line.ean: line for line in res.pair.split}
    assert split["x"].store_id == "B"
    assert split["y"].store_id == "C"
    assert split["x"].line_total == Decimal("3.00")
    assert split["y"].line_total == Decimal("7.00")
    # The product sentence says the saving is below the threshold.
    assert res.min_saving_required_eur == Decimal("2.00")
    assert "below the" in res.note
    assert "€1.00" in res.note


def test_single_store_wins_when_one_store_is_cheap_on_everything():
    """One store is cheapest on every item: the two-store total can never be
    strictly cheaper (min over the pair is <= the single store's price on
    every item), so it ties at best. The single store must be returned and
    the note must say a second visit saves nothing — no invented second
    visit."""
    stores = [
        StorePrices("A", "Cheap Everything", "alpha", {"x": 1.00, "y": 2.00}),
        StorePrices("B", "Pricey", "beta", {"x": 5.00, "y": 3.00}),
    ]
    res = optimize_basket(stores, {"x": 1, "y": 1})
    assert res.recommendation == "single"
    assert res.single is not None
    assert res.single.store_id == "A"
    assert res.single.total == Decimal("3.00")
    # The pair is computed (it exists and ties) but does not win.
    assert res.pair is not None
    assert res.pair.total == Decimal("3.00")
    assert res.pair.saving_vs_single == Decimal("0.00")
    assert res.degraded is False
    assert "saves nothing" in res.note


def test_incomplete_store_never_competes_for_cheapest_single():
    """The web rule, preserved: a store missing ANY item is never ranked
    cheapest, however cheap. B misses y; A is complete and must win even
    though B's partial basket looks cheaper."""
    stores = [
        StorePrices("A", "Complete But Pricier", "alpha", {"x": 4.00, "y": 5.00}),
        StorePrices("B", "Cheap But Missing", "beta", {"x": 1.00}),  # no y
    ]
    res = optimize_basket(stores, {"x": 1, "y": 1})
    assert res.single is not None
    assert res.single.store_id == "A"
    assert res.single.total == Decimal("9.00")
    # B is reported in coverage as carrying x only.
    cov = {c.ean: c for c in res.coverage.per_item}
    assert cov["x"].stores_with_price == 2
    assert cov["y"].stores_with_price == 1
    # The pair still exists (the union covers everything) and is cheaper —
    # that is the two-store story, computed exactly, never on dropped items.
    assert res.pair is not None
    assert res.pair.total == Decimal("6.00")  # x from B (1.00) + y from A (5.00)
    assert res.pair.saving_vs_single == Decimal("3.00")
    split = {line.ean: line for line in res.pair.split}
    assert split["x"].store_id == "B"
    assert split["y"].store_id == "A"


def test_no_single_store_complete_but_a_pair_covers_everything():
    """No store can finish the shop alone; two together can. The pair is
    the answer, with no 'saving versus single' (there is no single)."""
    stores = [
        StorePrices("A", "Half", "alpha", {"x": 2.00}),
        StorePrices("B", "Other Half", "beta", {"y": 3.00}),
    ]
    res = optimize_basket(stores, {"x": 1, "y": 1})
    assert res.single is None
    assert res.single_reason is not None
    assert "no store carries all 2 items" in res.single_reason
    # Completion claim: exact arithmetic over every item, so the pair is
    # recommended even though coverage is thin (no item is comparable).
    assert res.recommendation == "pair"
    assert res.pair is not None
    assert res.pair.total == Decimal("5.00")
    assert res.pair.saving_vs_single is None
    assert res.pair.trustworthy is False  # the saving claim would be thin ...
    assert "completes the basket" in res.note  # ... but the completion stands
    assert "Caveat" in res.note
    assert res.degraded is True  # a caveat is attached; the UI must show it


def test_empty_basket():
    res = optimize_basket(TWO_STORE_WINS, {})
    assert res.recommendation == "none"
    assert res.degraded is True
    assert res.single is None and res.single_reason == "empty basket"
    assert res.pair is None and res.pair_reason == "empty basket"
    assert res.coverage.basket_size == 0
    assert res.coverage.coverage_fraction == 0.0
    assert "empty" in res.note.lower()


def test_cheapest_item_at_a_different_store_for_every_item():
    """Three stores, each cheapest (indeed only) carrier of one item: no
    pair can cover all three. Issue #147 delta: the three-store scan now
    finds the completing triple, so the honest answer is a completion
    'three_store' claim — not 'none', and not a total built on two items."""
    stores = [
        StorePrices("A", "Only X", "alpha", {"x": 2.00}),
        StorePrices("B", "Only Y", "beta", {"y": 3.00}),
        StorePrices("C", "Only Z", "gamma", {"z": 4.00}),
    ]
    res = optimize_basket(stores, {"x": 1, "y": 1, "z": 1})
    assert res.single is None
    assert res.pair is None
    assert res.pair_reason == "no two stores together carry all items"
    assert res.recommendation == "three_store"
    assert res.degraded is True  # completion claim on thin coverage: caveat
    assert res.three_store is not None
    assert res.three_store.total == Decimal("9.00")
    assert res.three_store.saving_vs_single is None  # no single to save against
    # Completion territory: the threshold degrades to the €2.00 floor.
    assert res.min_saving_required_eur == Decimal("2.00")
    assert "completes the basket" in res.note
    assert "Caveat" in res.note


def test_two_stores_each_cheapest_on_different_items_split_correctly():
    """The same shape with a feasible pair: A carries x and y, B carries y
    and z; the pair covers everything and each item goes to its cheaper
    store."""
    stores = [
        StorePrices("A", "A", "alpha", {"x": 2.00, "y": 5.00}),
        StorePrices("B", "B", "beta", {"y": 4.00, "z": 6.00}),
    ]
    res = optimize_basket(stores, {"x": 1, "y": 1, "z": 1})
    assert res.recommendation == "pair"
    assert res.pair is not None
    assert res.pair.total == Decimal("12.00")  # x=2 (A) + y=4 (B) + z=6 (B)
    split = {line.ean: line for line in res.pair.split}
    assert split["x"].store_id == "A"
    assert split["y"].store_id == "B"
    assert split["z"].store_id == "B"
    assert res.single is None  # neither store alone is complete


def test_quantities_greater_than_one():
    """Quantities scale line totals and can change which store wins."""
    stores = [
        StorePrices("A", "A", "alpha", {"x": 10.00, "y": 1.00}),
        StorePrices("B", "B", "beta", {"x": 9.00, "y": 2.00}),
    ]
    # qty y=1: A totals 11, B totals 11 -> tie on total; single must still
    # be deterministic and the pair must not invent a saving.
    res1 = optimize_basket(stores, {"x": 1, "y": 1})
    assert res1.single is not None
    assert res1.single.total == Decimal("11.00")
    # qty y=3: A = 10 + 3 = 13, B = 9 + 6 = 15 -> A wins single outright.
    res3 = optimize_basket(stores, {"x": 1, "y": 3})
    assert res3.single is not None
    assert res3.single.store_id == "A"
    assert res3.single.total == Decimal("13.00")
    # Pair (A, B): x min = 9 (B), y min = 1 (A) -> 9 + 3 = 12 < 13, but the
    # €1.00 saving is below the €2.00 floor (issue #147) -> single stands.
    assert res3.recommendation == "single"
    assert res3.pair is not None
    assert res3.pair.total == Decimal("12.00")
    assert res3.pair.saving_vs_single == Decimal("1.00")
    split = {line.ean: line for line in res3.pair.split}
    assert split["x"].qty == 1
    assert split["y"].qty == 3
    assert split["y"].unit_price == Decimal("1.00")
    assert split["y"].line_total == Decimal("3.00")


# ---------------------------------------------------------------------------
# Coverage degradation
# ---------------------------------------------------------------------------


def test_thin_coverage_makes_the_pair_untrusted_and_degrades_the_result():
    """Four items; only z is carried by two stores. A is complete; the pair
    (A, B) would save 0.50 on z, but with 1 of 4 items comparable the
    saving is not trusted: recommendation stays 'single', degraded=True,
    and the note says why."""
    stores = [
        StorePrices(
            "A", "Complete", "alpha", {"w": 1.00, "x": 2.00, "y": 3.00, "z": 4.00}
        ),
        StorePrices("B", "Only Z", "beta", {"z": 3.50}),
        StorePrices("C", "Niche", "gamma", {"v": 9.00}),  # item outside the basket
    ]
    res = optimize_basket(stores, {"w": 1, "x": 1, "y": 1, "z": 1})
    assert res.coverage.comparable_items == 1  # only z
    assert res.coverage.thin is True
    assert res.coverage.coverage_fraction == pytest.approx(0.25)
    assert res.pair is not None  # the arithmetic exists ...
    assert res.pair.trustworthy is False
    assert res.pair.untrustworthy_reason is not None
    assert "coverage too thin" in res.pair.untrustworthy_reason
    # ... but the recommendation does not rest on it.
    assert res.recommendation == "single"
    assert res.single is not None
    assert res.single.store_id == "A"
    assert res.degraded is True
    assert "could not be assessed" in res.note


def test_coverage_thresholds_are_configurable():
    stores = [
        StorePrices(
            "A", "Complete", "alpha", {"w": 1.00, "x": 2.00, "y": 3.00, "z": 4.00}
        ),
        StorePrices("B", "Only Z", "beta", {"z": 3.50}),
    ]
    basket = {"w": 1, "x": 1, "y": 1, "z": 1}
    strict = optimize_basket(stores, basket)  # defaults: 50% / 2 items
    assert strict.recommendation == "single"
    lenient = optimize_basket(
        stores, basket, min_comparable_fraction=0.2, min_comparable_items=1
    )
    # Issue #147 delta: the €0.50 saving is below the €2.00 floor, so the
    # recommendation stays "single" — but with lenient coverage the pair is
    # now TRUSTED (the claim itself is sound, just too small to act on).
    assert lenient.recommendation == "single"
    assert lenient.pair is not None
    assert lenient.pair.trustworthy is True
    assert lenient.pair.saving_vs_single == Decimal("0.50")


def test_item_carried_by_no_store_blocks_every_pair():
    stores = [
        StorePrices("A", "A", "alpha", {"x": 1.00}),
        StorePrices("B", "B", "beta", {"y": 2.00}),
    ]
    res = optimize_basket(stores, {"x": 1, "y": 1, "ghost": 1})
    assert res.single is None
    assert res.pair is None
    assert res.pair_reason is not None
    assert "ghost" in res.pair_reason
    assert "carried by no store" in res.pair_reason
    assert res.recommendation == "none"
    assert res.degraded is True
    cov = {c.ean: c for c in res.coverage.per_item}
    assert cov["ghost"].stores_with_price == 0
    assert cov["ghost"].comparable is False


def test_no_stores_given():
    res = optimize_basket([], {"x": 1})
    assert res.recommendation == "none"
    assert res.degraded is True
    assert res.single_reason == "no stores given"
    assert res.pair_reason == "no stores given"


def test_single_store_town_pair_impossible():
    stores = [StorePrices("A", "Only Store", "alpha", {"x": 1.00, "y": 2.00})]
    res = optimize_basket(stores, {"x": 1, "y": 1})
    assert res.recommendation == "single"
    assert res.single is not None
    assert res.pair is None
    assert res.pair_reason is not None
    assert "only one store" in res.pair_reason


# ---------------------------------------------------------------------------
# Determinism, dedup, rounding
# ---------------------------------------------------------------------------


def test_identical_price_vectors_are_deduplicated_soundly():
    """Two stores with identical vectors behave like one: the result must
    equal the result computed from the single representative (plus a third
    distinct store to keep a pair possible)."""
    vec = {"x": 2.00, "y": 3.00}
    res_dup = optimize_basket(
        [
            StorePrices("A", "A", "alpha", dict(vec)),
            StorePrices("A2", "A Copy", "alpha", dict(vec)),
            StorePrices("B", "B", "beta", {"x": 1.00, "y": 9.00}),
        ],
        {"x": 1, "y": 1},
    )
    res_single = optimize_basket(
        [
            StorePrices("A", "A", "alpha", dict(vec)),
            StorePrices("B", "B", "beta", {"x": 1.00, "y": 9.00}),
        ],
        {"x": 1, "y": 1},
    )
    dup_single = res_dup.single
    base_single = res_single.single
    assert dup_single is not None and base_single is not None
    assert dup_single.total == base_single.total
    assert res_dup.pair is not None and res_single.pair is not None
    assert res_dup.pair.total == res_single.pair.total
    assert res_dup.recommendation == res_single.recommendation
    assert res_dup.stores_considered == 3  # reported honestly, not deduped away


def test_result_is_deterministic_across_runs():
    stores = [
        StorePrices("A", "A", "alpha", {"x": 2.00, "y": 3.00}),
        StorePrices("B", "B", "beta", {"x": 3.00, "y": 2.00}),
        StorePrices("C", "C", "gamma", {"x": 2.00, "y": 3.00}),  # ties with A
    ]
    basket = {"x": 1, "y": 1}
    first = optimize_basket(stores, basket)
    for _ in range(5):
        again = optimize_basket(stores, basket)
        assert again == first


def test_ties_break_deterministically_by_store_id():
    """A and C tie on total (2.00 + 3.00); the deterministic winner is the
    smaller store_id, and the tie is stated, not hidden."""
    stores = [
        StorePrices("C", "C", "gamma", {"x": 2.00, "y": 3.00}),
        StorePrices("A", "A", "alpha", {"x": 2.00, "y": 3.00}),
    ]
    res = optimize_basket(stores, {"x": 1, "y": 1})
    assert res.single is not None
    assert res.single.store_id == "A"


def test_prices_round_half_up_at_the_cent_boundary():
    stores = [StorePrices("A", "A", "alpha", {"x": 1.005, "y": 2.675})]
    res = optimize_basket(stores, {"x": 1, "y": 1})
    assert res.single is not None
    # 1.005 -> 101c, 2.675 -> 268c (str()-based Decimal avoids binary-float
    # traps); total 3.69.
    assert res.single.total == Decimal("3.69")


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("qty", [0, -1, -10])
def test_quantity_must_be_at_least_one(qty):
    with pytest.raises(ValueError, match="must be >= 1"):
        optimize_basket([StorePrices("A", prices={"x": 1.0})], {"x": qty})


@pytest.mark.parametrize("qty", [1.5, "2", True, None, 2.0])
def test_quantity_must_be_an_int(qty):
    with pytest.raises(TypeError, match="must be an int"):
        optimize_basket([StorePrices("A", prices={"x": 1.0})], {"x": qty})


@pytest.mark.parametrize("price", [-0.01, -5])
def test_negative_price_rejected(price):
    with pytest.raises(ValueError, match="negative"):
        optimize_basket([StorePrices("A", prices={"x": price})], {"x": 1})


def test_nan_price_rejected():
    with pytest.raises(ValueError, match="not finite"):
        optimize_basket([StorePrices("A", prices={"x": float("nan")})], {"x": 1})


def test_string_price_rejected():
    with pytest.raises(TypeError, match="must be int/float/Decimal"):
        optimize_basket([StorePrices("A", prices={"x": "1.99"})], {"x": 1})


def test_duplicate_store_id_rejected():
    with pytest.raises(ValueError, match="duplicate store_id"):
        optimize_basket(
            [StorePrices("A", prices={"x": 1.0}), StorePrices("A", prices={"x": 2.0})],
            {"x": 1},
        )


def test_empty_store_id_rejected():
    with pytest.raises(ValueError, match="non-empty string"):
        optimize_basket([StorePrices("", prices={"x": 1.0})], {"x": 1})


def test_empty_ean_rejected():
    with pytest.raises(ValueError, match="non-empty string"):
        optimize_basket([StorePrices("A", prices={"": 1.0})], {"": 1})


def test_non_store_element_rejected():
    bad_stores: list[Any] = [("A", {"x": 1.0})]
    with pytest.raises(TypeError, match="StorePrices"):
        optimize_basket(bad_stores, {"x": 1})


def test_basket_must_be_a_mapping():
    bad_basket: Any = [("x", 1)]
    with pytest.raises(TypeError, match="mapping"):
        optimize_basket([StorePrices("A", prices={"x": 1.0})], bad_basket)


def test_none_price_means_not_carried():
    """An explicit None is the same as a missing key: the store does not
    carry the item and never competes for 'complete'."""
    stores = [
        StorePrices("A", "A", "alpha", {"x": 1.00, "y": None}),
        StorePrices("B", "B", "beta", {"x": 2.00, "y": 2.00}),
    ]
    res = optimize_basket(stores, {"x": 1, "y": 1})
    assert res.single is not None
    assert res.single.store_id == "B"
    assert res.single.total == Decimal("4.00")


def test_chain_code_is_optional_metadata():
    """Coverage comparability is defined per store, not per chain: two
    stores of the same chain with different prices are still comparable,
    and an empty chain_code does not crash coverage."""
    stores = [
        StorePrices("A", "A", "", {"x": 1.00, "y": 2.00}),
        StorePrices("B", "B", "", {"x": 3.00, "y": 1.00}),
    ]
    res = optimize_basket(stores, {"x": 1, "y": 1})
    cov = {c.ean: c for c in res.coverage.per_item}
    assert cov["x"].comparable is True
    assert cov["x"].chains_with_price == 0  # no chain codes given
    # Pair (A,B): x min 1 (A), y min 1 (B) -> 2.00 < single 3.00, but the
    # €1.00 saving is below the €2.00 floor (issue #147) -> single stands.
    assert res.recommendation == "single"
    assert res.pair is not None
    assert res.pair.total == Decimal("2.00")
    assert res.pair.saving_vs_single == Decimal("1.00")
