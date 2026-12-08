#!/usr/bin/env python3
"""Carry the Tisak/iNovine store fields into enrichment/stores.csv (cjena-hr#30).

WHY
    The 736 kiosk rows of ``enrichment/stores.csv`` — the curated store
    registry the town mapper reads as its store list — were committed with
    ``address``, ``city`` and ``zipcode`` empty (Tisak: c044937, iNovine:
    525b52f). With no city, all 736 were assigned to a town by
    nearest-centroid inference (confidence 0.90-0.97) instead of by name
    match (0.98+), so the UI showed a blank chain/address for them
    (audit-town-22) and the town map lost its confidence.

    The crawler adapters DO extract these fields — ``crawler/store/tisak.py``
    parses street/postcode/city from each price-file name and
    ``crawler/store/inovine.py`` parses them from the store dropdown — and
    the crawl write path (``crawler/store/output.py``) preserves them into
    each chain's ``stores.csv``. The 2026-12-06 crawl output therefore
    already carries city/address/postcode for every kiosk store. What was
    missing is the step that carries them into the curated registry, so this
    script is that step. No network call: it reads an existing crawl.

WHAT IT DOES
    For every row of ``enrichment/stores.csv`` whose ``chain_code`` is
    ``tisak`` or ``inovine`` and whose ``city`` is empty, look the store up
    by ``code`` in the given crawl's ``<chain>/stores.csv`` and copy
    ``address``, ``city`` and ``zipcode``. A row that already carries a city
    is never overwritten (the registry is curated; this heals empty fields
    only). ``id``, ``type``, ``lat``, ``lon`` and ``phone`` are never
    touched. The write is byte-faithful: only the healed cells change, so
    ``git diff`` shows exactly the healed rows.

    Idempotent — a second run changes nothing. ``--check`` writes nothing
    and exits 1 when a run would change something.

USAGE
    # heal the repo registry from an existing crawl (no network)
    uv run python scripts/fill_kiosk_store_fields.py --crawl-dir <dir>

    # verify it is a no-op (idempotence / CI guard)
    uv run python scripts/fill_kiosk_store_fields.py --crawl-dir <dir> --check
"""

from __future__ import annotations

import argparse
import csv
import sys
from pathlib import Path

# The chains this issue names; their registry rows are the ones healed.
KIOSK_CHAINS = ("tisak", "inovine")
# The fields the issue names, carried from the crawl into the registry.
FILL_FIELDS = ("address", "city", "zipcode")

_DEFAULT_REGISTRY = Path(__file__).resolve().parents[1] / "enrichment" / "stores.csv"


def load_crawl_stores(crawl_dir: Path, chain: str) -> dict[str, dict[str, str]]:
    """One chain's store rows from a crawl's ``stores.csv``, keyed by store id.

    Raises ``FileNotFoundError`` when the crawl holds no output for the chain.
    """
    path = Path(crawl_dir) / chain / "stores.csv"
    if not path.is_file():
        raise FileNotFoundError(f"no crawl output for chain {chain!r}: {path}")
    with open(path, encoding="utf-8", newline="") as f:
        return {row["store_id"]: row for row in csv.DictReader(f)}


def fill_rows(
    rows: list[dict[str, str]],
    crawl_stores: dict[str, dict[str, dict[str, str]]],
) -> tuple[int, list[str]]:
    """Heal the empty kiosk rows in place; return ``(filled, unfilled_codes)``.

    ``crawl_stores`` maps chain code -> {store_id: row}. A kiosk row is healed
    only when its ``city`` is empty and the crawl supplies a non-empty value
    for at least one of the fill fields; the crawl's ``address``, ``city`` and
    ``zipcode`` are copied when present. Rows that already carry a city, and
    non-kiosk rows, are never touched. ``unfilled`` lists the kiosk codes the
    crawl could not supply (absent from the crawl, or cityless there).
    """
    filled = 0
    unfilled: list[str] = []
    for row in rows:
        if row["chain_code"] not in KIOSK_CHAINS or row["city"].strip():
            continue
        source = crawl_stores.get(row["chain_code"], {}).get(row["code"])
        if source is None:
            unfilled.append(row["code"])
            continue
        changed = False
        for field in FILL_FIELDS:
            value = (source.get(field) or "").strip()
            if value and not row[field].strip():
                row[field] = value
                changed = True
        if changed:
            filled += 1
        else:
            unfilled.append(row["code"])
    return filled, unfilled


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Carry the Tisak/iNovine store fields into "
        "enrichment/stores.csv (cjena-hr#30)."
    )
    parser.add_argument(
        "--crawl-dir",
        type=Path,
        required=True,
        help="directory holding <chain>/stores.csv from an existing crawl",
    )
    parser.add_argument(
        "--registry",
        type=Path,
        default=_DEFAULT_REGISTRY,
        help="path to enrichment/stores.csv (default: the repo file)",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="write nothing; exit 1 when a run would change something",
    )
    args = parser.parse_args(argv)

    registry: Path = args.registry
    if not registry.is_file():
        print(f"registry not found: {registry}", file=sys.stderr)
        return 2

    with open(registry, encoding="utf-8", newline="") as f:
        reader = csv.DictReader(f)
        fieldnames = list(reader.fieldnames or [])
        rows = list(reader)

    crawl_stores: dict[str, dict[str, dict[str, str]]] = {}
    for chain in KIOSK_CHAINS:
        try:
            crawl_stores[chain] = load_crawl_stores(args.crawl_dir, chain)
        except FileNotFoundError as e:
            print(f"error: {e}", file=sys.stderr)
            return 2

    filled, unfilled = fill_rows(rows, crawl_stores)

    if unfilled:
        print(
            f"warning: {len(unfilled)} kiosk code(s) not healed (absent from the "
            f"crawl, or cityless there): {unfilled}",
            file=sys.stderr,
        )

    if args.check:
        if filled:
            print(f"check: {filled} kiosk row(s) would change", file=sys.stderr)
            return 1
        print("check: registry already carries every kiosk field")
        return 0

    if not filled:
        print("no change: every kiosk row already carries its fields")
        return 0

    with open(registry, "w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames, lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)
    print(f"filled {filled} kiosk row(s) in {registry}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
