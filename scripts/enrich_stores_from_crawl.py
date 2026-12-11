#!/usr/bin/env python3
"""RC6-T9 (cjena-crawler#292): enrichment rows from each chain's own stores.csv.

Reads <crawl-dir>/<chain>/stores.csv for the chains in CHAINS and appends rows
with a KNOWN (non-empty) address to the enrichment stores file. Code-only
stores are never guessed: they are listed on stdout for a later geocoding
pass. Idempotent: a (chain_code, code) pair already present in the enrichment
file is skipped, so re-running adds nothing.

Crawl stores.csv columns: store_id,type,address,city,zipcode,lat,lon
Enrichment columns: id,chain_code,code,type,address,city,zipcode,lat,lon,phone

New rows get ids max(existing id)+1 upward; lat/lon/phone stay empty (the
crawl does not carry them for these chains).

Usage: python scripts/enrich_stores_from_crawl.py --crawl-dir DIR
    [--enrichment PATH] [--dry-run]
"""

import argparse
import csv
import sys
from pathlib import Path

CHAINS = ("links", "cakovec", "babycenter", "bauhaus")
ENRICH_HEADER = "id,chain_code,code,type,address,city,zipcode,lat,lon,phone".split(",")
DEFAULT_ENRICHMENT = Path(__file__).resolve().parents[1] / "enrichment" / "stores.csv"


def load_existing(path: Path) -> tuple[set[tuple[str, str]], int]:
    """Return ((chain_code, code) pairs already present, max numeric id)."""
    seen: set[tuple[str, str]] = set()
    max_id = 0
    if not path.exists():
        return seen, max_id
    with path.open(newline="", encoding="utf-8") as fh:
        for row in csv.DictReader(fh):
            seen.add((row["chain_code"], row["code"]))
            try:
                max_id = max(max_id, int(row["id"]))
            except ValueError:
                pass
    return seen, max_id


def collect_new_rows(crawl_dir: Path, seen: set[tuple[str, str]]):
    """Rows with a known address per chain, plus code-only store lists."""
    new_rows: list[dict] = []
    code_only: dict[str, list[str]] = {}
    for chain in CHAINS:
        path = crawl_dir / chain / "stores.csv"
        if not path.exists():
            print(f"warning: no crawl file {path}", file=sys.stderr)
            continue
        codes_only: list[str] = []
        with path.open(newline="", encoding="utf-8") as fh:
            for row in csv.DictReader(fh):
                code = (row.get("store_id") or "").strip()
                if not code:
                    continue
                if (chain, code) in seen:
                    continue
                address = (row.get("address") or "").strip()
                if not address:
                    codes_only.append(code)
                    continue
                row_out = dict.fromkeys(ENRICH_HEADER, "")
                row_out["chain_code"] = chain
                row_out["code"] = code
                row_out["type"] = (row.get("type") or "").strip()
                row_out["address"] = address
                row_out["city"] = (row.get("city") or "").strip()
                row_out["zipcode"] = (row.get("zipcode") or "").strip()
                new_rows.append(row_out)
        if codes_only:
            code_only[chain] = codes_only
    return new_rows, code_only


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Append known-address rows")
    parser.add_argument("--crawl-dir", type=Path, required=True)
    parser.add_argument("--enrichment", type=Path, default=DEFAULT_ENRICHMENT)
    parser.add_argument(
        "--dry-run", action="store_true", help="print only, write nothing"
    )
    args = parser.parse_args(argv)

    seen, max_id = load_existing(args.enrichment)
    new_rows, code_only = collect_new_rows(args.crawl_dir, seen)
    for offset, row in enumerate(new_rows, start=1):
        row["id"] = str(max_id + offset)

    for chain, codes in sorted(code_only.items()):
        print(f"code-only (left for geocoding): {chain}: {', '.join(codes)}")
    if args.dry_run:
        for row in new_rows:
            print("would add:", ",".join(row[col] for col in ENRICH_HEADER))
        print(f"dry-run: {len(new_rows)} rows, file unchanged")
        return 0
    if not new_rows:
        print("nothing to add; enrichment file already up to date")
        return 0
    if not args.enrichment.exists():
        args.enrichment.write_text(",".join(ENRICH_HEADER) + "\n", encoding="utf-8")
    with args.enrichment.open("a", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=ENRICH_HEADER, lineterminator="\n")
        for row in new_rows:
            writer.writerow(row)
    print(f"added {len(new_rows)} rows to {args.enrichment}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
