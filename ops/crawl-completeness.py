#!/usr/bin/env python3
"""
Post-run crawl completeness check (bureksirovic-web/cjena-hr#79).

`crawler.cli.daily run` (vendored upstream, never edited) exits 0 whenever
at least one chain has data; individual chain failures never fail the run.
This script closes the gap WITHOUT touching daily.py: after a run (or any
time), it compares the chains that are actually COMPLETE in a crawl data
directory against the EXPECTED chain set and exits non-zero when the result
is below a threshold.

Data sources (mutually exclusive):
  * data-dir mode (default): reads `<root>/data/<DATE>/<chain>/{stores,
    products,prices}.csv` row counts, using the same definition of
    "complete" as `crawler.cli.daily` (each count >= THRESHOLD * EXPECTED,
    THRESHOLD and EXPECTED are read from crawler/cli/daily.py itself via
    AST, so there is a single source of truth and no copy to drift).
  * status mode: `--status-json FILE|-` consumes the JSON output of
    `python -m crawler.cli.daily status <root> -d <DATE> --json`.

Exit codes:
  0  every expected chain is complete (or >= --min-complete of them are)
  1  below the threshold; the incomplete chains are named in the output
  2  usage or environment error (bad date, unreadable status JSON, ...)

Expected chain set (see completeness-79-report.md for the determination):
the keys of EXPECTED in crawler/cli/daily.py. daily.py refuses to run when
any registered chain (crawler.crawl.get_chains) lacks an EXPECTED entry, so
the two sets are kept equal by invariant; when get_chains() is importable
this script cross-checks it and warns on divergence instead of guessing.

Run standalone:
    python3 ops/crawl-completeness.py <root> [--date YYYY-MM-DD]
    python3 ops/crawl-completeness.py --status-json - < ...status.json

No data is ever fabricated: chains with no data dir, missing CSVs, or
counts below the threshold are reported as incomplete with their real
counts.
"""

import argparse
import ast
import json
import sys
from datetime import date
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
DAILY_PY = REPO_ROOT / "crawler" / "cli" / "daily.py"
COUNT_FIELDS = ("stores", "products", "prices")

EXIT_OK = 0
EXIT_INCOMPLETE = 1
EXIT_ERROR = 2


def load_baseline(daily_path: Path = DAILY_PY) -> tuple[dict, float]:
    """Read EXPECTED and THRESHOLD from daily.py via AST (no imports, no
    third-party deps, single source of truth)."""
    tree = ast.parse(daily_path.read_text(encoding="utf-8"), filename=str(daily_path))
    expected: dict | None = None
    threshold: float | None = None
    for node in ast.walk(tree):
        # EXPECTED is an annotated assignment (EXPECTED: dict[...] = {...}),
        # THRESHOLD a plain one; accept both forms.
        if isinstance(node, ast.Assign) and len(node.targets) == 1:
            target, value = node.targets[0], node.value
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            target, value = node.target, node.value
        else:
            continue
        if not isinstance(target, ast.Name):
            continue
        if target.id == "EXPECTED" and expected is None:
            expected = ast.literal_eval(value)
        elif target.id == "THRESHOLD" and threshold is None:
            threshold = float(ast.literal_eval(value))
    if not expected:
        raise ValueError(f"No EXPECTED dict found in {daily_path}")
    if threshold is None:
        raise ValueError(f"No THRESHOLD constant found in {daily_path}")
    return expected, threshold


def registered_chains() -> list[str] | None:
    """get_chains() when importable (needs the project deps); None otherwise.

    Used only to cross-check the EXPECTED keys, never as the primary set:
    daily.py errors out when a registered chain has no EXPECTED entry, so
    EXPECTED keys are the operative baseline.
    """
    try:
        if str(REPO_ROOT) not in sys.path:
            sys.path.insert(0, str(REPO_ROOT))
        from crawler.crawl import get_chains  # noqa: PLC0415

        return get_chains()
    except Exception:
        return None


def count_lines(path: Path) -> int:
    """Mirror of crawler.cli.daily.count_lines."""
    with open(path, "rb") as f:
        return sum(chunk.count(b"\n") for chunk in iter(lambda: f.read(1 << 20), b""))


def count_rows(chain_dir: Path) -> tuple[int, ...] | None:
    """Mirror of crawler.cli.daily.count_rows: (stores, products, prices) or
    None if any of the three CSV files is missing. Always length 3 (one per
    COUNT_FIELDS entry), widened to tuple[int, ...] because the generator
    expression is not inferred as a fixed-length tuple."""
    paths = [chain_dir / f"{name}.csv" for name in COUNT_FIELDS]
    if not all(path.is_file() for path in paths):
        return None
    return tuple(max(count_lines(path) - 1, 0) for path in paths)


def is_complete(counts, expected, threshold: float) -> bool:
    """Mirror of crawler.cli.daily.is_complete: every count at least
    `threshold` * its expected value."""
    if counts is None:
        return False
    return all(actual >= threshold * exp for actual, exp in zip(counts, expected))


def check_data_dir(
    root: Path, day: date, expected: dict, threshold: float
) -> tuple[dict[str, dict], list[str]]:
    """Per-chain status from the data directory. Returns (status, warnings)."""
    warnings: list[str] = []
    data_root = root / "data" / f"{day:%Y-%m-%d}"
    status: dict[str, dict] = {}
    for chain in sorted(expected):
        counts = count_rows(data_root / chain)
        status[chain] = {
            "complete": is_complete(counts, expected[chain], threshold),
            "counts": counts,
            "reason": (
                "data dir missing"
                if not data_root.is_dir()
                else "chain data dir missing"
                if not (data_root / chain).is_dir()
                else "CSV files missing"
                if counts is None
                else f"counts below {threshold:.0%} of EXPECTED"
            ),
        }
    registered = registered_chains()
    if registered is None:
        warnings.append(
            "get_chains() not importable (project deps missing?); "
            "expected set = EXPECTED keys only"
        )
    elif set(registered) != set(expected):
        extra = sorted(set(registered) - set(expected))
        stale = sorted(set(expected) - set(registered))
        warnings.append(
            f"CRAWLERS/EXPECTED divergence: registered without EXPECTED: "
            f"{extra or 'none'}; EXPECTED without CRAWLERS: {stale or 'none'}"
        )
        for chain in extra:
            status[chain] = {
                "complete": False,
                "counts": None,
                "reason": "registered chain with no EXPECTED baseline",
            }
    return status, warnings


def check_status_json(
    payload: dict, expected: dict, threshold: float, day: date | None
) -> tuple[dict[str, dict], list[str]]:
    """Per-chain status from `daily status --json` output."""
    warnings: list[str] = []
    json_day = payload.get("date")
    if day is not None and json_day and json_day != f"{day:%Y-%m-%d}":
        warnings.append(f"--date is {day:%Y-%m-%d} but status JSON says {json_day}")
    json_threshold = payload.get("threshold")
    if json_threshold is not None and float(json_threshold) != threshold:
        warnings.append(
            f"status JSON threshold {json_threshold} != daily.py THRESHOLD {threshold}"
        )
    chains = payload.get("chains")
    if not isinstance(chains, dict):
        raise ValueError("status JSON has no 'chains' object")
    status: dict[str, dict] = {}
    for chain in sorted(expected):
        entry = chains.get(chain)
        if not isinstance(entry, dict):
            status[chain] = {
                "complete": False,
                "counts": None,
                "reason": "no row in status output",
            }
            continue
        actual = entry.get("actual")
        counts = (
            tuple(actual[f] for f in COUNT_FIELDS) if isinstance(actual, dict) else None
        )
        status[chain] = {
            "complete": bool(entry.get("complete"))
            and is_complete(counts, expected[chain], threshold),
            "counts": counts,
            "reason": (
                "reported complete=false"
                if not entry.get("complete")
                else "counts below threshold per status JSON"
            ),
        }
    extra = sorted(set(chains) - set(expected))
    if extra:
        warnings.append(f"status JSON has chains not in EXPECTED: {extra}")
    return status, warnings


def format_counts(counts) -> str:
    if counts is None:
        return "no data"
    return f"stores={counts[0]}, products={counts[1]}, prices={counts[2]}"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "root",
        type=Path,
        nargs="?",
        help="crawl state directory (contains data/<DATE>/<chain>/)",
    )
    parser.add_argument(
        "-d", "--date", type=date.fromisoformat, help="YYYY-MM-DD (default: today)"
    )
    parser.add_argument(
        "--min-complete",
        type=int,
        default=None,
        metavar="N",
        help="fail only if fewer than N chains are complete "
        "(default: every expected chain must be complete)",
    )
    source = parser.add_mutually_exclusive_group()
    source.add_argument(
        "--status-json",
        type=Path,
        metavar="FILE|-",
        help="read `daily status --json` output from FILE (or stdin with -) "
        "instead of the data directory",
    )
    args = parser.parse_args(argv)

    try:
        expected, threshold = load_baseline()
    except (OSError, ValueError, SyntaxError) as exc:
        print(f"ERROR: cannot read baseline from {DAILY_PY}: {exc}", file=sys.stderr)
        return EXIT_ERROR

    day = args.date or date.today()
    min_complete = args.min_complete
    if min_complete is None:
        min_complete = len(expected)
    if min_complete < 0:
        print("ERROR: --min-complete must be 0 or more", file=sys.stderr)
        return EXIT_ERROR

    try:
        if args.status_json is not None:
            raw = (
                sys.stdin.read()
                if str(args.status_json) == "-"
                else args.status_json.read_text(encoding="utf-8")
            )
            payload = json.loads(raw)
            status, warnings = check_status_json(payload, expected, threshold, day)
            origin = f"status JSON {args.status_json}"
        else:
            if args.root is None:
                parser.error("give a crawl root directory or --status-json")
            if not args.root.is_dir():
                print(f"ERROR: root {args.root} is not a directory", file=sys.stderr)
                return EXIT_ERROR
            status, warnings = check_data_dir(args.root, day, expected, threshold)
            origin = f"data dir {args.root / 'data' / f'{day:%Y-%m-%d}'}"
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        print(f"ERROR: cannot evaluate completeness: {exc}", file=sys.stderr)
        return EXIT_ERROR

    incomplete = {c: s for c, s in status.items() if not s["complete"]}
    n_complete = len(status) - len(incomplete)

    print(f"Crawl completeness for {day:%Y-%m-%d} (source: {origin})")
    print(
        f"Expected chains: {len(expected)} (EXPECTED keys in "
        f"{DAILY_PY.relative_to(REPO_ROOT)}; complete = each count >= "
        f"{threshold:.0%} of EXPECTED)"
    )
    for warning in warnings:
        print(f"WARNING: {warning}")
    print(f"Complete: {n_complete}/{len(status)}")
    if incomplete:
        print(f"Incomplete ({len(incomplete)}):")
        for chain, s in sorted(incomplete.items()):
            print(
                f"  {chain}: {format_counts(s['counts'])} "
                f"(expected {tuple(expected.get(chain, ()))}; {s['reason']})"
            )
    if n_complete < min_complete:
        print(
            f"FAIL: {n_complete}/{len(status)} chains complete, threshold "
            f"--min-complete={min_complete}. The ZIP for this date is NOT a "
            f"full day; do not treat it as complete for rebuild-from-ZIP."
        )
        return EXIT_INCOMPLETE
    print(
        f"PASS: {n_complete}/{len(status)} chains complete (threshold {min_complete})."
    )
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
