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
  * Point-in-polygon uses even-odd ray casting over a polygon's rings, which
    handles holes (an inner ring flips the parity) without needing ring
    orientation. For MULTIPOLYGON the sub-polygons do not overlap in OSM
    admin data, so a global even-odd count over all rings is equivalent to
    per-sub-polygon even-odd.
"""

from __future__ import annotations

import math
import re
from collections.abc import Iterable, Sequence
from typing import TypedDict

__all__ = [
    "ADJACENCY_TOL_DEG",
    "parse_wkt_rings",
    "point_in_ring",
    "point_in_polygon",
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


class Polygon(TypedDict):
    """A municipality polygon: outer ring first, then holes.

    ``rings`` comes from :func:`parse_wkt_rings`; ``name`` is the OSM name.
    """

    name: str
    rings: list[Ring]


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


_COORD_RE = re.compile(r"\(([^()]+)\)")


def parse_wkt_rings(wkt: str) -> list[Ring]:
    """Parse a WKT ``POLYGON`` or ``MULTIPOLYGON`` into its linear rings.

    Each ring is a list of ``(lon, lat)`` pairs in WKT order (the ring is
    closed: first == last in well-formed input, but the geometry routines do
    not require it). Raises ``ValueError`` for anything that is not a polygon.
    """
    s = " ".join(wkt.split())
    if not s:
        raise ValueError("empty WKT")
    head = s.split(" ", 1)[0].upper()
    if head not in ("POLYGON", "MULTIPOLYGON"):
        raise ValueError(f"unsupported WKT geometry: {head!r}")
    rings: list[Ring] = []
    for ring_content in _COORD_RE.findall(s):
        coords: Ring = []
        for pair in ring_content.split(","):
            parts = pair.split()
            if len(parts) != 2:
                raise ValueError(f"bad coordinate pair in WKT: {pair!r}")
            coords.append((float(parts[0]), float(parts[1])))
        if len(coords) < 3:
            raise ValueError(f"ring with fewer than 3 vertices: {ring_content!r}")
        rings.append(coords)
    if not rings:
        raise ValueError("no rings found in WKT")
    return rings


def point_in_ring(lon: float, lat: float, ring: Sequence[Coord]) -> bool:
    """Ray-casting point-in-polygon for a single ring.

    Counts edge crossings of a horizontal ray from ``(lon, lat)``; an odd
    count means inside. The standard even-odd test, robust to ring orientation.
    """
    inside = False
    n = len(ring)
    if n < 3:
        return False
    j = n - 1
    for i in range(n):
        xi, yi = ring[i]
        xj, yj = ring[j]
        if (yi > lat) != (yj > lat) and lon < (xj - xi) * (lat - yi) / (yj - yi) + xi:
            inside = not inside
        j = i
    return inside


def point_in_polygon(lon: float, lat: float, rings: Sequence[Sequence[Coord]]) -> bool:
    """Even-odd point-in-polygon over a polygon's rings (outer + holes).

    A point inside an odd number of rings is inside the polygon; the hole of a
    polygon-with-hole flips the parity back to even, so holes are excluded.
    """
    count = 0
    for ring in rings:
        if point_in_ring(lon, lat, ring):
            count += 1
    return count % 2 == 1


def assign_municipality(
    lon: float, lat: float, polygons: Iterable[Polygon]
) -> str | None:
    """Return the ``name`` of the first polygon containing ``(lon, lat)``, else None."""
    for poly in polygons:
        if point_in_polygon(lon, lat, poly["rings"]):
            return poly["name"]
    return None


def build_bbox_index(
    polygons: Iterable[Polygon],
) -> list[tuple[Polygon, tuple[float, float, float, float]]]:
    """Pair every polygon with its bounding box, for fast containment queries.

    The bbox check is four comparisons; the expensive ray-cast only runs for
    polygons whose bbox actually contains the point. Needed when the polygon
    set is large (the extract has 6,774 admin_level=8 settlements).
    """
    return [(p, _bbox(p["rings"])) for p in polygons]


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
            and point_in_polygon(lon, lat, poly["rings"])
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


def _orientation(a: Coord, b: Coord, c: Coord) -> float:
    return (b[0] - a[0]) * (c[1] - a[1]) - (b[1] - a[1]) * (c[0] - a[0])


def _on_segment(a: Coord, b: Coord, c: Coord) -> bool:
    """Is ``c`` collinear with ``a``–``b`` and within its bounding box?"""
    return (
        min(a[0], b[0]) <= c[0] <= max(a[0], b[0])
        and min(a[1], b[1]) <= c[1] <= max(a[1], b[1])
        and _orientation(a, b, c) == 0
    )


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
    rings_a: Sequence[Sequence[Coord]],
    rings_b: Sequence[Sequence[Coord]],
    tol: float,
) -> bool:
    """True when the two polygons' boundaries come within ``tol`` (degrees).

    Fast path over :func:`min_boundary_distance`: a bounding-box gap larger
    than ``tol`` in either axis rules adjacency out without touching segments,
    and the segment scan stops at the first pair within ``tol``.
    """
    ba, bb = _bbox(rings_a), _bbox(rings_b)
    gap_x = max(ba[0] - bb[2], bb[0] - ba[2], 0.0)
    gap_y = max(ba[1] - bb[3], bb[1] - ba[3], 0.0)
    if gap_x > tol or gap_y > tol:
        return False
    segs_a = [(r[i], r[(i + 1) % len(r)]) for r in rings_a for i in range(len(r))]
    segs_b = [(r[i], r[(i + 1) % len(r)]) for r in rings_b for i in range(len(r))]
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
    polys = [p for p in polygons if p["name"] and p["rings"]]
    named = [(p["name"], p["rings"]) for p in polys]
    out: list[tuple[str, str]] = []
    for i in range(len(named)):
        ni, ri = named[i]
        bi = _bbox(ri)
        for j in range(i + 1, len(named)):
            nj, rj = named[j]
            bj = _bbox(rj)
            gap_x = max(bi[0] - bj[2], bj[0] - bi[2], 0.0)
            gap_y = max(bi[1] - bj[3], bj[1] - bi[3], 0.0)
            if gap_x > tol or gap_y > tol:
                continue
            if polygons_adjacent(ri, rj, tol):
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
