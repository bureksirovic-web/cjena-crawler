"""Tests for OSM municipality assignment + polygon adjacency (cjena-crawler#313).

RC1 part 1. These are pure-geometry tests: no database, no network. They pin
the behaviour the data script (scripts/osm_municipality_assign.py) and the
service's adjacency-aware nearby lookup rely on:

  * WKT POLYGON / MULTIPOLYGON parsing into rings,
  * ray-casting point-in-polygon (including holes via even-odd),
  * municipality assignment for a coordinate (name or None),
  * polygon adjacency (shared boundary within a tolerance),
  * settlement centroid lookup from OSM place nodes.

TDD note: these tests fail before service/osm_geo.py exists (ImportError) and
pass after — the module is new in this PR.
"""

from __future__ import annotations

import math

import pytest

from service import osm_geo

# A unit square ring (lon, lat), closed.
SQUARE = "POLYGON ((0 0, 1 0, 1 1, 0 1, 0 0))"
# A square with a square hole in the middle (even-odd: hole is "outside").
SQUARE_WITH_HOLE = "POLYGON ((0 0, 4 0, 4 4, 0 4, 0 0), (1 1, 3 1, 3 3, 1 3, 1 1))"
# Two disjoint squares as a MULTIPOLYGON.
TWO_SQUARES = "MULTIPOLYGON (((0 0, 1 0, 1 1, 0 1, 0 0)), ((2 0, 3 0, 3 1, 2 1, 2 0)))"


def poly(name: str, wkt: str) -> osm_geo.Polygon:
    """Build a Polygon from a WKT string (test helper)."""
    return osm_geo.Polygon(name=name, rings=osm_geo.parse_wkt_rings(wkt))


def store(key: str, lat: float | None, lon: float | None) -> osm_geo.StoreRow:
    """Build a StoreRow (test helper)."""
    return osm_geo.StoreRow(key=key, lat=lat, lon=lon)


def test_parse_wkt_polygon_single_ring():
    rings = osm_geo.parse_wkt_rings(SQUARE)
    assert len(rings) == 1
    assert rings[0][0] == (0.0, 0.0)
    assert rings[0][-1] == (0.0, 0.0)  # closed


def test_parse_wkt_polygon_with_hole_has_two_rings():
    rings = osm_geo.parse_wkt_rings(SQUARE_WITH_HOLE)
    assert len(rings) == 2


def test_parse_wkt_multipolygon_flattens_to_rings():
    rings = osm_geo.parse_wkt_rings(TWO_SQUARES)
    assert len(rings) == 2


def test_parse_wkt_rejects_garbage():
    with pytest.raises(ValueError):
        osm_geo.parse_wkt_rings("NOT A POLYGON")


def test_point_in_ring_inside_and_outside():
    ring = osm_geo.parse_wkt_rings(SQUARE)[0]
    assert osm_geo.point_in_ring(0.5, 0.5, ring) is True
    assert osm_geo.point_in_ring(1.5, 0.5, ring) is False
    assert osm_geo.point_in_ring(-0.1, 0.5, ring) is False


def test_point_in_polygon_respects_hole():
    rings = osm_geo.parse_wkt_rings(SQUARE_WITH_HOLE)
    # Inside outer, outside hole -> True
    assert osm_geo.point_in_polygon(0.5, 0.5, rings) is True
    # Inside the hole -> False (even-odd)
    assert osm_geo.point_in_polygon(2.0, 2.0, rings) is False
    # Outside everything -> False
    assert osm_geo.point_in_polygon(9.0, 9.0, rings) is False


def test_point_in_multipolygon_any_subpolygon():
    rings = osm_geo.parse_wkt_rings(TWO_SQUARES)
    assert osm_geo.point_in_polygon(0.5, 0.5, rings) is True
    assert osm_geo.point_in_polygon(2.5, 0.5, rings) is True
    assert osm_geo.point_in_polygon(1.5, 0.5, rings) is False


def test_assign_municipality_returns_containing_name():
    polygons = [poly("A", SQUARE), poly("B", TWO_SQUARES)]
    assert osm_geo.assign_municipality(0.5, 0.5, polygons) == "A"
    assert osm_geo.assign_municipality(2.5, 0.5, polygons) == "B"
    # No polygon contains (5,5)
    assert osm_geo.assign_municipality(5.0, 5.0, polygons) is None


def test_assign_municipality_hole_is_not_assigned():
    polygons = [poly("H", SQUARE_WITH_HOLE)]
    assert osm_geo.assign_municipality(2.0, 2.0, polygons) is None
    assert osm_geo.assign_municipality(0.5, 0.5, polygons) == "H"


def test_min_boundary_distance_touching_is_zero():
    a = osm_geo.parse_wkt_rings(SQUARE)[0]
    # Square sharing the edge x=1 with the first square.
    b = osm_geo.parse_wkt_rings("POLYGON ((1 0, 2 0, 2 1, 1 1, 1 0))")[0]
    assert osm_geo.min_boundary_distance(a, b) == pytest.approx(0.0, abs=1e-9)


def test_min_boundary_distance_separated():
    a = osm_geo.parse_wkt_rings(SQUARE)[0]
    b = osm_geo.parse_wkt_rings("POLYGON ((3 0, 4 0, 4 1, 3 1, 3 0))")[0]
    # Closest boundaries are x=1 (of a) and x=3 (of b): distance 2.
    assert osm_geo.min_boundary_distance(a, b) == pytest.approx(2.0, abs=1e-9)


def test_min_boundary_distance_diagonal_gap():
    a = osm_geo.parse_wkt_rings(SQUARE)[0]
    b = osm_geo.parse_wkt_rings("POLYGON ((2 2, 3 2, 3 3, 2 3, 2 2))")[0]
    # a's corner (1,1) to b's corner (2,2): distance sqrt(2).
    assert osm_geo.min_boundary_distance(a, b) == pytest.approx(math.sqrt(2), abs=1e-9)


def test_polygon_adjacency_shared_edge():
    polys = [
        poly("A", SQUARE),
        poly("B", "POLYGON ((1 0, 2 0, 2 1, 1 1, 1 0))"),
        poly("C", "POLYGON ((5 5, 6 5, 6 6, 5 6, 5 5))"),
    ]
    adj = osm_geo.polygon_adjacency(polys, tol=0.01)
    pairs = {frozenset(p) for p in adj}
    assert frozenset({"A", "B"}) in pairs  # share an edge
    assert frozenset({"A", "C"}) not in pairs  # far apart
    assert frozenset({"B", "C"}) not in pairs


def test_polygon_adjacency_tol_absorbs_small_gap():
    # Two squares separated by a 0.005-degree gap: adjacent only if tol >= gap.
    polys = [
        poly("A", SQUARE),
        poly("B", "POLYGON ((1.005 0, 2.005 0, 2.005 1, 1.005 1, 1.005 0))"),
    ]
    assert frozenset({"A", "B"}) in {
        frozenset(p) for p in osm_geo.polygon_adjacency(polys, tol=0.01)
    }
    assert frozenset({"A", "B"}) not in {
        frozenset(p) for p in osm_geo.polygon_adjacency(polys, tol=0.001)
    }


def test_settlement_centroid_finds_named_place():
    places: list[dict[str, object]] = [
        {"name": "Zagreb", "lat": 45.8, "lon": 15.9, "place": "city"},
        {"name": "Osijek", "lat": 45.5, "lon": 18.6, "place": "city"},
    ]
    assert osm_geo.settlement_centroid("Zagreb", places) == (15.9, 45.8)
    assert osm_geo.settlement_centroid("Nowhere", places) is None


def test_settlement_centroid_prefers_exact_case_insensitive():
    places: list[dict[str, object]] = [
        {"name": "zagreb", "lat": 45.8, "lon": 15.9, "place": "city"}
    ]
    assert osm_geo.settlement_centroid("Zagreb", places) == (15.9, 45.8)


def test_assignment_reasons_no_coordinate():
    # A store without coordinates gets reason "no_coordinate".
    stores = [store("s1", None, None)]
    polygons = [poly("A", SQUARE)]
    out = osm_geo.assign_stores(stores, polygons)
    assert out["s1"]["municipality"] is None
    assert out["s1"]["reason"] == "no_coordinate"


def test_assignment_reasons_no_polygon_match():
    # A store with coordinates outside every polygon gets "no_polygon_match".
    stores = [store("s1", 50.0, 20.0)]
    polygons = [poly("A", SQUARE)]
    out = osm_geo.assign_stores(stores, polygons)
    assert out["s1"]["municipality"] is None
    assert out["s1"]["reason"] == "no_polygon_match"


def test_assignment_success():
    stores = [store("s1", 0.5, 0.5)]
    polygons = [poly("A", SQUARE)]
    out = osm_geo.assign_stores(stores, polygons)
    assert out["s1"]["municipality"] == "A"
    assert out["s1"]["reason"] is None
    # No settlements supplied -> settlement is None.
    assert out["s1"]["settlement"] is None


def test_assignment_with_settlements():
    # A settlement polygon nested inside the municipality polygon.
    stores = [store("s1", 0.5, 0.5)]
    polygons = [poly("M", SQUARE)]
    settlements = [
        poly("Town", "POLYGON ((0.2 0.2, 0.8 0.2, 0.8 0.8, 0.2 0.8, 0.2 0.2))")
    ]
    out = osm_geo.assign_stores(stores, polygons, settlements)
    assert out["s1"]["municipality"] == "M"
    assert out["s1"]["settlement"] == "Town"


def test_assignment_settlement_none_when_outside():
    stores = [store("s1", 0.5, 0.5)]
    polygons = [poly("M", SQUARE)]
    # Settlement far away -> store has a municipality but no settlement.
    settlements = [poly("Far", "POLYGON ((5 5, 6 5, 6 6, 5 6, 5 5))")]
    out = osm_geo.assign_stores(stores, polygons, settlements)
    assert out["s1"]["municipality"] == "M"
    assert out["s1"]["settlement"] is None


def test_build_bbox_index_and_find_containing():
    polygons = [poly("A", SQUARE)]
    index = osm_geo.build_bbox_index(polygons)
    assert osm_geo.find_containing(index, 0.5, 0.5) == "A"
    assert osm_geo.find_containing(index, 5.0, 5.0) is None
    # bbox excludes a point outside the box even though it is "near".
    assert osm_geo.find_containing(index, 1.5, 0.5) is None
