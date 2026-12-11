"""Tests for OSM municipality assignment + polygon adjacency (cjena-crawler#313).

RC1 part 1. These are pure-geometry tests: no database, no network. They pin
the behaviour the data script (scripts/osm_municipality_assign.py) and the
service's adjacency-aware nearby lookup rely on:

  * WKT POLYGON / MULTIPOLYGON parsing into COMPONENT polygons (grouping
    preserved, Luna FIX finding 2),
  * ray-casting point-in-polygon (holes via even-odd WITHIN a component;
    components evaluated independently, so overlapping components never
    double-count into "outside"),
  * the boundary rule: a point exactly on a ring's edge or vertex counts as
    CONTAINED (Luna FIX finding 1),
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
# Two OVERLAPPING squares as a MULTIPOLYGON: the pre-fix flat-ring even-odd
# counted a point inside both components twice (parity even -> "outside").
OVERLAPPING = "MULTIPOLYGON (((0 0, 2 0, 2 2, 0 2, 0 0)), ((1 1, 3 1, 3 3, 1 3, 1 1)))"


def poly(name: str, wkt: str) -> osm_geo.Polygon:
    """Build a Polygon from a WKT string (test helper)."""
    return osm_geo.Polygon(name=name, components=osm_geo.parse_wkt_rings(wkt))


def store(key: str, lat: float | None, lon: float | None) -> osm_geo.StoreRow:
    """Build a StoreRow (test helper)."""
    return osm_geo.StoreRow(key=key, lat=lat, lon=lon)


def test_parse_wkt_polygon_single_component():
    components = osm_geo.parse_wkt_rings(SQUARE)
    assert len(components) == 1
    rings = components[0]
    assert len(rings) == 1
    assert rings[0][0] == (0.0, 0.0)
    assert rings[0][-1] == (0.0, 0.0)  # closed


def test_parse_wkt_polygon_with_hole_keeps_rings_in_one_component():
    components = osm_geo.parse_wkt_rings(SQUARE_WITH_HOLE)
    assert len(components) == 1
    assert len(components[0]) == 2  # outer + hole stay together


def test_parse_wkt_multipolygon_preserves_component_grouping():
    components = osm_geo.parse_wkt_rings(TWO_SQUARES)
    assert len(components) == 2  # one component per sub-polygon, NOT flattened
    assert all(len(rings) == 1 for rings in components)


def test_parse_wkt_rejects_garbage():
    with pytest.raises(ValueError):
        osm_geo.parse_wkt_rings("NOT A POLYGON")


def test_point_in_ring_inside_and_outside():
    ring = osm_geo.parse_wkt_rings(SQUARE)[0][0]
    assert osm_geo.point_in_ring(0.5, 0.5, ring) is True
    assert osm_geo.point_in_ring(1.5, 0.5, ring) is False
    assert osm_geo.point_in_ring(-0.1, 0.5, ring) is False


def test_point_in_ring_on_edge_midpoint_is_contained():
    # Luna FIX finding 1: boundary points count as CONTAINED. Midpoints of
    # the four axis-aligned edges of the unit square.
    ring = osm_geo.parse_wkt_rings(SQUARE)[0][0]
    assert osm_geo.point_in_ring(0.5, 0.0, ring) is True
    assert osm_geo.point_in_ring(1.0, 0.5, ring) is True
    assert osm_geo.point_in_ring(0.5, 1.0, ring) is True
    assert osm_geo.point_in_ring(0.0, 0.5, ring) is True


def test_point_in_ring_on_diagonal_edge_is_contained():
    # Diagonal edge (2 0)-(0 2): its midpoint (1 1) and another point on it
    # (0.5 1.5, x + y = 2) are exactly on the ring.
    tri = osm_geo.parse_wkt_rings("POLYGON ((0 0, 2 0, 0 2, 0 0))")[0][0]
    assert osm_geo.point_in_ring(1.0, 1.0, tri) is True
    assert osm_geo.point_in_ring(0.5, 1.5, tri) is True
    # Strictly inside (0.5 0.25: below the diagonal) / outside unchanged.
    assert osm_geo.point_in_ring(0.5, 0.25, tri) is True
    assert osm_geo.point_in_ring(1.5, 1.5, tri) is False


def test_point_in_ring_on_vertex_is_contained():
    ring = osm_geo.parse_wkt_rings(SQUARE)[0][0]
    assert osm_geo.point_in_ring(0.0, 0.0, ring) is True
    assert osm_geo.point_in_ring(1.0, 1.0, ring) is True


def test_point_in_ring_closing_edge_is_contained():
    # The closing edge (last vertex -> first vertex) counts as an edge.
    ring = osm_geo.parse_wkt_rings(SQUARE)[0][0]
    assert osm_geo.point_in_ring(0.0, 0.5, ring) is True  # edge (0 1)-(0 0)
    # An UNCLOSED ring: the implicit closing edge (1 1)->(0 0) is still an
    # edge; (0.5 0.5) lies exactly on it.
    unclosed = [(0.0, 0.0), (1.0, 0.0), (1.0, 1.0)]
    assert osm_geo.point_in_ring(0.5, 0.5, unclosed) is True
    assert osm_geo.point_in_ring(0.75, 0.25, unclosed) is True  # strictly inside
    assert osm_geo.point_in_ring(0.25, 0.75, unclosed) is False  # outside


def test_point_in_polygon_respects_hole():
    rings = osm_geo.parse_wkt_rings(SQUARE_WITH_HOLE)[0]
    # Inside outer, outside hole -> True
    assert osm_geo.point_in_polygon(0.5, 0.5, rings) is True
    # Inside the hole -> False (even-odd)
    assert osm_geo.point_in_polygon(2.0, 2.0, rings) is False
    # Outside everything -> False
    assert osm_geo.point_in_polygon(9.0, 9.0, rings) is False


def test_point_in_polygon_on_hole_edge_is_contained():
    # Boundary rule applies to hole edges too: a point exactly on a hole's
    # edge (midpoint or vertex) is CONTAINED.
    rings = osm_geo.parse_wkt_rings(SQUARE_WITH_HOLE)[0]
    assert osm_geo.point_in_polygon(2.0, 1.0, rings) is True  # hole edge midpoint
    assert osm_geo.point_in_polygon(1.0, 1.0, rings) is True  # hole vertex
    assert osm_geo.point_in_polygon(3.0, 2.0, rings) is True  # hole edge midpoint
    # Just inside the hole (strictly) stays excluded.
    assert osm_geo.point_in_polygon(1.5, 1.5, rings) is False


def test_point_in_components_any_subpolygon():
    components = osm_geo.parse_wkt_rings(TWO_SQUARES)
    assert osm_geo.point_in_components(0.5, 0.5, components) is True
    assert osm_geo.point_in_components(2.5, 0.5, components) is True
    assert osm_geo.point_in_components(1.5, 0.5, components) is False


def test_point_in_overlapping_multipolygon_components_are_independent():
    # Luna FIX finding 2: a point inside BOTH overlapping components is
    # contained. The old flattening double-counted it (2 rings -> even ->
    # "outside"); per-component evaluation must say True.
    components = osm_geo.parse_wkt_rings(OVERLAPPING)
    assert len(components) == 2
    assert osm_geo.point_in_components(1.5, 1.5, components) is True  # in both
    assert osm_geo.point_in_components(0.5, 0.5, components) is True  # first only
    assert osm_geo.point_in_components(2.5, 2.5, components) is True  # second only
    assert osm_geo.point_in_components(5.0, 5.0, components) is False  # neither
    # Demonstration of the old bug mode: feeding the flattened rings to the
    # per-component even-odd test double-counts the overlap region.
    flat = [ring for rings in components for ring in rings]
    assert osm_geo.point_in_polygon(1.5, 1.5, flat) is False


def test_assign_municipality_returns_containing_name():
    polygons = [poly("A", SQUARE), poly("B", TWO_SQUARES)]
    assert osm_geo.assign_municipality(0.5, 0.5, polygons) == "A"
    assert osm_geo.assign_municipality(2.5, 0.5, polygons) == "B"
    # No polygon contains (5,5)
    assert osm_geo.assign_municipality(5.0, 5.0, polygons) is None


def test_assign_municipality_boundary_point_is_assigned():
    # Boundary rule: a store exactly on the polygon edge is assigned to it.
    polygons = [poly("A", SQUARE)]
    assert osm_geo.assign_municipality(0.5, 0.0, polygons) == "A"  # edge midpoint
    assert osm_geo.assign_municipality(1.0, 1.0, polygons) == "A"  # vertex


def test_assign_municipality_overlapping_multipolygon():
    # A MULTIPOLYGON municipality whose components overlap: a point in the
    # overlap is assigned to it (the old flattening left it unassigned).
    polygons = [poly("M", OVERLAPPING)]
    assert osm_geo.assign_municipality(1.5, 1.5, polygons) == "M"


def test_assign_municipality_hole_is_not_assigned():
    polygons = [poly("H", SQUARE_WITH_HOLE)]
    assert osm_geo.assign_municipality(2.0, 2.0, polygons) is None
    assert osm_geo.assign_municipality(0.5, 0.5, polygons) == "H"


def test_min_boundary_distance_touching_is_zero():
    a = osm_geo.parse_wkt_rings(SQUARE)[0][0]
    # Square sharing the edge x=1 with the first square.
    b = osm_geo.parse_wkt_rings("POLYGON ((1 0, 2 0, 2 1, 1 1, 1 0))")[0][0]
    assert osm_geo.min_boundary_distance(a, b) == pytest.approx(0.0, abs=1e-9)


def test_min_boundary_distance_separated():
    a = osm_geo.parse_wkt_rings(SQUARE)[0][0]
    b = osm_geo.parse_wkt_rings("POLYGON ((3 0, 4 0, 4 1, 3 1, 3 0))")[0][0]
    # Closest boundaries are x=1 (of a) and x=3 (of b): distance 2.
    assert osm_geo.min_boundary_distance(a, b) == pytest.approx(2.0, abs=1e-9)


def test_min_boundary_distance_diagonal_gap():
    a = osm_geo.parse_wkt_rings(SQUARE)[0][0]
    b = osm_geo.parse_wkt_rings("POLYGON ((2 2, 3 2, 3 3, 2 3, 2 2))")[0][0]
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
