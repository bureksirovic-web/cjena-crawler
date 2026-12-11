"""Service-side reader for the OSM municipality artifact (cjena-crawler#313).

The data script ``scripts/osm_municipality_assign.py`` writes
``data/osm_municipality.json``: per-store municipality assignment (or a logged
reason) plus the polygon-adjacency list between municipalities. This module is
the service's read path for that artifact — the "service reads the artifact"
half of #313 part 1.

The artifact path is CONFIGURABLE (Luna FIX, PR #371 round 2, finding 1):
``load_artifact(path)`` takes an explicit path; with no argument the path
resolves from the ``CJENA_OSM_MUNICIPALITY_JSON`` environment variable, and
from ``data/osm_municipality.json`` (relative to the repo root) as the last
documented default. Deployments generate the artifact at deploy time (the
generator command is in the failure message) and point the service at it via
the env var; the generated blob is never committed (``data/`` is gitignored).

It is deliberately a standalone reader (no database, no FastAPI wiring yet):
the live nearby endpoint integration requires the artifact loaded into a table
and a prod deploy, which this read-only lane cannot run or validate. The
orchestrator's follow-up wires ``adjacent_municipalities`` into the nearby
lookup; the geometry and the counts are already proven here and in
``tests/test_osm_geo_313.py`` / ``tests/test_osm_municipality_313.py``.

Design notes:
  * The artifact's adjacency covers ALL municipality polygons, including
    those without any assigned store (Luna FIX, PR #371 round 3). A town in
    a store-less municipality still resolves its adjacent municipalities, so
    the nearby lookup can reach stores there; storeless municipalities simply
    contribute no store keys to the widened set.
  * Loading is lazy and cached per path; the artifact is small (a few hundred
    KB) so a single read per worker is cheap.
  * The artifact is deploy-time generated (``data/`` is gitignored, the file is
    not committed); ``load_artifact`` fails loudly with the generator command
    when it is missing, never silently empty.
"""

from __future__ import annotations

import json
import os
import re
from collections import defaultdict
from functools import lru_cache
from pathlib import Path
from typing import Any

__all__ = [
    "load_artifact",
    "store_municipality",
    "adjacent_municipalities",
    "stores_in_municipality",
    "adjacent_store_keys",
    "normalize_municipality_name",
]

#: Environment variable naming the artifact path (deployments set this to the
#: generated file; see the module docstring).
ARTIFACT_ENV_VAR = "CJENA_OSM_MUNICIPALITY_JSON"

_DEFAULT_ARTIFACT = (
    Path(__file__).resolve().parent.parent / "data" / "osm_municipality.json"
)

#: Administrative prefixes a municipality name may carry, from either the
#: town registry's ``municipality`` column ("Grad Zagreb", "Općina ...") or the
#: OSM admin_level=7 polygon names ("Grad Zagreb", "Općina ..."). Stripped by
#: :func:`normalize_municipality_name` so the two name spaces can be matched.
#: Same prefix set the SQL-side settlement scope strips (v2._town_settlements_sql).
_MUNI_PREFIX_RE = re.compile(
    r"^(Grad |Općina |Town of |Municipality of )", re.IGNORECASE
)


def normalize_municipality_name(name: Any) -> str | None:
    """Canonical MATCHING key for a municipality name (#313 part 2).

    The town registry's ``municipality`` column and the OSM admin_level=7
    polygon names live in different name spaces: the registry mostly stores
    the bare name ("Zagreb", "Bakar") while OSM carries the administrative
    prefix ("Grad Zagreb", "Grad Bakar"). This strips the prefix
    (case-insensitive), trims whitespace and casefolds, giving the shared
    lowercase key the nearby widening matches on. Verified safe on the OSM
    extract: no two distinct admin_level=7 names casefold to the same key
    (0 collisions over 556 polygons), so casefolding only ever adds matches.
    ``None`` for an empty/absent/non-string name.
    """
    if not isinstance(name, str) or not name.strip():
        return None
    return _MUNI_PREFIX_RE.sub("", name.strip()).strip().casefold() or None


def resolve_artifact_path(path: str | Path | None = None) -> Path:
    """Resolve the artifact path: explicit ``path``, then ``CJENA_OSM_MUNICIPALITY_JSON``,
    then the documented default ``data/osm_municipality.json`` (repo root).
    """
    if path is not None:
        return Path(path)
    env = os.environ.get(ARTIFACT_ENV_VAR)
    if env:
        return Path(env)
    return _DEFAULT_ARTIFACT


def _root(art: Any) -> dict[str, Any]:
    """Artifact root as a dict; a non-object root degrades to an empty artifact.

    Luna FIX (PR #371, round 7): a VALID JSON artifact whose root is not an
    object (``[]``, ``null``, a bare string/number) used to make the readers
    call ``.get`` on it and raise ``AttributeError`` — the nearby route does
    not catch it (its fail-open tuple is ``(OSError, ValueError, KeyError,
    TypeError)``), so requests 500'd. Same fail-soft family as round 4
    (malformed assignment rows): a bad root degrades to an empty artifact —
    empty adjacency, no stores, no raise — never a 500. A MISSING artifact
    still fails loudly (``FileNotFoundError``); only a present-but-non-object
    root degrades.
    """
    return art if isinstance(art, dict) else {}


@lru_cache(maxsize=4)
def _load_cached(p: str) -> dict[str, Any]:
    path = Path(p)
    if not path.is_file():
        raise FileNotFoundError(
            f"OSM municipality artifact not found at {path}; run "
            f"scripts/osm_municipality_assign.py --osm <extract> "
            f"--stores <csv> --out {path} to regenerate it "
            f"(or set {ARTIFACT_ENV_VAR} to an existing artifact path)"
        )
    return _root(json.loads(path.read_text()))


def load_artifact(path: str | Path | None = None) -> dict[str, Any]:
    """Load the municipality artifact JSON (cached per resolved path).

    The artifact is a deploy-time generated file: the repo's ``.gitignore``
    ignores ``data/`` and the artifact is NOT committed. It is regenerated by
    ``scripts/osm_municipality_assign.py``. The path resolves in order:
    the explicit ``path`` argument, the ``CJENA_OSM_MUNICIPALITY_JSON``
    environment variable, then the default ``data/osm_municipality.json``
    (repo root). When the resolved path is missing this raises
    ``FileNotFoundError`` naming the generator and its command line, so a
    missing artifact fails loudly instead of silently behaving as "no
    municipality data". A VALID JSON file whose root is not an object (e.g.
    ``[]`` or ``null``) degrades to an empty artifact rather than raising
    (Luna FIX PR #371 round 7 — :func:`_root`), so the nearby route never
    500s on a non-object root.
    """
    return _load_cached(str(resolve_artifact_path(path)))


def _assignment_rows(art: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
    """Valid assignment rows as ``(key, row)`` pairs; malformed rows skipped.

    Luna FIX (PR #371, round 4): the artifact is deploy-time generated and
    hand-editable. A malformed assignment row (e.g. ``null`` instead of a
    dict, or a non-dict value of any kind) must NOT raise ``AttributeError``
    in the live lookup — that would 500 the nearby request. The row is
    skipped (fail-soft) and the rest of the artifact keeps working; when the
    whole ``assignment`` member is not an object it is treated as empty.
    """
    assignment = art.get("assignment")
    if not isinstance(assignment, dict):
        return []
    return [(key, row) for key, row in assignment.items() if isinstance(row, dict)]


def store_municipality(store_key: str, artifact: Any = None) -> str | None:
    """Municipality assigned to a store, or None when unassigned.

    The artifact's ``assignment`` maps each store key to
    ``{"municipality": str|None, "reason": str|None}``; this returns the
    municipality (None covers both ``no_coordinate`` and ``no_polygon_match``).
    A malformed row (non-dict value, Luna FIX PR #371 round 4) reads as
    unassigned — never an exception.
    """
    art = _root(artifact if artifact is not None else load_artifact())
    assignment = art.get("assignment")
    if not isinstance(assignment, dict):
        return None
    row = assignment.get(store_key)
    if not isinstance(row, dict):
        return None
    muni = row.get("municipality")
    return muni if isinstance(muni, str) else None


def adjacent_municipalities(municipality: str, artifact: Any = None) -> set[str]:
    """Municipalities whose boundary is polygon-adjacent to ``municipality``.

    Symmetric closure of the artifact's adjacency list. Returns the empty set
    for an unknown municipality (the caller then falls back to the unchanged
    ring behaviour).
    """
    art = _root(artifact if artifact is not None else load_artifact())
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


def stores_in_municipality(municipality: str, artifact: Any = None) -> set[str]:
    """Store keys assigned to ``municipality`` (successful assignments only).

    Malformed assignment rows are skipped, not raised (Luna FIX PR #371
    round 4 — :func:`_assignment_rows`).
    """
    art = _root(artifact if artifact is not None else load_artifact())
    out = set()
    for key, row in _assignment_rows(art):
        if row.get("municipality") == municipality:
            out.add(key)
    return out


def adjacent_store_keys(municipality: str, artifact: Any = None) -> set[str]:
    """Store keys assigned to municipalities polygon-adjacent to ``municipality``.

    The nearby lookup's widening input (cjena-crawler#313 part 2): the union
    of the stores in every municipality whose boundary is polygon-adjacent to
    ``municipality``. The town's OWN municipality is excluded (the town scope
    and the 20 km radius already cover those). Empty set for an unknown
    municipality: the caller then keeps the unchanged ring behaviour
    (fail-open).

    Matching is NORMALIZATION-AWARE (:func:`normalize_municipality_name`):
    the query name and every artifact municipality name are reduced to the
    shared canonical key before comparing, so a registry name ("Zagreb")
    matches the OSM polygon name the artifact stores ("Grad Zagreb") and
    vice versa. Measured on the 20261210 sweep + the OSM extract: 6,339 of
    6,789 towns with a municipality value (93.4 %) resolve to an OSM name
    after normalization; the rest resolve to the empty set and fail open.
    """
    art = _root(artifact if artifact is not None else load_artifact())
    target = normalize_municipality_name(municipality)
    if target is None:
        return set()
    # Symmetric closure over the adjacency list, on normalized names.
    adj_norm: set[str] = set()
    for pair in art.get("adjacency", []):
        if len(pair) != 2:
            continue
        a = normalize_municipality_name(pair[0])
        b = normalize_municipality_name(pair[1])
        if a is None or b is None:
            continue
        if a == target:
            adj_norm.add(b)
        elif b == target:
            adj_norm.add(a)
    if not adj_norm:
        return set()
    # Union of the stores whose municipality normalizes into the adjacent set.
    # Malformed assignment rows are skipped, not raised (Luna FIX PR #371
    # round 4): a ``null``/non-dict row used to raise AttributeError here and
    # 500 the nearby request.
    out: set[str] = set()
    for key, row in _assignment_rows(art):
        muni = row.get("municipality")
        if isinstance(muni, str) and normalize_municipality_name(muni) in adj_norm:
            out.add(key)
    return out


def municipality_store_groups(
    artifact: Any = None,
) -> dict[str, set[str]]:
    """Municipality -> set of store keys, for the nearby lookup's scope build.

    Malformed assignment rows are skipped, not raised (Luna FIX PR #371
    round 4 — :func:`_assignment_rows`).
    """
    art = _root(artifact if artifact is not None else load_artifact())
    groups: dict[str, set[str]] = defaultdict(set)
    for key, row in _assignment_rows(art):
        muni = row.get("municipality")
        if isinstance(muni, str):
            groups[muni].add(key)
    return dict(groups)
