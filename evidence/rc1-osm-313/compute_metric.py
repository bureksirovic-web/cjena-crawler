#!/usr/bin/env python3
"""empty-but-sold-nearby before/after for cjena-crawler#313 (RC1 part 1).

The nightly sweep's live tooling (``real-user-sweep-20261210/sweep.py``) reads
the prod API at ``127.0.0.1:8126``; this lane may not touch prod, so the live
sweep is NOT re-run here. Instead this script recomputes the metric on the
sweep's own recorded outputs (``pairs.csv`` / ``stores.csv`` / ``towns.csv``)
plus the OSM municipality polygons, simulating the fix's effect.

The fix (#313 part 1): a town's price scope widens from "the store's own town
string" to "the town's OSM municipality + polygon-adjacent municipalities".
A pair the sweep labelled ``empty_sold_nearby`` (town scope empty, but a store
<=20 km sells the EAN) becomes priced-in-scope when the nearest selling store
lies in the town's own municipality or a polygon-adjacent one.

Required inputs (all explicit; the artifact is generated, never committed —
Luna FIX, PR #371 round 2, finding 3):

  1. the OSM extract JSON (``--osm``, admin_level=7 polygons),
  2. the sweep run dir (``--run``, pairs.csv/stores.csv),
  3. the generated municipality artifact (``--artifact``, REQUIRED): first
     generate it with
     ``scripts/osm_municipality_assign.py --osm <extract> --stores <csv>
     --out <artifact>``, then pass that path here.

Method (documented, deterministic):
  * town municipality  = the admin_level=7 polygon containing the town centroid
    (towns.csv lat/lon; towns with no centroid fall back to nothing -> unresolved).
  * store municipality = the admin_level=7 polygon containing the store's
    coordinates (from the ``--artifact`` assignment).
  * adjacency          = service.osm_geo.polygons_adjacent within
    ADJACENCY_TOL_DEG, cached per (town_muni, store_muni) pair.
  * resolved           = store municipality == town municipality, OR adjacent.

before = empty_sold_nearby / total pairs (from pairs.csv, the sweep's verdicts).
after  = (empty_sold_nearby - resolved) / total pairs.

The simulation is an upper bound on the live drop: it assumes every resolved
pair's nearest store is actually reachable once the scope widens (true by
construction, since nearest_km <= 20 and the store is in-scope). It does not
model ranking or the storeless rings (unchanged by this PR).
"""

from __future__ import annotations

import argparse
import csv
import json
import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))

from service import osm_geo  # noqa: E402

RUN = Path(
    "/home/tomi/Research/jobs/2026-12-06-cjena-hr/real-user-sweep-20261210/runs/20261210"
)
TOWNS = Path(
    "/home/tomi/Research/jobs/2026-12-06-cjena-hr/real-user-sweep-20261210/towns.csv"
)


def load_polygons(osm_path: Path) -> dict[str, list]:
    """name -> components for every admin_level=7 polygon (bbox-indexed)."""
    polys: dict[str, list] = {}
    with osm_path.open() as f:
        osm = json.load(f)
    for a in osm.get("admins", []):
        if str(a.get("level")) != "7" or not a.get("wkt") or not a.get("name"):
            continue
        try:
            polys[a["name"]] = osm_geo.parse_wkt_rings(a["wkt"])
        except ValueError:
            continue
    return polys


def bbox_of(components):
    rings = [r for comp in components for r in comp]
    xs = [p[0] for r in rings for p in r]
    ys = [p[1] for r in rings for p in r]
    return min(xs), min(ys), max(xs), max(ys)


def town_municipality(lat, lon, polys, bboxes):
    """Polygon municipality containing a town centroid, via bbox prefilter."""
    if lat is None or lon is None:
        return None
    for name, components in polys.items():
        x0, y0, x1, y1 = bboxes[name]
        if not (x0 <= lon <= x1 and y0 <= lat <= y1):
            continue
        if osm_geo.point_in_components(lon, lat, components):
            return name
    return None


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument(
        "--osm", default=Path("/mnt/e/cjena/opendata/osm/extract.json"), type=Path
    )
    ap.add_argument(
        "--run", default=RUN, type=Path, help="sweep run dir with pairs.csv/stores.csv"
    )
    ap.add_argument(
        "--artifact",
        required=True,
        type=Path,
        help="path to the generated osm_municipality.json artifact "
        "(NOT committed; generate it first, see the docstring)",
    )
    ap.add_argument(
        "--out", default=Path("evidence/rc1-osm-313/metric.json"), type=Path
    )
    args = ap.parse_args()

    polys = load_polygons(args.osm)
    bboxes = {name: bbox_of(components) for name, components in polys.items()}

    # Store municipality from the assignment artifact (reuses the data script).
    # The artifact is deploy-time generated and NOT committed (Luna FIX,
    # PR #371 round 2, finding 3): it must be passed explicitly via --artifact.
    if not args.artifact.is_file():
        raise FileNotFoundError(
            f"artifact not found at {args.artifact}; run "
            f"scripts/osm_municipality_assign.py --osm <extract> "
            f"--stores <csv> --out {args.artifact} to generate it"
        )
    artifact = json.loads(args.artifact.read_text())
    store_muni = {k: v["municipality"] for k, v in artifact["assignment"].items()}

    # Town centroids + municipality.
    town_centroid: dict[str, tuple[float | None, float | None]] = {}
    with TOWNS.open(newline="") as f:
        for row in csv.DictReader(f):
            lat = float(row["lat"]) if row.get("lat") else None
            lon = float(row["lon"]) if row.get("lon") else None
            town_centroid[row["slug"]] = (lat, lon)

    pairs = list(csv.DictReader((args.run / "pairs.csv").open(newline="")))
    total = len(pairs)
    esn = [r for r in pairs if r["cls"] == "empty_sold_nearby"]

    # Municipality per town (cached); unresolved when no centroid or no polygon.
    town_muni_cache: dict[str, str | None] = {}
    adj_cache: dict[tuple[str | None, str | None], bool] = {}

    resolved_same = 0
    resolved_adj = 0
    unresolved = Counter()
    for r in esn:
        town = r["town"]
        if town not in town_muni_cache:
            lat, lon = town_centroid.get(town, (None, None))
            town_muni_cache[town] = town_municipality(lat, lon, polys, bboxes)
        tm = town_muni_cache[town]
        sm = store_muni.get(r["nearest_store"])
        if tm is None:
            unresolved["town_no_municipality"] += 1
            continue
        if sm is None:
            unresolved["store_no_municipality"] += 1
            continue
        key = (tm, sm)
        if key not in adj_cache:
            adj_cache[key] = osm_geo.polygons_adjacent(
                polys[tm], polys[sm], osm_geo.ADJACENCY_TOL_DEG
            )
        adjacent = adj_cache[key]
        if tm == sm:
            resolved_same += 1
        elif adjacent:
            resolved_adj += 1
        else:
            unresolved["not_adjacent"] += 1

    resolved = resolved_same + resolved_adj
    before = len(esn) / total
    after = (len(esn) - resolved) / total

    out = {
        "source": {
            "pairs": str(args.run / "pairs.csv"),
            "towns": str(TOWNS),
            "osm": str(args.osm),
            "store_municipality_artifact": str(args.artifact),
        },
        "total_pairs": total,
        "empty_sold_nearby_before": len(esn),
        "before_rate_pct": round(100.0 * before, 2),
        "resolved_same_municipality": resolved_same,
        "resolved_adjacent_municipality": resolved_adj,
        "resolved_total": resolved,
        "unresolved": dict(unresolved),
        "empty_sold_nearby_after": len(esn) - resolved,
        "after_rate_pct": round(100.0 * after, 2),
        "note": "simulation; live sweep not re-run (prod :8126 off-limits to this lane)",
    }
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(out, indent=2))
    print(json.dumps(out, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
