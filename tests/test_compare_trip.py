"""Fixture tests for the compare-trip maths (issue bureksirovic-web/cjena-hr#893).

Pure-function tests of ``service/compare_trip.py`` — no database, no network.
These prove the acceptance criterion that the NET SAVING arithmetic is
unit-tested, INCLUDING the "city lacks items" case: when a candidate city
cannot supply the basket (its total is unknown), ``net_saving`` returns
None rather than a fabricated number, and the items missing at that option
are reported BY NAME (never silently dropped).

Falsification standard: every test here fails if the corresponding pure
function is wrong or removed. The endpoint-level behaviour (the 400 signal
for a town with no coordinates, the candidate ranking, the missing-items
report) is exercised in tests/test_api_compare_trip.py against an in-memory
FakePool, and end-to-end against cjena_893_scratch in
tests/test_api_compare_trip_realdb.py.
"""

from __future__ import annotations

from decimal import Decimal

import pytest

from service.compare_trip import (
    DEFAULT_KM_COST,
    DEFAULT_RADIUS_KM,
    ROAD_FACTOR,
    haversine_km,
    items_missing,
    net_saving,
    quant_km,
    road_km,
    town_centroid,
    travel_cost,
    travel_km,
)


# ---------------------------------------------------------------------------
# Defaults and the road factor (issue #893 spec).
# ---------------------------------------------------------------------------


def test_defaults_match_issue_spec():
    assert DEFAULT_RADIUS_KM == 40.0
    assert DEFAULT_KM_COST == Decimal("0.20")
    assert ROAD_FACTOR == Decimal("1.3")


# ---------------------------------------------------------------------------
# road_km / travel_km / travel_cost — exact Decimal arithmetic.
# ---------------------------------------------------------------------------


def test_road_km_applies_1_3_factor():
    # 10.0 km straight → 13.0 km road.
    assert road_km(10.0) == Decimal("13.00")
    # Quantised to 0.01 km.
    assert road_km(12.9) == Decimal("16.77")  # 12.9 * 1.3 = 16.77


def test_travel_km_round_trip_doubles():
    road = Decimal("16.77")
    assert travel_km(road, True) == Decimal("33.54")
    assert travel_km(road, False) == Decimal("16.77")


def test_travel_cost_is_km_times_rate_quantised():
    # 33.54 km at €0.20/km = €6.708 → €6.71 (ROUND_HALF_UP to cents).
    assert travel_cost(Decimal("33.54"), Decimal("0.20")) == Decimal("6.71")
    # One-way: 16.77 * 0.20 = 3.354 → 3.35.
    assert travel_cost(Decimal("16.77"), Decimal("0.20")) == Decimal("3.35")


# ---------------------------------------------------------------------------
# net_saving — the core arithmetic (acceptance criterion 3).
# ---------------------------------------------------------------------------


def test_net_saving_subtracts_city_total_and_travel_cost():
    # local 50.00, city 40.00, travel 6.71 → 50 - 40 - 6.71 = 3.29.
    assert net_saving(Decimal("50.00"), Decimal("40.00"), Decimal("6.71")) == Decimal(
        "3.29"
    )


def test_net_saving_can_be_negative_trip_not_worth_it():
    # The trip costs more than it saves: 50 - 55 - 6.71 = -11.71.
    assert net_saving(Decimal("50.00"), Decimal("55.00"), Decimal("6.71")) == Decimal(
        "-11.71"
    )


def test_net_saving_is_none_when_city_total_unknown():
    # CITY LACKS THE BASKET: no city total → no saving claim, never a
    # fabricated number. This is the acceptance criterion's hard case.
    assert net_saving(Decimal("50.00"), None, Decimal("6.71")) is None


def test_net_saving_is_none_when_local_total_unknown():
    # A local basket with no complete store also gets no saving claim.
    assert net_saving(None, Decimal("40.00"), Decimal("6.71")) is None


def test_net_saving_is_none_when_both_totals_unknown():
    assert net_saving(None, None, Decimal("6.71")) is None


# ---------------------------------------------------------------------------
# town_centroid — the coordinate rule and the no-coords signal (criterion 2).
# ---------------------------------------------------------------------------


def test_town_centroid_averages_stores_with_both_coords():
    # Two stores with coords, one with only lat (ignored).
    c = town_centroid([(45.0, 18.0), (46.0, 19.0), (47.0, None)], None)
    assert c == pytest.approx((45.5, 18.5))


def test_town_centroid_falls_back_to_town_row():
    # No store has coords → the town row's own coords are the fallback.
    c = town_centroid([(45.0, None), (None, 18.0)], (45.3, 18.4))
    assert c == pytest.approx((45.3, 18.4))


def test_town_centroid_is_none_when_neither_exists():
    # THE SIGNAL: no store coords AND no town-row coords → None. The
    # endpoint raises 400 here so the UI hides the card (acceptance
    # criterion 2), never showing a wrong distance.
    assert town_centroid([(45.0, None), (None, None)], (None, None)) is None
    assert town_centroid([], (None, 18.0)) is None
    assert town_centroid([], None) is None


# ---------------------------------------------------------------------------
# items_missing — reported BY NAME, never silently dropped.
# ---------------------------------------------------------------------------


def test_items_missing_lists_items_no_store_carries():
    basket = {"A": 1, "B": 1, "C": 1}
    # Store 1 carries A and B; store 2 carries C. Nobody carries nothing
    # here, so nothing is missing across the town.
    stores = [{"A": 1.0, "B": 2.0, "C": None}, {"A": None, "B": None, "C": 3.0}]
    assert items_missing(basket, stores) == []


def test_items_missing_reports_item_carried_by_no_store():
    basket = {"A": 1, "B": 1, "C": 1}
    # Neither store carries C (missing key OR None price both mean absent).
    stores = [{"A": 1.0, "B": 2.0}, {"A": None, "B": 3.0, "C": None}]
    assert items_missing(basket, stores) == ["C"]


def test_items_missing_empty_when_no_stores():
    # A town with no stores at all: every item is missing.
    assert items_missing({"A": 1, "B": 1}, []) == ["A", "B"]


# ---------------------------------------------------------------------------
# haversine_km — great-circle distance, 0.0 for identical points.
# ---------------------------------------------------------------------------


def test_haversine_identical_points_is_zero():
    assert haversine_km(45.0, 18.0, 45.0, 18.0) == pytest.approx(0.0, abs=1e-9)


def test_haversine_known_distance():
    # Zagreb (45.815, 15.982) → Đakovo (45.308, 18.411) is ~200 km.
    d = haversine_km(45.815, 15.982, 45.308, 18.411)
    assert 190.0 < d < 210.0


def test_quant_km_rounds_half_up():
    assert quant_km(12.345) == Decimal("12.35")
    assert quant_km(12.344) == Decimal("12.34")
