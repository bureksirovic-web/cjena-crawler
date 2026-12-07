#!/usr/bin/env python3
"""towns-117-fix.py — cjena-hr#117: reorder duplicate-name rows in towns.csv.

Root cause (issue #117, measured 2026-12-07): data/towns.csv holds 328 town
names with more than one row; in 283 of those the rows disagree on
municipality, and in 305 the FIRST row's municipality differs from the town
name. A name-only lookup that takes the first match therefore returns an
arbitrary same-name settlement, not necessarily the town a store is in:

    senj    first row muni Buzet            -> real Senj is senj-2  (~88 km off)
    porec   first row muni Kutjevo          -> real Poreč is porec-2 (~339 km off)
    sibenik first row muni Veliki Grđevac   -> real Šibenik is sibenik-2 (~253 km off)
    vodice  first row muni Lanišće          -> real Vodice is vodice-3 (~235 km off)

What this script does
---------------------
Within every duplicate-name group, stably partitions the rows so that a row
whose municipality equals the town name (a town that is its own municipality)
comes FIRST; the remaining rows keep their original relative order. Rows
outside duplicate groups are not moved at all. Slugs, names, municipalities
and every other column are untouched — this is a pure row reorder, so:

  * cjena.store_town references town_slug and stays valid;
  * schema/load_towns.py upserts by slug and stays valid;
  * a fresh cjena.towns load (stage -> INSERT ... SELECT in file order) gets
    the corrected physical order, so `WHERE name_norm = X LIMIT 1` without
    ORDER BY returns the municipality-matching row.

Coverage (measured): 58 of the 328 duplicate groups have a municipality-
matching row and are fixed by the reorder — including all four cases named in
the issue. The other 270 groups have NO self-municipality row (the name is a
village name inside other municipalities); no ordering can make a name-only
lookup correct for them — those lookups must carry municipality context or
use postal code / coordinates (cjena_etl/towns.py already cascades
zipcode -> city -> coords -> manual-pending for the store→town mapping).
The unfixed groups are written to a review-list CSV for manual review.

Limitations
-----------
  * Re-running data/build_towns.py regenerates towns.csv in the register's
    identity sort order (naselje, zupanija, nazivPu), which undoes this
    reorder. The durable fix is to bake the same ordering rule into
    build_towns.py output (after slug assignment, stable-partition within
    name groups) — proposed in towns-117-report.md §4.
  * On the LIVE cjena DB, load_towns.py upserts existing rows in place, so
    physical order of existing tuples does not change on reload; a live
    reorder needs a table rewrite, or consumers should add
    `ORDER BY (cjena.f_unaccent(lower(municipality)) = name_norm) DESC`
    (pattern in towns-117-report.md §4).

Usage
-----
    python3 towns-117-fix.py                     # fix the cjena-hr register
    python3 towns-117-fix.py --in PATH --out PATH --review-list PATH
    python3 towns-117-fix.py --dry-run           # compute + verify, write nothing

Exit code 0 only when every verification check passes.
"""

from __future__ import annotations

import argparse
import csv
import sys
import unicodedata
from collections import Counter, defaultdict
from pathlib import Path

DEFAULT_IN = Path("/home/tomi/Research/jobs/2026-12-06-cjena-hr/data/towns.csv")


def fold(text: str) -> str:
    """Name key equivalent to cjena.towns.name_norm = f_unaccent(lower(name)).

    Verified against PostgreSQL public.unaccent on the live cjena DB
    (2026-12-07): 'Veliki Grđevac'->'veliki grdevac', 'Šibenik'->'sibenik',
    'Đakovo'->'dakovo'. đ/Đ do not decompose under NFD, so they are mapped
    explicitly (same rule as cjena_etl/towns.py's REGISTER_DSTROKE).
    """
    s = text.lower().replace("đ", "d").replace("Đ", "d")
    return "".join(
        c for c in unicodedata.normalize("NFD", s) if unicodedata.category(c) != "Mn"
    )


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument(
        "--in",
        dest="src",
        type=Path,
        default=DEFAULT_IN,
        help=f"input register (default: {DEFAULT_IN})",
    )
    ap.add_argument(
        "--out",
        type=Path,
        default=None,
        help="output path (default: <src>.fixed.csv; skipped with --dry-run)",
    )
    ap.add_argument(
        "--review-list",
        type=Path,
        default=None,
        help="write duplicate groups with NO self-municipality row here",
    )
    ap.add_argument(
        "--dry-run", action="store_true", help="compute and verify only; write nothing"
    )
    args = ap.parse_args()

    with args.src.open(newline="", encoding="utf-8") as f:
        reader = csv.reader(f)
        header = next(reader)
        rows = [tuple(r) for r in reader]

    name_i = header.index("name")
    muni_i = header.index("municipality")
    slug_i = header.index("slug")

    # ---- group by folded name ------------------------------------------------
    by_name: dict[str, list[int]] = defaultdict(list)
    for i, r in enumerate(rows):
        by_name[fold(r[name_i])].append(i)
    dup_groups = {n: idxs for n, idxs in by_name.items() if len(idxs) > 1}

    # ---- stable partition inside each duplicate group ------------------------
    # rows_to: output position for each input index; we rebuild the row list.
    out_rows: list[tuple[str, ...]] = []
    # Emit rows in input order; when a duplicate group's first member is
    # reached, emit that group's members reordered (self-muni first).
    emitted: set[int] = set()
    fixed_groups: list[str] = []
    for i, r in enumerate(rows):
        if i in emitted:
            continue
        key = fold(r[name_i])
        if key not in dup_groups:
            out_rows.append(r)
            emitted.add(i)
            continue
        members = dup_groups[key]
        self_muni = [j for j in members if fold(rows[j][muni_i]) == key]
        others = [j for j in members if j not in set(self_muni)]
        ordered = self_muni + others  # stable: original relative order kept
        out_rows.extend(rows[j] for j in ordered)
        emitted.update(members)
        if self_muni:
            fixed_groups.append(key)

    # ---- verification (fail loudly, exit non-zero) ---------------------------
    errors: list[str] = []
    if len(out_rows) != len(rows):
        errors.append(f"row count changed: {len(rows)} -> {len(out_rows)}")
    if Counter(out_rows) != Counter(rows):
        errors.append("output is not a permutation of the input (row multiset differs)")
    # minimality: rows outside duplicate groups must keep their relative order
    non_dup_in = [
        rows[i] for i in range(len(rows)) if fold(rows[i][name_i]) not in dup_groups
    ]
    non_dup_out = [r for r in out_rows if fold(r[name_i]) not in dup_groups]
    if non_dup_in != non_dup_out:
        errors.append("rows outside duplicate groups changed relative order")
    # first-match correctness for every fixed group
    first_by_key: dict[str, tuple[str, ...]] = {}
    for r in out_rows:
        k = fold(r[name_i])
        first_by_key.setdefault(k, r)
    for key in fixed_groups:
        r = first_by_key.get(key)
        if r is None or fold(r[muni_i]) != key:
            errors.append(f"group '{key}': first row municipality != name after fix")
    # slug stability: every slug still present exactly once
    slugs_in = Counter(r[slug_i] for r in rows)
    slugs_out = Counter(r[slug_i] for r in out_rows)
    if slugs_in != slugs_out:
        errors.append("slug multiset changed")

    # ---- report --------------------------------------------------------------
    total_dup = len(dup_groups)
    print(f"input rows:            {len(rows)}")
    print(f"duplicate-name groups: {total_dup}")
    print(f"groups fixed (self-muni row now first): {len(fixed_groups)}")
    print(
        f"groups unfixed (no self-muni row; need municipality context): "
        f"{total_dup - len(fixed_groups)}"
    )
    for case in ("senj", "porec", "sibenik", "vodice"):
        if case in dup_groups:
            r = first_by_key.get(case)
            if r is not None:
                print(
                    f"  first-match for '{case}' now: slug={r[slug_i]} "
                    f"name={r[name_i]} municipality={r[muni_i]}"
                )
    if errors:
        print("\nVERIFICATION FAILED:", file=sys.stderr)
        for e in errors:
            print(f"  - {e}", file=sys.stderr)
        return 1
    print(
        "verification: PASS (permutation, minimality, slug stability, "
        "first-match correctness)"
    )

    if args.dry_run:
        print("--dry-run: nothing written")
        return 0

    out_path = args.out or args.src.with_suffix(".fixed.csv")
    with out_path.open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(header)
        w.writerows(out_rows)
    print(f"wrote {out_path}")

    if args.review_list:
        unfixed = sorted(key for key in dup_groups if key not in set(fixed_groups))
        with args.review_list.open("w", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            w.writerow(
                [
                    "name_folded",
                    "slug",
                    "name",
                    "municipality",
                    "county",
                    "lat",
                    "lon",
                    "note",
                ]
            )
            for key in unfixed:
                for j in dup_groups[key]:
                    r = rows[j]
                    w.writerow(
                        [
                            key,
                            r[slug_i],
                            r[name_i],
                            r[muni_i],
                            r[header.index("county")],
                            r[header.index("lat")],
                            r[header.index("lon")],
                            "duplicate name; no row has municipality == name; "
                            "name-only lookup cannot disambiguate",
                        ]
                    )
        print(
            f"wrote {args.review_list} "
            f"({len(unfixed)} groups, {sum(len(dup_groups[k]) for k in unfixed)} rows)"
        )

    return 0


if __name__ == "__main__":
    sys.exit(main())
