"""Unit-price consistency metric over cached /v2/search responses of a sweep run.

Copied from the job-side root-cause script (root-causes-20261210/unit_metric.py)
with the cjena-crawler#281 (RC3-T4a) amendments. Defect kinds are UNCHANGED
from the original metric; ``multipack_count`` is an ADDITIONAL kind reported
on its own line so the numbers stay comparable:

- ``zero_price``: priced row with a falsy ``min_price``.
- ``no_unit_price``: priced row whose ``unit_price_min`` is missing.
- ``unit_arith``: ``unit_price_min`` disagrees with ``min_price /
  base_quantity`` by more than 2 %.
- ``name_vs_base_qty``: the pack size written in the name disagrees with
  ``base_quantity`` by more than 10 % (kg/l units only, single packs).
- ``multipack_count`` (new): the name carries an ``N/1`` retail pack marker
  (N >= 2) and ``base_quantity`` equals the SINGLE name size — the feed
  quantity has not been multiplied by the pack count yet (epic #266 RC3-T1).
- ``unit≠leaf`` (crawler#411, CAT-9): the parsed unit disagrees with the
  taxonomy v1 leaf default unit (service/leaf_units.py). Reported as its
  OWN counter line beside the metric lines — the original metric and its
  gate stay comparable (amendment-1 pattern). Rows without a leaf
  assignment or with a missing/unrecognised unit are SKIPPED and counted,
  never flagged and never guessed. The flag never overwrites a unit
  (pack-unit-price contract rule 5): hr#1568 comment 7626005523 refuted a
  pack defect for the &go row (EAN 3838471026543, kava.napitak in kg) —
  the arithmetic is right; the residual surfaces as this column.

Amendments (Astra, via #281):
1. The gate uses the UNROUNDED rate and exits 1 when the rate exceeds
   ``--max-rate`` (percent). The gate is applied to the ORIGINAL metric's
   unrounded rate — the tracked, comparable number; the multipack-inclusive
   rate is printed beside it (epic #266 R3: adding the kind raises the rate
   before RC3-T1 lands, both numbers are reported).
2. Coverage: rows judged vs rows skipped (multipack names, missing units) are
   printed; the run fails when coverage drops more than 2 points below the
   baseline stored below (measured on the 2026-12-10 replay).
3. The replay side (tools/replay_sweep.py) never invents missing quotes.
"""

from __future__ import annotations

import argparse
import collections
import json
import os
import re
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from service.leaf_units import check_unit_vs_leaf  # noqa: E402

# Coverage baseline of the 2026-12-10 replay: 9566 judged of 11041 priced rows
# = 86.64 % (skipped: 1440 multipack-name rows, 37 missing-unit rows).
COVERAGE_BASELINE_PCT = 86.64
COVERAGE_DROP_LIMIT_POINTS = 2.0
DEFAULT_MAX_RATE_PCT = 1.0

SZ = re.compile(r"(?<![\d,.])(\d+(?:[.,]\d+)?)\s*(kg|g|ml|cl|dl|l)\b", re.I)
MULTI = re.compile(r"(\d+)\s*[x×*/]\s*\d", re.I)
N1 = re.compile(r"(?<![\d.])(\d+)\s*/\s*1(?!\d)")

_FACTORS = {
    "kg": (1.0, "KG"),
    "g": (0.001, "KG"),
    "l": (1.0, "L"),
    "ml": (0.001, "L"),
    "cl": (0.01, "L"),
    "dl": (0.1, "L"),
}

Product = dict[str, Any]
Chain = dict[str, Any]
Rows = dict[tuple[str, str], tuple[Product, Chain]]


def name_size(name: str | None, unit: str | None) -> float | None:
    """Single-pack name size in base units, or None (original semantics)."""
    if not name or MULTI.search(name) or re.search(r"\(\d+\)", name):
        return None
    m = SZ.findall(name)
    if len(m) != 1:
        return None
    v, u = float(m[0][0].replace(",", ".")), m[0][1].lower()
    f = _FACTORS[u]
    if (unit or "").upper() not in (f[1], f[1].lower(), f[1].upper()):
        return None
    return v * f[0]


def multipack_single_size(
    name: str | None, unit: str | None
) -> tuple[int, float] | None:
    """(pack count, single size) when the name carries an ``N/1`` marker.

    Only N >= 2 counts as a multipack ("1/1" is a single pack). The size must
    be the one parseable size in the row's unit family, exactly like
    :func:`name_size`; wholesale-case ``(N)`` names are excluded like there.
    """
    if not name or re.search(r"\(\d+\)", name):
        return None
    counts = [int(m.group(1)) for m in N1.finditer(name) if int(m.group(1)) >= 2]
    if not counts:
        return None
    m = SZ.findall(name)
    if len(m) != 1:
        return None
    v, u = float(m[0][0].replace(",", ".")), m[0][1].lower()
    f = _FACTORS[u]
    if (unit or "").upper() not in (f[1], f[1].lower(), f[1].upper()):
        return None
    return counts[0], v * f[0]


def classify(product: Product, chain: Chain, *, multipack: bool) -> str | None:
    """Defect kind for one priced row, or None. Original chain unless
    ``multipack`` adds the ``multipack_count`` kind after the arithmetic."""
    bq, mp = chain.get("base_quantity"), chain.get("min_price")
    up, unit = chain.get("unit_price_min"), chain.get("unit") or product.get("unit")
    if not mp:
        return "zero_price"
    if up is None:
        return "no_unit_price"
    if bq and abs(up * bq / mp - 1) > 0.02:
        return "unit_arith"
    name = chain.get("name") or product.get("name")
    if multipack:
        single = multipack_single_size(name, unit)
        if single and bq and abs(single[1] / bq - 1) <= 0.10:
            return "multipack_count"
    ns = name_size(name, unit)
    if ns and bq and abs(ns / bq - 1) > 0.10:
        return "name_vs_base_qty"
    return None


def _example(ean: str, ch: str, product: Product, chain: Chain) -> str:
    return (
        f"{ch}:{ean} '{(chain.get('name') or '')[:40]}' "
        f"price {chain.get('min_price')} unit_price {chain.get('unit_price_min')} "
        f"base_qty {chain.get('base_quantity')} "
        f"{chain.get('unit') or product.get('unit')}"
    )


def _docs_from(replay_dir: Path) -> list[dict[str, Any]]:
    """Cached docs of a replay dir: replayed.json, cache/replayed.json or a
    sweep run's cache/*.json (the original unit-metric layout)."""
    for candidate in (
        replay_dir / "replayed.json",
        replay_dir / "cache" / "replayed.json",
    ):
        if candidate.is_file():
            return [json.loads(candidate.read_text(encoding="utf-8"))]
    cache_dir = replay_dir / "cache"
    if cache_dir.is_dir():
        base, names = cache_dir, sorted(os.listdir(cache_dir))
    else:
        base = replay_dir
        names = sorted(n for n in os.listdir(replay_dir) if n.endswith(".json"))
    docs = []
    for fn in names:
        docs.append(json.loads((base / fn).read_text(encoding="utf-8")))
    return docs


def load_rows(replay_dir: Path) -> Rows:
    """Priced (ean, chain) rows, last doc wins per key (original semantics)."""
    rows: Rows = {}
    for doc in _docs_from(Path(replay_dir)):
        d = doc.get("data") if isinstance(doc, dict) else None
        if not isinstance(d, dict) or "products" not in d:
            continue
        for p in d["products"]:
            for c in p.get("chains", []):
                if c.get("min_price") is None:
                    continue
                rows[(p["ean"], c["chain"])] = (p, c)
    return rows


def _coverage(rows: Rows) -> dict[str, Any]:
    """Judged vs skipped rows: skipped = multipack names + missing units."""
    judged = skipped_multipack = skipped_missing_unit = 0
    for product, chain in rows.values():
        name = chain.get("name") or product.get("name") or ""
        unit = chain.get("unit") or product.get("unit")
        multi = bool(MULTI.search(name))
        no_unit = not unit
        if multi:
            skipped_multipack += 1
        if no_unit:
            skipped_missing_unit += 1
        if not multi and not no_unit:
            judged += 1
    total = len(rows)
    pct = 100 * judged / max(total, 1)
    return {
        "rows": total,
        "judged": judged,
        "skipped": total - judged,
        "skipped_multipack": skipped_multipack,
        "skipped_missing_unit": skipped_missing_unit,
        "pct": pct,
    }


def unit_leaf_counts(rows: Rows) -> dict[str, Any]:
    """unit≠leaf counter (crawler#411, CAT-9): flagged vs agreeing rows
    and the skipped counts (no leaf assignment, missing unit, unknown
    unit). Rows are SKIPPED, never guessed; nothing is overwritten."""
    flagged = agrees = 0
    skipped_no_leaf = skipped_no_unit = skipped_unknown_unit = 0
    examples: list[str] = []
    for (ean, ch), (product, chain) in rows.items():
        name = chain.get("name") or product.get("name")
        unit = chain.get("unit") or product.get("unit")
        chk = check_unit_vs_leaf(name, unit)
        if chk.status == "flagged":
            flagged += 1
            if len(examples) < 4:
                examples.append(
                    f"{ch}:{ean} '{(name or '')[:40]}' leaf {chk.leaf_id} "
                    f"(unit {chk.leaf_unit}) vs parsed {chk.parsed_unit}"
                )
        elif chk.status == "agrees":
            agrees += 1
        elif chk.status == "skipped_no_leaf":
            skipped_no_leaf += 1
        elif chk.status == "skipped_no_unit":
            skipped_no_unit += 1
        elif chk.status == "skipped_unknown_unit":
            skipped_unknown_unit += 1
    return {
        "flagged": flagged,
        "agrees": agrees,
        "skipped_no_leaf": skipped_no_leaf,
        "skipped_no_unit": skipped_no_unit,
        "skipped_unknown_unit": skipped_unknown_unit,
        "examples": examples,
    }


def _pass(rows: Rows, *, multipack: bool) -> dict[str, Any]:
    cnt: collections.Counter[str] = collections.Counter()
    ex: dict[str, list[str]] = collections.defaultdict(list)
    for (ean, ch), (product, chain) in rows.items():
        cnt["rows"] += 1
        kind = classify(product, chain, multipack=multipack)
        if kind:
            cnt["defect"] += 1
            cnt[kind] += 1
            if len(ex[kind]) < 4:
                ex[kind].append(_example(ean, ch, product, chain))
    rate = 100 * cnt["defect"] / max(cnt["rows"], 1)
    return {
        "defects": cnt["defect"],
        # UNROUNDED rate — the gate consumes this value (amendment 1).
        "rate_pct": rate,
        "by_kind": {k: v for k, v in cnt.items() if k not in ("rows", "defect")},
        "examples": dict(ex),
    }


def measure(
    rows: Rows,
    *,
    max_rate: float,
    coverage_baseline: float = COVERAGE_BASELINE_PCT,
) -> dict[str, Any]:
    """Both metric lines, the unit≠leaf column (crawler#411), coverage
    and the two gates over one row map."""
    original = _pass(rows, multipack=False)
    with_multipack = _pass(rows, multipack=True)
    coverage = _coverage(rows)
    coverage["baseline_pct"] = coverage_baseline
    return {
        "rows": len(rows),
        "coverage": coverage,
        "original": original,
        "with_multipack_count": with_multipack,
        # crawler#411 (CAT-9): the unit≠leaf column — a counter line, NOT
        # part of either gate (the metric lines stay comparable).
        "unit_leaf": unit_leaf_counts(rows),
        "gate": {
            "max_rate_pct": max_rate,
            "rate_pct": original["rate_pct"],
            "basis": "original metric, unrounded rate",
            "passed": original["rate_pct"] <= max_rate,
        },
        "coverage_gate": {
            "drop_limit_points": COVERAGE_DROP_LIMIT_POINTS,
            "coverage_pct": coverage["pct"],
            "passed": coverage["pct"] >= coverage_baseline - COVERAGE_DROP_LIMIT_POINTS,
        },
    }


def run_metric(
    replay_dir: Path | str,
    max_rate: float,
    coverage_baseline: float = COVERAGE_BASELINE_PCT,
) -> dict[str, Any]:
    return measure(
        load_rows(Path(replay_dir)),
        max_rate=max_rate,
        coverage_baseline=coverage_baseline,
    )


def _kinds(by_kind: Mapping[str, int]) -> str:
    return ", ".join(f"{k}={v}" for k, v in sorted(by_kind.items())) or "-"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="Unit-price metric over a replay dir (crawler#281)."
    )
    ap.add_argument(
        "replay_dir",
        type=Path,
        help="dir with replayed.json, cache/replayed.json or a sweep cache/*.json",
    )
    ap.add_argument(
        "--max-rate",
        type=float,
        default=DEFAULT_MAX_RATE_PCT,
        help="gate threshold in percent on the UNROUNDED original-metric rate",
    )
    args = ap.parse_args(argv)
    # The coverage gate is tied to the stored baseline (COVERAGE_BASELINE_PCT)
    # and is NOT a CLI knob: a run must not be able to lower the baseline and
    # pass despite a coverage drop (crawler#302, Luna FIX). A custom baseline
    # is only injectable through the test API (run_metric / measure).
    result = run_metric(args.replay_dir, max_rate=args.max_rate)
    cov = result["coverage"]
    original = result["original"]
    with_multipack = result["with_multipack_count"]
    gate = result["gate"]
    coverage_gate = result["coverage_gate"]
    print(
        f"rows {result['rows']} judged {cov['judged']} skipped {cov['skipped']} "
        f"(multipack {cov['skipped_multipack']}, "
        f"missing-unit {cov['skipped_missing_unit']}) "
        f"coverage {cov['pct']:.2f} % (baseline {cov['baseline_pct']:.2f} %)"
    )
    print(
        f"original metric: {original['defects']}/{result['rows']} defects, "
        f"unrounded rate {original['rate_pct']:.4f} % "
        f"({_kinds(original['by_kind'])})"
    )
    print(
        f"with multipack_count: {with_multipack['defects']}/{result['rows']} "
        f"defects, unrounded rate {with_multipack['rate_pct']:.4f} % "
        f"({_kinds(with_multipack['by_kind'])})"
    )
    ul = result["unit_leaf"]
    ul_judged = ul["flagged"] + ul["agrees"]
    ul_skipped = (
        ul["skipped_no_leaf"] + ul["skipped_no_unit"] + ul["skipped_unknown_unit"]
    )
    print(
        f"unit≠leaf: {ul['flagged']} flagged of {ul_judged} judged "
        f"(skipped {ul_skipped}: no-leaf {ul['skipped_no_leaf']}, "
        f"no-unit {ul['skipped_no_unit']}, "
        f"unknown-unit {ul['skipped_unknown_unit']})"
    )
    print(
        f"gate: rate {gate['rate_pct']:.4f} % <= --max-rate {gate['max_rate_pct']} % "
        f"-> {'PASS' if gate['passed'] else 'FAIL'}"
    )
    print(
        f"coverage gate: {'PASS' if coverage_gate['passed'] else 'FAIL'} "
        f"(drop limit {coverage_gate['drop_limit_points']} points)"
    )
    print(json.dumps(result, ensure_ascii=False, indent=1))
    return 0 if gate["passed"] and coverage_gate["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
