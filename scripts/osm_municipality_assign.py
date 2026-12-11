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
          reason ``no_coordinate``.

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


def load_store_coords(stores_csv: Path) -> list[osm_geo.StoreRow]:
    """Read store coordinates from a CSV with ``store,lat,lon`` columns."""
    stores: list[osm_geo.StoreRow] = []
    with stores_csv.open(newline="") as f:
        for row in csv.DictReader(f):
            key = row.get("store") or row.get("store_key") or row.get("id")
            if not key:
                continue
            lat = row.get("lat")
            lon = row.get("lon")
            stores.append(
                osm_geo.StoreRow(
                    key=key,
                    lat=float(lat) if lat else None,
                    lon=float(lon) if lon else None,
                )
            )
    return stores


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
    stores = load_store_coords(args.stores)

    # Acceptance criterion 2: every store assigned or a logged reason.
    # Settlements (admin_level=8) are assigned alongside municipalities.
    assignment = osm_geo.assign_stores(stores, polygons, settlements)

    # Adjacency between the municipalities that actually appear (bounded set).
    present = {a["municipality"] for a in assignment.values() if a["municipality"]}
    present_polys = [p for p in polygons if p["name"] in present]
    adjacency = osm_geo.polygon_adjacency(present_polys, tol=args.adjacency_tol_deg)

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
    print(f"with settlement:         {with_settlement}")
    print(f"municipalities present:  {len(present)}")
    print(f"adjacent pairs:          {len(adjacency)}")
    print(f"artifact:                {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
