"""Service-side reader for the OSM municipality artifact (cjena-crawler#313).

The data script ``scripts/osm_municipality_assign.py`` writes
``data/osm_municipality.json``: per-store municipality assignment (or a logged
reason) plus the polygon-adjacency list between municipalities. This module is
the service's read path for that artifact — the "service reads the artifact"
half of #313 part 1.

It is deliberately a standalone reader (no database, no FastAPI wiring yet):
the live nearby endpoint integration requires the artifact loaded into a table
and a prod deploy, which this read-only lane cannot run or validate. The
orchestrator's follow-up wires ``adjacent_municipalities`` into the nearby
lookup; the geometry and the counts are already proven here and in
``tests/test_osm_geo_313.py`` / ``tests/test_osm_municipality_313.py``.

Design notes:
  * The artifact's adjacency covers the municipalities that stores actually
    fall into. A town that owns stores has its own municipality in that set, so
    ``adjacent_municipalities`` resolves for every town the nearby lookup can
    price. Storeless towns keep the unchanged 15/30 km ring behaviour.
  * Loading is lazy and cached per path; the artifact is small (a few hundred
    KB) so a single read per worker is cheap.
"""

from __future__ import annotations

import json
from collections import defaultdict
from functools import lru_cache
from pathlib import Path
from typing import Any

__all__ = [
    "load_artifact",
    "store_municipality",
    "adjacent_municipalities",
    "stores_in_municipality",
]

_DEFAULT_ARTIFACT = (
    Path(__file__).resolve().parent.parent / "data" / "osm_municipality.json"
)


@lru_cache(maxsize=4)
def load_artifact(path: str | Path | None = None) -> dict[str, Any]:
    """Load the municipality artifact JSON (cached per path)."""
    p = Path(path) if path is not None else _DEFAULT_ARTIFACT
    return json.loads(p.read_text())


def store_municipality(
    store_key: str, artifact: dict[str, Any] | None = None
) -> str | None:
    """Municipality assigned to a store, or None when unassigned.

    The artifact's ``assignment`` maps each store key to
    ``{"municipality": str|None, "reason": str|None}``; this returns the
    municipality (None covers both ``no_coordinate`` and ``no_polygon_match``).
    """
    art = artifact if artifact is not None else load_artifact()
    row = art.get("assignment", {}).get(store_key)
    if not row:
        return None
    muni = row.get("municipality")
    return muni if isinstance(muni, str) else None


def adjacent_municipalities(
    municipality: str, artifact: dict[str, Any] | None = None
) -> set[str]:
    """Municipalities whose boundary is polygon-adjacent to ``municipality``.

    Symmetric closure of the artifact's adjacency list. Returns the empty set
    for an unknown municipality (the caller then falls back to the unchanged
    ring behaviour).
    """
    art = artifact if artifact is not None else load_artifact()
    out: set[str] = set()
    for pair in art.get("adjacency", []):
        if len(pair) != 2:
            continue
        a, b = pair
        if a == municipality:
            out.add(b)
        elif b == municipality:
            out.add(a)
    return out


def stores_in_municipality(
    municipality: str, artifact: dict[str, Any] | None = None
) -> set[str]:
    """Store keys assigned to ``municipality`` (successful assignments only)."""
    art = artifact if artifact is not None else load_artifact()
    out = set()
    for key, row in art.get("assignment", {}).items():
        if row.get("municipality") == municipality:
            out.add(key)
    return out


def municipality_store_groups(
    artifact: dict[str, Any] | None = None,
) -> dict[str, set[str]]:
    """Municipality -> set of store keys, for the nearby lookup's scope build."""
    art = artifact if artifact is not None else load_artifact()
    groups: dict[str, set[str]] = defaultdict(set)
    for key, row in art.get("assignment", {}).items():
        muni = row.get("municipality")
        if isinstance(muni, str):
            groups[muni].add(key)
    return dict(groups)
