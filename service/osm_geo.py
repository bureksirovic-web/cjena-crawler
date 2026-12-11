"""OSM municipality assignment + polygon adjacency (cjena-crawler#313, RC1 part 1).

Pure geometry helpers — no I/O, no database, no network. The data script
(``scripts/osm_municipality_assign.py``) loads the OSM extract and the store
rows, calls these functions, and writes the artifact the service reads; this
module is the single source of truth for the geometry so the script, the
tests, and any future caller agree on what "inside a municipality", "adjacent"
and "centroid" mean.

Coordinates are ``(lon, lat)`` pairs in degrees (WKT order). Distances are in
degrees unless noted; callers that need kilometres convert with the earth
radius. This mirrors the degree-space reasoning the rest of the codebase uses
for ``earth_box``/``earth_distance`` bounds.

Design notes (why degree-space, why these tolerances):
  * ``ADJACENCY_TOL_DEG`` absorbs Geofabrik digitisation gaps: two
    municipalities that share a border are usually digitised with sub-100 m
    mismatches, so adjacency is "boundaries within a small tolerance", not
    "boundaries exactly touching".
  * Point-in-polygon uses even-odd ray casting WITHIN one component (an
    inner ring flips the parity, so holes are excluded) without needing ring
    orientation. The components of a MULTIPOLYGON are evaluated
    independently: a point inside ANY component is contained, so overlapping
    components never double-count into "outside" (cjena-crawler#313, Luna
    FIX finding 2).
  * Boundary rule (cjena-crawler#313, Luna FIX finding 1): a point exactly
    on a ring's edge or vertex counts as CONTAINED — a store on a
    municipality boundary belongs to that municipality. On a boundary shared
    by two polygons, the first polygon in iteration order wins.
"""

from __future__ import annotations

import math
import re
from collections.abc import Iterable, Sequence
from typing import NotRequired, TypedDict

__all__ = [
    "ADJACENCY_TOL_DEG",
    "parse_wkt_rings",
    "point_in_ring",
    "point_in_polygon",
    "point_in_components",
    "assign_municipality",
    "build_bbox_index",
    "find_containing",
    "min_boundary_distance",
    "polygons_adjacent",
    "polygon_adjacency",
    "settlement_centroid",
    "assign_stores",
]

#: Two municipalities count as adjacent when their boundaries come within this
#: many degrees (≈220 m at Croatian latitudes). Chosen to absorb Geofabrik
#: digitisation gaps while never bridging a gap wide enough to contain another
#: municipality.
ADJACENCY_TOL_DEG = 0.002

Coord = tuple[float, float]
Ring = list[Coord]
#: One component of a polygon: its outer ring first, then its holes. A
#: ``POLYGON`` is a single component; a ``MULTIPOLYGON`` is a list of them.
Component = list[Ring]


class Polygon(TypedDict):
    """A municipality polygon: one or more components.

    ``components`` comes from :func:`parse_wkt_rings` (each component is its
    outer ring followed by its holes, evaluated independently); ``name`` is
    the OSM name.
    """

    name: str
    components: list[Component]


class StoreRow(TypedDict):
    """Input row for :func:`assign_stores`."""

    key: str
    lat: float | None
    lon: float | None


class StoreAssignment(TypedDict):
    """Output of :func:`assign_stores` for one store."""

    municipality: str | None
    reason: str | None
    settlement: str | None
    #: Optional parse detail (e.g. why a CSV coordinate was invalid); only
    #: present when the caller records one (scripts/osm_municipality_assign.py).
    detail: NotRequired[str]


_COORD_RE = re.compile(r"\(([^()]+)\)")


def _orientation(a: Coord, b: Coord, c: Coord) -> float:
    return (b[0] - a[0]) * (c[1] - a[1]) - (b[1] - a[1]) * (c[0] - a[0])


def _on_segment(a: Coord, b: Coord, c: Coord) -> bool:
    """Is ``c`` collinear with ``a``–``b`` and within its bounding box?

    Exact arithmetic: a point whose coordinates lie exactly on the segment
    (including its endpoints) is on it; a collinear point beyond an endpoint
    is not. Handles axis-aligned and diagonal edges alike.
    """
    return (
        min(a[0], b[0]) <= c[0] <= max(a[0], b[0])
        and min(a[1], b[1]) <= c[1] <= max(a[1], b[1])
        and _orientation(a, b, c) == 0
    )


def _top_level_groups(s: str) -> list[str]:
    """Contents of each depth-0 parenthesis group in ``s``.

    ``"((a), (b)) ((c))"`` -> ``["(a), (b)", "(c)"]``: grouping at the outer
    nesting level only, so MULTIPOLYGON component grouping survives parsing.
    Raises ``ValueError`` on unbalanced parentheses.
    """
    groups: list[str] = []
    depth = 0
    start: int | None = None
    for i, ch in enumerate(s):
        if ch == "(":
            if depth == 0:
                start = i + 1
            depth += 1
        elif ch == ")":
            if depth == 0:
                raise ValueError(f"unbalanced parenthesis in WKT: {s!r}")
            depth -= 1
            if depth == 0 and start is not None:
                groups.append(s[start:i])
                start = None
    if depth != 0 or start is not None:
        raise ValueError(f"unbalanced parenthesis in WKT: {s!r}")
    return groups


def _parse_ring(ring_content: str) -> Ring:
    coords: Ring = []
    for pair in ring_content.split(","):
        parts = pair.split()
        if len(parts) != 2:
            raise ValueError(f"bad coordinate pair in WKT: {pair!r}")
        coords.append((float(parts[0]), float(parts[1])))
    if len(coords) < 3:
        raise ValueError(f"ring with fewer than 3 vertices: {ring_content!r}")
    return coords


def parse_wkt_rings(wkt: str) -> list[Component]:
    """Parse a WKT ``POLYGON`` or ``MULTIPOLYGON`` into component polygons.

    Returns one :data:`Component` per sub-polygon: a ``POLYGON`` yields a
    single component, a ``MULTIPOLYGON`` yields one component per
    sub-polygon. Each component is a list of rings — the outer ring first,
    then its holes — in WKT order (well-formed rings are closed: first ==
    last, but the geometry routines do not require it).

    Component grouping is preserved (cjena-crawler#313, Luna FIX finding 2):
    flattening every ring into one list would let overlapping MULTIPOLYGON
    components double-count in the even-odd test and misclassify a point
    inside two components as outside.

    Raises ``ValueError`` for anything that is not a polygon.
    """
    s = " ".join(wkt.split())
    if not s:
        raise ValueError("empty WKT")
    head = s.split(" ", 1)[0].upper()
    if head not in ("POLYGON", "MULTIPOLYGON"):
        raise ValueError(f"unsupported WKT geometry: {head!r}")
    groups = _top_level_groups(s)
    if not groups:
        raise ValueError("no rings found in WKT")
    if head == "POLYGON":
        # One component: every ring of the geometry belongs to it.
        component_groups = groups
    else:
        # MULTIPOLYGON: each top-level group is the geometry wrapper; the
        # groups INSIDE a wrapper are its components (outer ring + holes).
        component_groups = [g for wrapper in groups for g in _top_level_groups(wrapper)]
    components: list[Component] = []
    for group in component_groups:
        rings = [_parse_ring(c) for c in _COORD_RE.findall(group)]
        if not rings:
            raise ValueError("no rings found in WKT")
        components.append(rings)
    if not components:
        raise ValueError("no rings found in WKT")
    return components


def _on_ring_boundary(lon: float, lat: float, ring: Sequence[Coord]) -> bool:
    """True when the point lies exactly on one of the ring's edges.

    Checks every edge — including the closing edge from the last vertex back
    to the first, whether or not the ring repeats its first vertex — with an
    exact collinearity + bounding-box test (axis-aligned and diagonal edges
    alike, vertices included).
    """
    n = len(ring)
    if n < 3:
        return False
    p = (lon, lat)
    return any(_on_segment(ring[i], ring[(i + 1) % n], p) for i in range(n))


def _ring_contains_strict(lon: float, lat: float, ring: Sequence[Coord]) -> bool:
    """Crossing-number ray cast: True when strictly inside (boundary excluded).

    Counts edge crossings of a horizontal ray from ``(lon, lat)``; an odd
    count means inside. The standard even-odd test, robust to ring
    orientation. A point exactly on an edge is ambiguous for this test
    alone, which is why :func:`point_in_ring` checks the boundary first.
    """
    n = len(ring)
    if n < 3:
        return False
    inside = False
    j = n - 1
    for i in range(n):
        xi, yi = ring[i]
        xj, yj = ring[j]
        if (yi > lat) != (yj > lat) and lon < (xj - xi) * (lat - yi) / (yj - yi) + xi:
            inside = not inside
        j = i
    return inside


def point_in_ring(lon: float, lat: float, ring: Sequence[Coord]) -> bool:
    """Point-in-polygon for a single ring, boundary-inclusive.

    True when the point is strictly inside the ring OR lies exactly on one
    of its edges (vertices and the closing edge included). This is the
    module's ONE boundary rule (cjena-crawler#313, Luna FIX finding 1): a
    point on a boundary counts as CONTAINED, because a store sitting on a
    municipality boundary belongs to that municipality. Ray casting alone
    classifies a point exactly on an edge arbitrarily, so the explicit
    on-segment check runs first; interior points then use the crossing-number
    test, which is robust to ring orientation.
    """
    if _on_ring_boundary(lon, lat, ring):
        return True
    return _ring_contains_strict(lon, lat, ring)


def point_in_polygon(lon: float, lat: float, rings: Sequence[Sequence[Coord]]) -> bool:
    """Even-odd point-in-polygon over ONE component's rings (outer + holes).

    Boundary rule first: a point exactly on ANY ring's boundary (outer or
    hole) is contained. Otherwise even-odd parity: a point strictly inside
    an odd number of rings is inside; the hole of a polygon-with-hole flips
    the parity back to even, so holes are excluded. For a MULTIPOLYGON,
    evaluate each component with this function and combine the results with
    :func:`point_in_components` — do NOT flatten the components' rings into
    one list (that double-counts overlapping components).
    """
    for ring in rings:
        if _on_ring_boundary(lon, lat, ring):
            return True
    count = 0
    for ring in rings:
        if _ring_contains_strict(lon, lat, ring):
            count += 1
    return count % 2 == 1


def point_in_components(
    lon: float,
    lat: float,
    components: Sequence[Sequence[Sequence[Coord]]],
) -> bool:
    """True when the point is contained in ANY component (MULTIPOLYGON).

    Components are evaluated independently — each with its own even-odd
    test, boundary-inclusive — so a point inside two OVERLAPPING components
    is contained, not double-counted into "outside" (the pre-fix flattening
    bug, cjena-crawler#313 Luna FIX finding 2). A POLYGON is a
    single-component list, so this generalizes :func:`point_in_polygon`.
    """
    return any(point_in_polygon(lon, lat, rings) for rings in components)


def assign_municipality(
    lon: float, lat: float, polygons: Iterable[Polygon]
) -> str | None:
    """Return the ``name`` of the first polygon containing ``(lon, lat)``, else None.

    Containment is boundary-inclusive and component-aware: a polygon
    contains the point when ANY of its components does. On a boundary
    shared by two polygons, the first polygon in iteration order wins.
    """
    for poly in polygons:
        if point_in_components(lon, lat, poly["components"]):
            return poly["name"]
    return None


def _all_rings(
    components: Sequence[Sequence[Sequence[Coord]]],
) -> list[Sequence[Coord]]:
    """Flatten components into their rings (for bbox and segment scans)."""
    return [ring for rings in components for ring in rings]


def build_bbox_index(
    polygons: Iterable[Polygon],
) -> list[tuple[Polygon, tuple[float, float, float, float]]]:
    """Pair every polygon with its bounding box, for fast containment queries.

    The bbox check is four comparisons; the expensive ray-cast only runs for
    polygons whose bbox actually contains the point. Needed when the polygon
    set is large (the extract has 6,774 admin_level=8 settlements).
    """
    return [(p, _bbox(_all_rings(p["components"]))) for p in polygons]


def find_containing(
    indexed: Sequence[tuple[Polygon, tuple[float, float, float, float]]],
    lon: float,
    lat: float,
) -> str | None:
    """Name of the first bbox-indexed polygon containing ``(lon, lat)``, else None."""
    for poly, (x0, y0, x1, y1) in indexed:
        if (
            x0 <= lon <= x1
            and y0 <= lat <= y1
            and point_in_components(lon, lat, poly["components"])
        ):
            return poly["name"]
    return None


def _point_seg_dist(p: Coord, a: Coord, b: Coord) -> float:
    """Distance from point ``p`` to the segment ``a``–``b``."""
    px, py = p
    ax, ay = a
    bx, by = b
    dx, dy = bx - ax, by - ay
    if dx == 0 and dy == 0:
        return math.hypot(px - ax, py - ay)
    t = ((px - ax) * dx + (py - ay) * dy) / (dx * dx + dy * dy)
    t = max(0.0, min(1.0, t))
    cx, cy = ax + t * dx, ay + t * dy
    return math.hypot(px - cx, py - cy)


def _segments_intersect(p1: Coord, p2: Coord, p3: Coord, p4: Coord) -> bool:
    o1 = _orientation(p1, p2, p3)
    o2 = _orientation(p1, p2, p4)
    o3 = _orientation(p3, p4, p1)
    o4 = _orientation(p3, p4, p2)
    if ((o1 > 0) != (o2 > 0)) and ((o3 > 0) != (o4 > 0)):
        return True
    if o1 == 0 and _on_segment(p1, p2, p3):
        return True
    if o2 == 0 and _on_segment(p1, p2, p4):
        return True
    if o3 == 0 and _on_segment(p3, p4, p1):
        return True
    if o4 == 0 and _on_segment(p3, p4, p2):
        return True
    return False


def min_boundary_distance(ring_a: Sequence[Coord], ring_b: Sequence[Coord]) -> float:
    """Minimum distance between two ring boundaries (degrees).

    This is the minimum over all segment pairs of the segment-to-segment
    distance; 0.0 when the boundaries touch or cross.
    """
    segs_a = [(ring_a[i], ring_a[(i + 1) % len(ring_a)]) for i in range(len(ring_a))]
    segs_b = [(ring_b[i], ring_b[(i + 1) % len(ring_b)]) for i in range(len(ring_b))]
    best = math.inf
    for a1, a2 in segs_a:
        for b1, b2 in segs_b:
            if _segments_intersect(a1, a2, b1, b2):
                return 0.0
            d = min(
                _point_seg_dist(a1, b1, b2),
                _point_seg_dist(a2, b1, b2),
                _point_seg_dist(b1, a1, a2),
                _point_seg_dist(b2, a1, a2),
            )
            if d < best:
                best = d
    return best


def _bbox(rings: Sequence[Sequence[Coord]]) -> tuple[float, float, float, float]:
    xs = [p[0] for r in rings for p in r]
    ys = [p[1] for r in rings for p in r]
    return (min(xs), min(ys), max(xs), max(ys))


def polygons_adjacent(
    components_a: Sequence[Sequence[Sequence[Coord]]],
    components_b: Sequence[Sequence[Sequence[Coord]]],
    tol: float,
) -> bool:
    """True when the two polygons' boundaries come within ``tol`` (degrees).

    Each polygon is a list of components (a POLYGON is one component);
    adjacency holds when ANY component of one polygon is within ``tol`` of
    ANY component of the other. Fast path over the segment scan: a
    bounding-box gap larger than ``tol`` in either axis rules adjacency out
    without touching segments, and the scan stops at the first pair within
    ``tol``.
    """
    ba = _bbox(_all_rings(components_a))
    bb = _bbox(_all_rings(components_b))
    gap_x = max(ba[0] - bb[2], bb[0] - ba[2], 0.0)
    gap_y = max(ba[1] - bb[3], bb[1] - ba[3], 0.0)
    if gap_x > tol or gap_y > tol:
        return False
    segs_a = [
        (r[i], r[(i + 1) % len(r)])
        for rings in components_a
        for r in rings
        for i in range(len(r))
    ]
    segs_b = [
        (r[i], r[(i + 1) % len(r)])
        for rings in components_b
        for r in rings
        for i in range(len(r))
    ]
    for a1, a2 in segs_a:
        for b1, b2 in segs_b:
            if _segments_intersect(a1, a2, b1, b2):
                return True
            d = min(
                _point_seg_dist(a1, b1, b2),
                _point_seg_dist(a2, b1, b2),
                _point_seg_dist(b1, a1, a2),
                _point_seg_dist(b2, a1, a2),
            )
            if d <= tol:
                return True
    return False


def polygon_adjacency(
    polygons: Iterable[Polygon], tol: float = ADJACENCY_TOL_DEG
) -> list[tuple[str, str]]:
    """All unordered pairs of polygon names whose boundaries are within ``tol``.

    Bounding-box pre-filtering keeps the segment scan to genuinely close pairs,
    so this scales to the ~556 Croatian admin_level=7 polygons in the extract.
    """
    polys = [p for p in polygons if p["name"] and p["components"]]
    named = [(p["name"], p["components"]) for p in polys]
    out: list[tuple[str, str]] = []
    for i in range(len(named)):
        ni, ci = named[i]
        bi = _bbox(_all_rings(ci))
        for j in range(i + 1, len(named)):
            nj, cj = named[j]
            bj = _bbox(_all_rings(cj))
            gap_x = max(bi[0] - bj[2], bj[0] - bi[2], 0.0)
            gap_y = max(bi[1] - bj[3], bj[1] - bi[3], 0.0)
            if gap_x > tol or gap_y > tol:
                continue
            if polygons_adjacent(ci, cj, tol):
                out.append((ni, nj))
    return out


def settlement_centroid(name: str, places: Iterable[dict[str, object]]) -> Coord | None:
    """``(lon, lat)`` of the place node whose ``name`` matches (case-insensitive).

    Used for towns that have no store coordinate: the OSM place node for the
    settlement supplies the centroid the town page and nearby lookups use.
    """
    target = name.strip().casefold()
    for p in places:
        pname = p.get("name")
        if isinstance(pname, str) and pname.strip().casefold() == target:
            lat, lon = p.get("lat"), p.get("lon")
            if isinstance(lat, (int, float)) and isinstance(lon, (int, float)):
                return (float(lon), float(lat))
    return None


def assign_stores(
    stores: Iterable[StoreRow],
    polygons: Iterable[Polygon],
    settlements: Iterable[Polygon] | None = None,
) -> dict[str, StoreAssignment]:
    """Assign every store a municipality (and optionally a settlement), or a reason.

    Returns ``{store_key: {"municipality": str|None, "reason": str|None,
    "settlement": str|None}}``. ``reason`` is ``"no_coordinate"`` when the
    store has no lat/lon and ``"no_polygon_match"`` when it has coordinates but
    falls outside every municipality polygon; it is ``None`` on a successful
    assignment. This is the acceptance-criterion-2 record: every store is
    assigned or carries a reason.

    ``settlements`` (admin_level=8 polygons) is optional; when given, each
    store with coordinates also gets its settlement name (or ``None``). Both
    polygon sets are bbox-indexed once, so the cost is one bbox pass per store,
    not a full ray-cast scan.
    """
    muni_index = build_bbox_index(polygons)
    settlement_index = (
        build_bbox_index(settlements) if settlements is not None else None
    )
    out: dict[str, StoreAssignment] = {}
    for s in stores:
        lat, lon = s["lat"], s["lon"]
        if lat is None or lon is None:
            out[s["key"]] = {
                "municipality": None,
                "reason": "no_coordinate",
                "settlement": None,
            }
            continue
        name = find_containing(muni_index, lon, lat)
        settlement = (
            find_containing(settlement_index, lon, lat)
            if settlement_index is not None
            else None
        )
        if name is None:
            out[s["key"]] = {
                "municipality": None,
                "reason": "no_polygon_match",
                "settlement": settlement,
            }
        else:
            out[s["key"]] = {
                "municipality": name,
                "reason": None,
                "settlement": settlement,
            }
    return out
