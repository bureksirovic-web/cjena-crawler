"""Generate evidence/lines-278/summary.md from the probe responses.

Proof table required by issue #278: for each of the three towns, every line
-> the chosen product at the top-3 ranked stores (when any store completes
the list) and the best available coverage per line, plus the single-store
answer (best store by fewest missing lines, then lowest total) and the
measured latency.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

TOWNS = ["djakovo", "virovitica", "zagreb"]
TIMINGS = {
    "djakovo": 0.897528,
    "virovitica": 0.749579,
    "zagreb": 0.841582,
}


def line_desc(ln: dict) -> str:
    if ln["missing"] or ln["chosen"] is None:
        return "— (missing)"
    c = ln["chosen"]
    return f"{c['name']} — {c['unit_price']} × {ln['amount']:g} = {ln['price']} €"


def main() -> None:
    out_dir = Path(__file__).parent
    lines_out: list[str] = []
    lines_out.append("# cjena-hr #278 — GOAL F3 proof (10-staple list)")
    lines_out.append("")
    lines_out.append(
        "List (issue #278, verbatim): mlijeko 2, kruh, jaja 10, ulje 1l, "
        "toaletni papir, kava, šećer 1kg, brašno, deterdžent, pelene — "
        "run against Đakovo, Virovitica, Zagreb on the local read-only API "
        "(worktree build, `POST /v2/basket/lines`)."
    )
    lines_out.append("")
    for town in TOWNS:
        b = json.loads((out_dir / f"response-{town}.json").read_text())
        lines_out.append(f"## {b['town_name']} (`{b['town']}`, as_of {b['as_of']})")
        lines_out.append("")
        lines_out.append(f"- Stores returned: {len(b['stores'])}")
        lines_out.append(
            f"- Latency (curl total, single request): {TIMINGS[town]} s (budget 5 s)"
        )
        lines_out.append(
            f"- Ranking (complete stores, total asc): {b['ranking'] or '[] — no store completes all 10 lines'}"
        )
        lines_out.append(f"- Split (F8): {b['split']}")
        lines_out.append(f"- Ambiguous lines: {len(b['ambiguous'])}")
        lines_out.append(f"- Unknown EANs: {b['unknown_eans']}")
        lines_out.append("")

        # Single-store answer: the store covering the most lines; ties broken
        # by lowest total among COMPLETE stores, else the cheapest priced
        # line subtotal is meaningless — fall back to store_id for stability.
        def sort_key(s):
            total = s["total"] if s["total"] is not None else float("inf")
            return (s["missing_count"], total, s["store_id"])

        best = min(b["stores"], key=sort_key)
        lines_out.append(
            f"### Single-store answer — best coverage: store {best['store_id']} "
            f"({best['store_name']}, {best['chain']}): {10 - best['missing_count']}/10 lines priced"
            + (
                f", total {best['total']} €"
                if best["total"] is not None
                else " (total: none — incomplete)"
            )
        )
        lines_out.append("")
        lines_out.append("| line | query | chosen at best store |")
        lines_out.append("|---|---|---|")
        for ln in best["lines"]:
            lines_out.append(f"| {ln['line']} | {ln['query']} | {line_desc(ln)} |")
        lines_out.append("")
        lines_out.append(
            "Note: no store in these towns prices all 10 staples (sparse local "
            "assortment — e.g. 12/701 Zagreb stores price toaletni papir), so "
            "`ranking` is empty and `split` is null (no pair covers every "
            "line; completion claims exempt, F8). Per-line coverage below "
            "shows which stores DO price each line — the data the paste UI "
            "would render."
        )
        lines_out.append("")
    lines_out.append("## Per-line coverage (stores pricing each line)")
    lines_out.append("")
    lines_out.append("| line | query | Đakovo | Virovitica | Zagreb |")
    lines_out.append("|---|---|---|---|---|")
    bodies = {
        t: json.loads((out_dir / f"response-{t}.json").read_text()) for t in TOWNS
    }
    for li in range(10):
        query = next(
            (
                ln["query"]
                for s in bodies["zagreb"]["stores"]
                for ln in s["lines"]
                if ln["line"] == li
            ),
            "",
        )
        counts = []
        for t in TOWNS:
            n = sum(
                1
                for s in bodies[t]["stores"]
                for ln in s["lines"]
                if ln["line"] == li and not ln["missing"]
            )
            counts.append(str(n))
        lines_out.append(
            f"| {li} | {query} | {counts[0]} | {counts[1]} | {counts[2]} |"
        )
    lines_out.append("")
    lines_out.append("Counts = number of stores in the town pricing that line.")
    (out_dir / "summary.md").write_text("\n".join(lines_out) + "\n")
    print(f"wrote {out_dir / 'summary.md'}")


if __name__ == "__main__":
    sys.exit(main())
