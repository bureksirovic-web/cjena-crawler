"""Compare-trip maths for GET /v2/basket/compare-trip (issue #893).

Pure functions only — no database, no network, no I/O. The endpoint
(service/routers/v2.py) prepares the inputs (store prices, town
coordinates) and calls these; the fixture tests (tests/test_compare_trip*.py)
exercise them without a database.

The owner's question, verbatim (issue bureksirovic-web/cjena-hr#89):

    "for someone in the village, we need to compare their shopping list
    price in the local store vs visiting the nearest city supermarkets —
    whether or not it's worth it for them to visit the city."

Per candidate town the endpoint reports (issue spec):
  - the best single store and its total;
  - the best two-store split and its total;
  - travel km and travel cost;
  - the NET SAVING: local total - city total - travel cost;
  - the items missing at that option, BY NAME, never silently dropped.

This module owns the travel/saving arithmetic and the two pure reductions
the endpoint needs:

* ``road_km`` / ``travel_km`` / ``travel_cost`` — the road-factor and
  round-trip rules, exact Decimal arithmetic, quantised like every money
  value in this repo (integer cents, ROUND_HALF_UP);
* ``net_saving`` — local - city - travel, None when either total is
  unknown (a city that cannot supply the basket never gets a saving
  claim, never a fabricated one);
* ``town_centroid`` — the centroid of the stores that HAVE coordinates,
  falling back to the town row's own coordinates, None when neither
  exists (the endpoint signals that case; the UI hides the card rather
  than show a wrong distance — acceptance criterion 2);
* ``items_missing`` — the basket items NO store in a town carries. These
  are reported by name in the response; an option that lacks items is
  degraded, never silently complete.

Money convention (mirrors service/basket_opt.py): all arithmetic is exact
Decimal; every EUR value returned is quantised to cents with ROUND_HALF_UP;
kilometres are quantised to 0.01 km. ``km_cost`` is EUR per kilometre.
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

__all__ = [
    "ROAD_FACTOR",
    "DEFAULT_RADIUS_KM",
    "DEFAULT_KM_COST",
    "MAX_RADIUS_KM",
    "MAX_KM_COST",
    "quant_km",
    "road_km",
    "travel_km",
    "travel_cost",
    "net_saving",
    "town_centroid",
    "items_missing",
    "haversine_km",
]

#: Straight-line → road distance factor (issue #893: "straight-line
#: distance × 1.3 road factor"). Exact Decimal, not float.
ROAD_FACTOR = Decimal("1.3")

#: Issue #893 defaults.
DEFAULT_RADIUS_KM = 40.0
DEFAULT_KM_COST = Decimal("0.20")
MAX_RADIUS_KM = 500.0
MAX_KM_COST = Decimal("10.00")

_CENTS = Decimal("0.01")
_KM_STEP = Decimal("0.01")


def quant_km(km: Any) -> Decimal:
    """Quantise a kilometre value to 0.01 km, ROUND_HALF_UP."""
    return Decimal(str(km)).quantize(_KM_STEP, rounding=ROUND_HALF_UP)


def road_km(straight_km: Any, road_factor: Decimal = ROAD_FACTOR) -> Decimal:
    """Straight-line km → road km (the ×1.3 factor), quantised."""
    return (quant_km(straight_km) * road_factor).quantize(
        _KM_STEP, rounding=ROUND_HALF_UP
    )


def travel_km(road: Decimal, round_trip: bool) -> Decimal:
    """The driven distance for one city visit: the road distance, doubled
    for a round trip (issue #893: round_trip defaults to true)."""
    return road * (2 if round_trip else 1)


def travel_cost(driven_km: Decimal, km_cost: Decimal) -> Decimal:
    """EUR cost of the drive: driven km × EUR-per-km, quantised to cents."""
    return (driven_km * km_cost).quantize(_CENTS, rounding=ROUND_HALF_UP)


def net_saving(
    local_total: Decimal | None, city_total: Decimal | None, cost: Decimal
) -> Decimal | None:
    """``local - city - travel`` in EUR.

    None whenever a total is unknown — a city that cannot supply the
    basket (or a local basket with no complete store) gets NO saving
    claim, never a fabricated one. A negative result means the trip does
    not pay ("ne isplati se"); the sign is the caller's/UI's to phrase.
    """
    if local_total is None or city_total is None:
        return None
    return (local_total - city_total - cost).quantize(_CENTS, rounding=ROUND_HALF_UP)


def town_centroid(
    store_coords: Iterable[tuple[Any, Any]],
    town_row: tuple[Any, Any] | None,
) -> tuple[float, float] | None:
    """The town's centroid, per issue #893's rule.

    Built from the stores that HAVE coordinates (a store counts only when
    BOTH lat and lon are present); stores without coordinates never drag
    the centroid. When no store has coordinates, the town row's own
    coordinates are the fallback. None when neither exists — the signal
    the endpoint raises so the UI hides the trip card instead of showing
    a wrong distance (acceptance criterion 2).
    """
    lats: list[float] = []
    lons: list[float] = []
    for lat, lon in store_coords:
        if lat is None or lon is None:
            continue
        lats.append(float(lat))
        lons.append(float(lon))
    if lats:
        return sum(lats) / len(lats), sum(lons) / len(lons)
    if town_row is not None and town_row[0] is not None and town_row[1] is not None:
        return float(town_row[0]), float(town_row[1])
    return None


def items_missing(
    basket: Mapping[str, Any], stores: Iterable[Mapping[str, Any]]
) -> list[str]:
    """Basket items NO store carries (a missing key or a None price both
    mean "not carried"). Reported BY NAME in the response — an item is
    never silently dropped from an option (issue #893)."""
    store_list = list(stores)
    return [
        ean for ean in basket if all(store.get(ean) is None for store in store_list)
    ]


def haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Great-circle distance between two lat/lon points, in km.

    Same formula the candidate-town SQL uses (``6371 * acos(...)`` with the
    cos/sin expansion), so the Python-side distance and the SQL-side filter
    agree to floating-point tolerance. Returns 0.0 for identical points.
    """
    r = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = p2 - p1
    dl = math.radians(lon2) - math.radians(lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))
