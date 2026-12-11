"""Unit≠leaf flag writer — cjena-crawler #411 (CAT-9, RC3).

Reads crawl product CSVs (the ``product_id,barcode,name,brand,category,
unit,quantity`` layout) and writes the unit-vs-leaf-default flag as NEW
records. NEVER overwrites anything: source rows are read-only (names,
units, quantities, EANs, prices untouched), the JSONL output is
append-only, and the database path is INSERT-only
(``ON CONFLICT DO NOTHING``). pack-unit-price contract rule 5: conflicts
are visible, never silently resolved.

Process rule 1 (stateful runs): the database path writes into a scratch
database named ``cjena_scratchdb_<pid>_<rand>`` — never ``cjena``, never
a reserved ``cjena_*`` name. The name is validated BEFORE connecting
(exit 2 otherwise). Measured 2026-12-11: role ``tomi`` has no CREATEDB
("permission denied to create database"); the needs-admin issue carries
the exact command. Until it is granted, the file path (``--out``) is the
proving path and the flag records are produced without a database.

Pure flag logic lives in ``service/leaf_units.py``; this script only
reads rows, computes the flag, and writes records.
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import json
import re
import sys
from pathlib import Path
from urllib.parse import urlsplit

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from service.leaf_units import check_unit_vs_leaf, normalize_unit  # noqa: E402

# Process rule 1: only scratch databases named cjena_scratchdb_<pid>_<rand>.
# 'cjena', 'cjena_integration_proof' and any other reserved cjena_* name is
# refused before connecting (exit 2).
_SCRATCH_DB_RE = re.compile(r"^cjena_scratchdb_\d+_[0-9a-z]+$")

# Mass/volume tokens only — lets the quantity override a placeholder unit column
# (Luna finding on PR #424: "1.00 kg" must flag kg-vs-l, not kom-vs-l).
_QTY_MASS_VOLUME_RE = re.compile(r"\b(kg|g|ml|cl|dl|l)\b", re.IGNORECASE)
_MASS_VOLUME_UNITS = {"kg", "l"}  # normalised mass/volume comparison tokens

_TABLE_DDL = """
CREATE TABLE IF NOT EXISTS unit_leaf_flags (
    source_chain  TEXT NOT NULL,
    product_id    TEXT NOT NULL,
    ean           TEXT NOT NULL,
    name          TEXT NOT NULL,
    raw_unit      TEXT,
    raw_quantity  TEXT,
    leaf_id       TEXT,
    leaf_unit     TEXT,
    parsed_unit   TEXT,
    unit_ne_leaf  BOOLEAN NOT NULL,
    status        TEXT NOT NULL,
    PRIMARY KEY (source_chain, product_id, ean)
)
"""

_INSERT_SQL = """
INSERT INTO unit_leaf_flags
    (source_chain, product_id, ean, name, raw_unit, raw_quantity,
     leaf_id, leaf_unit, parsed_unit, unit_ne_leaf, status)
VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11)
ON CONFLICT (source_chain, product_id, ean) DO NOTHING
"""


def validate_scratch_db_name(db_name: str | None) -> bool:
    """True only for ``cjena_scratchdb_<pid>_<rand>`` names."""
    return bool(db_name) and _SCRATCH_DB_RE.match(db_name) is not None


def _db_name_from_dsn(dsn: str) -> str | None:
    path = urlsplit(dsn).path.lstrip("/")
    return path or None


def _iter_csv_files(paths: list[str]) -> list[Path]:
    out: list[Path] = []
    for p in paths:
        path = Path(p)
        if path.is_dir():
            cand = path / "products.csv"
            if cand.is_file():
                out.append(cand)
            else:
                raise SystemExit(f"no products.csv under directory {path}")
        elif path.is_file():
            out.append(path)
        else:
            raise SystemExit(f"csv path not found: {path}")
    return out


def _chain_for(path: Path, override: str | None) -> str:
    if override:
        return override
    return path.parent.name


def _parsed_unit(row: dict[str, str]) -> str | None:
    """The parsed comparison unit for the unit-vs-leaf check.

    When the quantity specifies a MASS or VOLUME unit (e.g. "1.00 kg"), that is
    the real signal and wins over the unit column — the unit column is often a
    placeholder ("ko") while the quantity carries the true mass/volume (Luna
    finding on PR #424: the &go row must flag kg-vs-l, not kom-vs-l). Otherwise
    fall back to the unit column. None when neither gives a known unit —
    skipped, never guessed.
    """
    m = _QTY_MASS_VOLUME_RE.search(row.get("quantity") or "")
    qty_unit = normalize_unit(m.group(1)) if m else None
    if qty_unit in _MASS_VOLUME_UNITS:
        return qty_unit
    return normalize_unit(row.get("unit"))


def _flag_records(csv_files: list[Path], chain_override: str | None) -> list[dict]:
    records = []
    for path in csv_files:
        chain = _chain_for(path, chain_override)
        with path.open(newline="", encoding="utf-8") as f:
            reader = csv.DictReader(f)
            for row in reader:
                if (row.get("product_id") or "").strip().lower() == "product_id":
                    continue  # header repeated mid-file
                name = row.get("name")
                ean = row.get("barcode")
                if not ean:
                    continue
                rcats = [c for c in (row.get("category") or "").split(";") if c]
                chk = check_unit_vs_leaf(name, row.get("unit"), rcats)
                parsed = _parsed_unit(row)
                if parsed is None:
                    status = "skipped_no_unit"
                elif chk.leaf_id is None:
                    status = "skipped_no_leaf"
                elif chk.leaf_unit != parsed:
                    status = "flagged"
                else:
                    status = "agrees"
                records.append(
                    {
                        "source_chain": chain,
                        "product_id": row.get("product_id"),
                        "ean": ean,
                        "name": name,
                        "raw_unit": row.get("unit") or None,
                        "raw_quantity": row.get("quantity") or None,
                        "leaf_id": chk.leaf_id,
                        "leaf_unit": chk.leaf_unit,
                        "parsed_unit": parsed,
                        "unit_ne_leaf": status == "flagged",
                        "status": status,
                    }
                )
    return records


def _write_db(records: list[dict], dsn: str) -> None:
    import asyncpg

    async def _run() -> None:
        conn = await asyncpg.connect(dsn)
        try:
            await conn.execute(_TABLE_DDL)
            for rec in records:
                await conn.execute(
                    _INSERT_SQL,
                    rec["source_chain"],
                    rec["product_id"],
                    rec["ean"],
                    rec["name"],
                    rec["raw_unit"],
                    rec["raw_quantity"],
                    rec["leaf_id"],
                    rec["leaf_unit"],
                    rec["parsed_unit"],
                    rec["unit_ne_leaf"],
                    rec["status"],
                )
        finally:
            await conn.close()

    asyncio.run(_run())


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="Write unit≠leaf flags (crawler#411); never overwrites."
    )
    ap.add_argument(
        "--csv",
        action="append",
        required=True,
        metavar="PATH",
        help="crawl products.csv file, or a directory containing it (repeatable)",
    )
    ap.add_argument(
        "--out",
        metavar="PATH",
        help="append flag records as JSONL here (file proving path)",
    )
    ap.add_argument(
        "--db-url",
        metavar="DSN",
        help="scratch DB DSN (cjena_scratchdb_<pid>_<rand> only; INSERT-only)",
    )
    ap.add_argument(
        "--chain",
        metavar="CODE",
        help="override the chain code (default: the csv's parent directory name)",
    )
    args = ap.parse_args(argv)
    if not args.out and not args.db_url:
        ap.error("need --out (JSONL) or --db-url (scratch DB)")

    if args.db_url:
        db_name = _db_name_from_dsn(args.db_url)
        if not validate_scratch_db_name(db_name):
            print(
                f"refusing to write: database {db_name!r} is not a scratch "
                f"database (need cjena_scratchdb_<pid>_<rand>; never 'cjena' "
                f"or reserved cjena_* names)",
                file=sys.stderr,
            )
            return 2

    records = _flag_records(_iter_csv_files(args.csv), args.chain)

    if args.out:
        out = Path(args.out)
        with out.open("a", encoding="utf-8") as f:
            for rec in records:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        print(f"wrote {len(records)} flag records to {out}")

    if args.db_url:
        _write_db(records, args.db_url)
        print(f"inserted {len(records)} flag records (INSERT-only) into scratch DB")

    flagged = sum(1 for r in records if r["unit_ne_leaf"])
    print(f"{flagged} of {len(records)} rows flagged unit≠leaf")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
