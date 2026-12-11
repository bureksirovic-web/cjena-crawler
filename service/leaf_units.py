"""Leaf default-unit cross-check — cjena-crawler #411 (CAT-9, RC3).

Flags products whose PARSED unit disagrees with their taxonomy leaf's
default unit (e.g. kava.napitak — default unit ``l`` — sold as
"KAVA BARCAFFE &GO 1KG" at 49,99 €/kg, EAN 3838471026543). The flag is
ADDITIVE: nothing is ever overwritten (pack-unit-price contract rule 5,
"conflicts are visible, never silently resolved"). hr#1568 comment
7626005523 refuted a pack defect for the &go row — the pack IS 1 kg and
49,99 €/kg is arithmetically right — so the residual (leaf unit vs
parsed unit) must surface as a FLAG, never as a corrected unit.

Leaf assignment reproduces the taxonomy v1 prototype
(``~/Research/jobs/2026-12-06-cjena-hr/scripts-cat/classify.py``,
taxonomy ``categories-20261211/taxonomy.yaml``, owner ruling: proceed
against the prototype without waiting for #403/#406). The leaf table is
vendored as JSON under ``service/data/taxonomy_v1_leaves.json`` (135
leaves) — stdlib ``json`` only, no new runtime dependency. The matching
is the prototype's, verbatim: NFKD diacritic fold + lowercase, ``inc``
prefix-phrase match, ``exc`` veto, longest-phrase wins, WEAK-parent
score adjustment, food/non-food retailer-category gate.

Taxonomy caveat (DISPATCH-CAT8-9): the prototype classified &go as
kava.napitak (RTD leaf) although DB evidence says ground coffee; tuning
is team D's work. This module never reclassifies — it flags against the
leaf AS CLASSIFIED.

Pure module: no database, no network, no clock.
"""

from __future__ import annotations

import json
import re
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Sequence

_DATA_PATH = Path(__file__).resolve().parent / "data" / "taxonomy_v1_leaves.json"

# Leaf units the taxonomy v1 prototype uses (taxonomy.yaml header).
KNOWN_LEAF_UNITS = frozenset({"kg", "l", "kom", "pranje", "list", "m"})

# Parent ids whose match score is down-weighted in the prototype
# (classify.py WEAK set) — kept verbatim.
_WEAK_PARENTS = frozenset({"voce_povrce", "meso"})

# Retailer-category gates from the prototype (classify.py): a non_food
# leaf never takes a KOZMETIKA-classified row, and vice versa.
_NONFOOD_RC = frozenset(
    {
        "KOZMETIKA",
        "SREDSTVA ZA CISCENJE",
        "PROIZVODI ZA KUCANSTVO",
        "TOALETNE POTREPSTINE",
        "NEPREHRANA",
        "KUCNE POTREPSTINE",
        "AMBALAZA",
    }
)
_FOOD_RC = frozenset(
    {
        "HRANA",
        "PICE",
        "PAKIRANA HRANA I PICE",
        "SVJEZI ODJELI",
        "HLADENO I SMRZNUTO",
    }
)

# Parsed-unit normalisation to the comparison tokens. The crawl carries
# 'ko'/'KOM'/'KG'/'L'/'ml'… forms (service/pack_size.py _BASE_UNIT maps
# the families MASS->kg, VOLUME->l, PIECE->kom); the taxonomy leaf units
# are exactly kg/l/kom (+ pranje/list/m). Anything unrecognised is None —
# a row is then SKIPPED, never guessed.
_UNIT_ALIASES = {
    "kg": "kg",
    "g": "kg",
    "l": "l",
    "ml": "l",
    "cl": "l",
    "dl": "l",
    "ko": "kom",
    "kom": "kom",
    "pranje": "pranje",
    "list": "list",
    "m": "m",
}


def _fold(s: str | None) -> str:
    """Prototype fold, verbatim (classify.py): NFKD, lowercase, drop
    combining marks, đ->d, strip everything but [a-z0-9&%.,]."""
    s = unicodedata.normalize("NFKD", (s or "").lower())
    s = "".join(c for c in s if not unicodedata.combining(c))
    s = s.replace("đ", "d").replace("dj", "dj")
    return re.sub(r"[^a-z0-9&%.,]+", " ", s).strip()


@dataclass(frozen=True)
class _Leaf:
    id: str
    parent: str
    unit: str
    inc: tuple[tuple[str, re.Pattern[str]], ...]
    exc: tuple[re.Pattern[str], ...]
    non_food: bool


_LEAVES: list[_Leaf] | None = None


def _load_leaves() -> list[_Leaf]:
    global _LEAVES
    if _LEAVES is None:
        doc = json.loads(_DATA_PATH.read_text(encoding="utf-8"))
        leaves = []
        for raw in doc["leaves"]:
            inc = tuple(
                (_fold(p), re.compile(r"(^| )" + re.escape(_fold(p))))
                for p in raw.get("inc", [])
            )
            exc = tuple(
                re.compile(r"(^| )" + re.escape(_fold(p))) for p in raw.get("exc", [])
            )
            leaves.append(
                _Leaf(
                    id=raw["id"],
                    parent=raw["parent"],
                    unit=raw["unit"],
                    inc=inc,
                    exc=exc,
                    non_food="non_food" in raw.get("flags", []),
                )
            )
        _LEAVES = leaves
    return _LEAVES


def assign_leaf(name: str | None, rcats: Sequence[str] = ()) -> str | None:
    """Taxonomy v1 leaf id for a product name, or None (never guesses).

    ``rcats`` are the retailer categories (';'-split in the crawl); the
    food/non-food gate only applies when at least one is given, exactly
    like the prototype.
    """
    n = " " + _fold(name) + " "
    rc = {_fold(x).upper() for x in rcats if x}
    nf_rc = bool(rc & _NONFOOD_RC) and not (rc & _FOOD_RC)
    food_rc = bool(rc & _FOOD_RC) and not (rc & _NONFOOD_RC)
    best: tuple[int, str] | None = None
    for leaf in _load_leaves():
        matched = [p for p, rx in leaf.inc if rx.search(n)]
        if not matched:
            continue
        if any(rx.search(n) for rx in leaf.exc):
            continue
        if leaf.non_food and food_rc:
            continue
        if not leaf.non_food and nf_rc:
            continue
        score = max(len(p) for p in matched) + (
            0 if leaf.parent in _WEAK_PARENTS else 1000
        )
        if best is None or score > best[0]:
            best = (score, leaf.id)
    return best[1] if best else None


def leaf_default_unit(leaf_id: str | None) -> str | None:
    """Default comparison unit of a leaf id, or None."""
    if leaf_id is None:
        return None
    for leaf in _load_leaves():
        if leaf.id == leaf_id:
            return leaf.unit
    return None


def normalize_unit(unit: str | None) -> str | None:
    """Parsed unit -> comparison token (kg/l/kom/pranje/list/m), or None
    when the unit is missing or unrecognised (never guessed)."""
    if not unit:
        return None
    return _UNIT_ALIASES.get(unit.strip().lower())


@dataclass(frozen=True)
class UnitLeafCheck:
    """Result of one unit-vs-leaf cross-check. Source facts (raw_name,
    raw_unit) are carried verbatim — the check never mutates them."""

    leaf_id: str | None
    leaf_unit: str | None
    parsed_unit: str | None
    status: str  # flagged | agrees | skipped_no_leaf | skipped_no_unit | skipped_unknown_unit
    unit_ne_leaf: bool
    raw_name: str | None
    raw_unit: str | None


def check_unit_vs_leaf(
    name: str | None, unit: str | None, rcats: Sequence[str] = ()
) -> UnitLeafCheck:
    """Cross-check the parsed unit against the leaf default unit.

    ``unit_ne_leaf`` is True only when BOTH sides are known and differ;
    a row without a leaf assignment or with a missing/unrecognised unit
    is SKIPPED (counted by the caller), never flagged and never guessed.
    """
    parsed = normalize_unit(unit)
    leaf_id = assign_leaf(name, rcats)
    leaf_unit = leaf_default_unit(leaf_id)
    if parsed is None and unit:
        status = "skipped_unknown_unit"
    elif parsed is None:
        status = "skipped_no_unit"
    elif leaf_id is None:
        status = "skipped_no_leaf"
    elif leaf_unit != parsed:
        status = "flagged"
    else:
        status = "agrees"
    return UnitLeafCheck(
        leaf_id=leaf_id,
        leaf_unit=leaf_unit,
        parsed_unit=parsed,
        status=status,
        unit_ne_leaf=(status == "flagged"),
        raw_name=name,
        raw_unit=unit,
    )
