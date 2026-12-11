#!/usr/bin/env python3
"""OSM municipality assignment + polygon adjacency (cjena-crawler#313, RC1 part 1).

Data/migration script. Reads the OSM Croatia extract (admin_level=7 municipality
polygons and admin_level=8 settlement polygons) and a store-coordinate CSV,
assigns every store a municipality AND a settlement from the polygons (or a
logged reason), computes polygon adjacency between municipalities, and writes a
JSON artifact the service reads.

This is acceptance criterion 2 of #313: "Every store has ``municipality`` (or a
logged reason); count in the PR." The script prints the assignment counts and
writes ``data/osm_municipality.json``.

Inputs
------
--osm     path to the OSM extract JSON (keys: shops, places, admins). Read-only.
--stores  path to a store-coordinate CSV with columns ``store,lat,lon`` (and
          optionally ``town_slug``). In production this is an export of
          ``public.stores`` (``earth_point``); for this lane's evidence it is
          the nightly sweep's ``stores.csv`` export. Stores without lat/lon get
          reason ``no_coordinate``. A non-empty cell that is not a float does
          not crash the run: the row is recorded with reason
          ``invalid_coordinate`` (Luna FIX, PR #371 round 2, finding 2).

Output
------
A JSON artifact with, per store: the assigned municipality name (or null), the
assigned settlement name (or null), and the reason it was not assigned; plus
the municipality adjacency list. Counts are printed to stdout.

No database writes, no DDL — the artifact is a plain JSON file. A future step
(an orchestrator action against prod) would load it into a table; this lane is
read-only against prod.
"""

from __future__ import annotations

import argparse
import csv
import json
import sys
from collections import Counter
from pathlib import Path

# The repo root is the parent of scripts/; make service/ importable.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from service import osm_geo  # noqa: E402


def load_municipality_polygons(osm: dict) -> list[osm_geo.Polygon]:
    """Build ``[{"name", "components"}]`` from the extract's admin_level=7 polygons."""
    polys: list[osm_geo.Polygon] = []
    for a in osm.get("admins", []):
        if str(a.get("level")) != "7":
            continue
        wkt = a.get("wkt")
        name = a.get("name")
        if not isinstance(wkt, str) or not isinstance(name, str) or not wkt or not name:
            continue
        try:
            components = osm_geo.parse_wkt_rings(wkt)
        except ValueError:
            continue
        polys.append(osm_geo.Polygon(name=name, components=components))
    return polys


def load_settlement_polygons(osm: dict) -> list[osm_geo.Polygon]:
    """Build ``[{"name", "components"}]`` from the extract's admin_level=8 polygons."""
    polys: list[osm_geo.Polygon] = []
    for a in osm.get("admins", []):
        if str(a.get("level")) != "8":
            continue
        wkt = a.get("wkt")
        name = a.get("name")
        if not isinstance(wkt, str) or not isinstance(name, str) or not wkt or not name:
            continue
        try:
            components = osm_geo.parse_wkt_rings(wkt)
        except ValueError:
            continue
        polys.append(osm_geo.Polygon(name=name, components=components))
    return polys


def _parse_coord(value: str | None) -> float | None:
    """Parse a CSV coordinate cell; ``None`` for blank, ``ValueError`` if malformed."""
    if value is None or not value.strip():
        return None
    return float(value)  # raises ValueError on malformed non-empty input


def load_store_coords(
    stores_csv: Path,
) -> tuple[list[osm_geo.StoreRow], list[tuple[str, str]]]:
    """Read store coordinates from a CSV with ``store,lat,lon`` columns.

    Per-row validation (Luna FIX, PR #371 round 2, finding 2): a blank
    ``lat``/``lon`` cell yields ``None`` (reason ``no_coordinate`` downstream);
    a NON-BLANK cell that is not a float does not crash the run — the row is
    set aside with its reason (``invalid_coordinate``) and returned separately.

    Returns ``(stores, invalid)`` where ``stores`` are rows safe to assign and
    ``invalid`` is ``[(store_key, reason_detail), ...]`` for rows whose
    coordinates could not be parsed.
    """
    stores: list[osm_geo.StoreRow] = []
    invalid: list[tuple[str, str]] = []
    with stores_csv.open(newline="") as f:
        for row in csv.DictReader(f):
            key = row.get("store") or row.get("store_key") or row.get("id")
            if not key:
                continue
            try:
                lat = _parse_coord(row.get("lat"))
                lon = _parse_coord(row.get("lon"))
            except ValueError as exc:
                invalid.append((key, f"invalid coordinate: {exc}"))
                continue
            stores.append(osm_geo.StoreRow(key=key, lat=lat, lon=lon))
    return stores, invalid


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--osm", required=True, type=Path, help="OSM extract JSON path")
    ap.add_argument(
        "--stores", required=True, type=Path, help="store-coordinate CSV path"
    )
    ap.add_argument("--out", required=True, type=Path, help="output JSON artifact path")
    ap.add_argument(
        "--adjacency-tol-deg",
        type=float,
        default=osm_geo.ADJACENCY_TOL_DEG,
        help="adjacency tolerance in degrees (default %(default)s)",
    )
    args = ap.parse_args()

    with args.osm.open() as f:
        osm = json.load(f)
    polygons = load_municipality_polygons(osm)
    settlements = load_settlement_polygons(osm)
    stores, invalid_coords = load_store_coords(args.stores)

    # Acceptance criterion 2: every store assigned or a logged reason.
    # Settlements (admin_level=8) are assigned alongside municipalities.
    assignment = osm_geo.assign_stores(stores, polygons, settlements)
    # Rows with unparseable coordinates are recorded, not dropped silently
    # (Luna FIX, PR #371 round 2, finding 2).
    for key, detail in invalid_coords:
        assignment[key] = {
            "municipality": None,
            "reason": "invalid_coordinate",
            "settlement": None,
            "detail": detail,
        }
        print(f"warning: store {key!r} skipped: {detail}", file=sys.stderr)

    # Luna FIX (PR #371, round 3): adjacency is generated for ALL municipality
    # polygons, not only those with assigned stores. A town sitting in a
    # municipality with no assigned store used to get no adjacency entries, so
    # the live lookup could not reach stores in neighbouring municipalities.
    # `present` is kept for the counts block (how many municipalities stores
    # actually fall into); `polygon_adjacency` runs on the full polygon set
    # (bbox pre-filtered, scales to the ~556 admin_level=7 polygons).
    present = {a["municipality"] for a in assignment.values() if a["municipality"]}
    adjacency = osm_geo.polygon_adjacency(polygons, tol=args.adjacency_tol_deg)

    reasons = Counter(a["reason"] or "assigned" for a in assignment.values())
    n = len(assignment)
    assigned = reasons.get("assigned", 0)
    with_settlement = sum(1 for a in assignment.values() if a["settlement"])

    artifact = {
        "source": {
            "osm": str(args.osm),
            "stores": str(args.stores),
            "generated_from": "scripts/osm_municipality_assign.py",
        },
        "counts": {
            "stores_total": n,
            "assigned": assigned,
            "no_coordinate": reasons.get("no_coordinate", 0),
            "no_polygon_match": reasons.get("no_polygon_match", 0),
            "invalid_coordinate": len(invalid_coords),
            "with_settlement": with_settlement,
            "municipalities_present": len(present),
            "adjacent_pairs": len(adjacency),
        },
        "assignment": assignment,
        "adjacency": [list(pair) for pair in adjacency],
    }
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(artifact, ensure_ascii=False, indent=1))

    print(f"stores total:            {n}")
    print(
        f"assigned (municipality): {assigned} ({100.0 * assigned / n:.1f}%)"
        if n
        else "no stores"
    )
    print(f"no_coordinate:           {reasons.get('no_coordinate', 0)}")
    print(f"no_polygon_match:        {reasons.get('no_polygon_match', 0)}")
    print(f"invalid_coordinate:      {len(invalid_coords)}")
    print(f"with settlement:         {with_settlement}")
    print(f"municipalities present:  {len(present)}")
    print(f"adjacent pairs:          {len(adjacency)}")
    print(f"artifact:                {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
