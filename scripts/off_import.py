#!/usr/bin/env python3
"""Open Food Facts (OFF) offline import for cjena-crawler — issue #178.

Streams an OFF offline CSV export (tab-separated, gzip-compressed), keeps
ONLY products whose `code` is an exact valid EAN (GS1 mod-10 check digit
valid; GTIN-8/12/13/14), and writes label facts (EU 1169/2011 scope) into
`product_info` in the target database, keyed by EAN.

Owner ruling (#178): facts are keyed by EAN and shown in EVERY chain that
sells it. Match = EXACT valid EAN only, never names. Products without a
valid EAN get facts only from their own chain's page — this script simply
skips them. FACTS ONLY: no marketing descriptions, no ratings, no chain
photos re-hosted. OFF images are referenced by URL + CC-BY-SA license only.

Usage:
    uv run python scripts/off_import.py \
        --csv /path/to/en.openfoodfacts.org.products.csv.gz \
        --dsn postgresql://...@127.0.0.1:5432/cjena_facts_off \
        [--limit N] [--ean-allowlist FILE] [--dry-run]

Writes go ONLY to the DSN given (the staging DB; never the live cjena).
Reads are confined to the --csv file and, with --ean-allowlist, a plain
text file of EANs (one per line).

Exit codes: 0 ok, 2 bad arguments/IO, 3 DB error.
"""

from __future__ import annotations

import argparse
import csv
import gzip
import json
import subprocess
import sys
import time
from collections.abc import Callable

# --------------------------------------------------------------------------
# EAN validation (GS1 check digit, mod-10)
# --------------------------------------------------------------------------

VALID_GTIN_LENGTHS = (8, 12, 13, 14)  # EAN-8, UPC-A, EAN-13, GTIN-14


def ean_check_digit_ok(code: str) -> bool:
    """True iff `code` is all digits, a standard GTIN length, and its
    GS1 mod-10 check digit is valid. Whitespace is tolerated; anything
    else (internal codes, prefixes like 'studenac:000001', wrong length,
    bad check digit) is False."""
    code = code.strip()
    if not code.isdigit() or len(code) not in VALID_GTIN_LENGTHS:
        return False
    digits = [int(c) for c in code]
    total = 0
    # Weights alternate 3/1 from the left; the digit right before the
    # check digit always carries weight 3.
    for i, d in enumerate(digits[:-1]):
        total += d * (3 if (len(digits) - 2 - i) % 2 == 0 else 1)
    return (10 - total % 10) % 10 == digits[-1]


# --------------------------------------------------------------------------
# product_info DDL (issue #178, fixed schema)
# --------------------------------------------------------------------------

PRODUCT_INFO_DDL = """
CREATE TABLE IF NOT EXISTS product_info (
    ean           TEXT PRIMARY KEY,
    brand         TEXT,
    net_qty       TEXT,
    ingredients   TEXT,
    allergens     TEXT[],
    nutrition     JSONB,
    storage       TEXT,
    origin        TEXT,
    producer      TEXT,
    image_url     TEXT,
    image_license TEXT,
    sources       JSONB,
    updated_at    TIMESTAMPTZ NOT NULL DEFAULT now()
);
"""

# Columns written by the COPY, in order.
COPY_COLUMNS = [
    "ean",
    "brand",
    "net_qty",
    "ingredients",
    "allergens",
    "nutrition",
    "storage",
    "origin",
    "producer",
    "image_url",
    "image_license",
    "sources",
]

# OFF image license (world.openfoodfacts.org/data: product images are
# CC-BY-SA; database contents ODbL). We store the URL + license only,
# never re-host the image file (owner ruling #178).
IMAGE_LICENSE = (
    "CC-BY-SA 3.0 (Open Food Facts); see https://world.openfoodfacts.org/data"
)

# Nutrition nutrients lifted from the *_100g columns into the nutrition
# JSONB (EU 1169/2011 declared values per 100 g/100 ml where present).
NUTRIENT_COLUMNS = [
    "energy-kcal_100g",
    "energy-kj_100g",
    "proteins_100g",
    "fat_100g",
    "saturated-fat_100g",
    "monounsaturated-fat_100g",
    "polyunsaturated-fat_100g",
    "carbohydrates_100g",
    "sugars_100g",
    "starch_100g",
    "fiber_100g",
    "sodium_100g",
    "salt_100g",
    "vitamin-a_100g",
    "vitamin-d_100g",
    "vitamin-e_100g",
    "vitamin-k_100g",
    "vitamin-c_100g",
    "vitamin-b1_100g",
    "vitamin-b2_100g",
    "vitamin-b6_100g",
    "vitamin-b9_100g",
    "vitamin-b12_100g",
    "potassium_100g",
    "calcium_100g",
    "phosphorus_100g",
    "iron_100g",
    "magnesium_100g",
    "zinc_100g",
    "iodine_100g",
]


def build_nutrition(get: Callable[[str], str]) -> dict | None:
    """Nutrition JSONB from *_100g columns; None when no nutrient value
    is present. Keys keep the OFF names minus the _100g suffix."""
    out: dict[str, object] = {"per": "100g/100ml"}
    found = False
    for col in NUTRIENT_COLUMNS:
        v = (get(col) or "").strip()
        if not v:
            continue
        try:
            out[col.removesuffix("_100g")] = float(v)
            found = True
        except ValueError:
            continue
    grade = (get("nutriscore_grade") or "").strip()
    if grade:
        out["nutriscore_grade"] = grade
        found = True
    return out if found else None


# --------------------------------------------------------------------------
# Row extraction
# --------------------------------------------------------------------------


def pg_array_literal(parts: list[str] | None) -> str | None:
    """Render a text[] as a Postgres array literal for COPY text format.
    Elements are double-quoted when they contain characters that would
    break the literal (commas, quotes, braces, whitespace, backslashes)."""
    if not parts:
        return None
    out = []
    for p in parts:
        if p == "" or any(ch in p for ch in ',{}"\\ '):
            out.append('"' + p.replace("\\", "\\\\").replace('"', '\\"') + '"')
        else:
            out.append(p)
    return "{" + ",".join(out) + "}"


def extract_facts(
    get: Callable[[str], str], code: str, dump_url: str, dump_date: str
) -> tuple[str | None, ...]:
    """Map one OFF CSV row (via a column getter) to a product_info COPY
    tuple. The EAN was already validated by the caller."""
    brand = (get("brands") or "").strip() or None
    if brand:
        # OFF `brands` can hold several comma-separated brands; the first
        # is the product's brand of record.
        brand = brand.split(",")[0].strip() or None

    ingredients = (get("ingredients_text") or "").strip() or None
    nutrition = build_nutrition(get)

    raw_allergens = (get("allergens") or "").strip()
    allergens = (
        [p.strip() for p in raw_allergens.split(",") if p.strip()]
        if raw_allergens
        else None
    )

    storage = (get("conservation_conditions") or "").strip() or None
    origin = (get("origins") or "").strip() or None
    # Closest factual "who made it" fields OFF exposes: manufacturing
    # place and emb codes (establishment numbers).
    producer = (get("manufacturing_places") or "").strip() or None

    image_url = (
        (get("image_front_url") or "").strip()
        or (get("image_url") or "").strip()
        or None
    )

    sources = {
        "source": "openfoodfacts",
        "dump_url": dump_url,
        "dump_date": dump_date,
        "product_url": f"https://world.openfoodfacts.org/api/v2/product/{code}",
        "database_license": "ODbL 1.1",
        "image_license": IMAGE_LICENSE,
    }

    return (
        code,
        brand,
        (get("quantity") or "").strip() or None,
        ingredients,
        pg_array_literal(allergens),
        json.dumps(nutrition, ensure_ascii=False) if nutrition else None,
        storage,
        origin,
        producer,
        image_url,
        IMAGE_LICENSE if image_url else None,
        json.dumps(sources, ensure_ascii=False),
    )


# --------------------------------------------------------------------------
# DB writing via psql subprocess (psycopg may not be installed)
# --------------------------------------------------------------------------


def psql_run(dsn: str, sql: str) -> subprocess.CompletedProcess:
    proc = subprocess.run(
        ["psql", dsn, "-v", "ON_ERROR_STOP=1", "-q", "-t", "-A"],
        input=sql.encode("utf-8"),
        capture_output=True,
    )
    if proc.returncode != 0:
        sys.stderr.write(proc.stderr.decode("utf-8", "replace"))
        raise RuntimeError(f"psql failed rc={proc.returncode}")
    return proc


def _sanitize_field(s: bytes) -> bytes:
    """Escape a COPY-text field: backslash, tab/newline/CR via PG escapes,
    NUL dropped (PG text cannot store \\x00; it also truncates psql input),
    other control characters as octal escapes (\\ooo)."""
    out = bytearray()
    for b in s:
        if b == 0x5C:  # backslash
            out += b"\\\\"
        elif b == 0x09:  # tab
            out += b"\\t"
        elif b == 0x0A:  # newline
            out += b"\\n"
        elif b == 0x0D:  # CR
            out += b"\\r"
        elif b == 0x00:  # NUL: PG text cannot hold it
            out += b" "
        elif b < 0x20 or b == 0x7F:
            out += ("\\%03o" % b).encode("ascii")
        else:
            out.append(b)
    return bytes(out)


def copy_rows(dsn: str, tuples: list[tuple]) -> None:
    """COPY tuples into product_info via psql FROM STDIN (text format:
    tab-delimited, NULL as \\N, control characters escaped).
    No psycopg dependency."""
    out = bytearray()
    for t in tuples:
        fields = []
        for v in t:
            if v is None:
                fields.append(b"\\N")
            else:
                fields.append(_sanitize_field(str(v).encode("utf-8")))
        out += b"\t".join(fields) + b"\n"
    sql = (
        "COPY product_info ("
        + ", ".join(COPY_COLUMNS)
        + ") FROM STDIN WITH (FORMAT text, NULL '\\N')"
    )
    proc = subprocess.run(
        ["psql", dsn, "-v", "ON_ERROR_STOP=1", "-q", "-c", sql],
        input=bytes(out),
        capture_output=True,
    )
    if proc.returncode != 0:
        sys.stderr.write(proc.stderr.decode("utf-8", "replace"))
        raise RuntimeError("COPY FROM STDIN failed")


# --------------------------------------------------------------------------
# Main streaming import
# --------------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="OFF offline import into product_info (issue #178)"
    )
    ap.add_argument("--csv", required=True, help="OFF CSV export (.gz or plain)")
    ap.add_argument("--dsn", required=True, help="target DB DSN (staging only)")
    ap.add_argument(
        "--dump-url",
        default="https://static.openfoodfacts.org/data/en.openfoodfacts.org.products.csv.gz",
    )
    ap.add_argument(
        "--dump-date", default="", help="dump date stamp recorded in sources"
    )
    ap.add_argument(
        "--limit", type=int, default=0, help="stop after N scanned rows (sampling)"
    )
    ap.add_argument(
        "--ean-allowlist",
        default="",
        help="file with one EAN per line; only these EANs are imported",
    )
    ap.add_argument("--batch", type=int, default=20000, help="rows per COPY batch")
    ap.add_argument(
        "--dry-run", action="store_true", help="parse+validate, do not write"
    )
    args = ap.parse_args(argv)

    allowlist: set[str] | None = None
    if args.ean_allowlist:
        with open(args.ean_allowlist, encoding="utf-8") as fh:
            allowlist = {line.strip() for line in fh if line.strip()}
        print(f"allowlist loaded: {len(allowlist)} EANs", flush=True)

    if not args.dry_run:
        try:
            psql_run(args.dsn, PRODUCT_INFO_DDL)
        except RuntimeError as e:
            sys.stderr.write(f"DDL failed: {e}\n")
            return 3

    # Column index map built from the CSV header (positional access is
    # much faster than DictReader for multi-million-row exports).
    opener = gzip.open if args.csv.endswith(".gz") else open
    with opener(args.csv, "rt", encoding="utf-8", newline="") as fh:  # type: ignore[arg-type]
        header = next(csv.reader(fh, delimiter="\t"))
    col = {name: i for i, name in enumerate(header)}
    for required in ("code",):
        if required not in col:
            sys.stderr.write(f"CSV header lacks column '{required}'\n")
            return 2

    t0 = time.time()
    scanned = 0
    invalid_ean = 0
    not_in_allowlist = 0
    dup = 0
    inserted = 0
    seen: set[str] = set()
    batch: list[tuple] = []
    field_counts: dict[str, int] = {}
    code_i = col["code"]

    with opener(args.csv, "rt", encoding="utf-8", newline="") as fh:  # type: ignore[arg-type]
        reader = csv.reader(fh, delimiter="\t")
        next(reader)  # header
        for fields in reader:
            scanned += 1
            if args.limit and scanned > args.limit:
                scanned -= 1
                break
            if len(fields) <= code_i:
                invalid_ean += 1
                continue
            code = fields[code_i].strip()
            if not ean_check_digit_ok(code):
                invalid_ean += 1
                continue
            if allowlist is not None and code not in allowlist:
                not_in_allowlist += 1
                continue
            if code in seen:
                dup += 1
                continue
            seen.add(code)

            def get(name: str, _f=fields) -> str:
                i = col.get(name)
                return _f[i] if i is not None and i < len(_f) else ""

            tup = extract_facts(get, code, args.dump_url, args.dump_date)
            for i, name in enumerate(COPY_COLUMNS):
                if tup[i] is not None:
                    field_counts[name] = field_counts.get(name, 0) + 1
            batch.append(tup)
            if len(batch) >= args.batch:
                if not args.dry_run:
                    copy_rows(args.dsn, batch)
                inserted += len(batch)
                batch = []
                print(
                    f"  ... {scanned} rows scanned, {inserted} facts written "
                    f"({time.time() - t0:.0f}s)",
                    flush=True,
                )
    if batch and not args.dry_run:
        copy_rows(args.dsn, batch)
        inserted += len(batch)

    elapsed = time.time() - t0
    summary = {
        "rows_scanned": scanned,
        "invalid_or_non_ean_skipped": invalid_ean,
        "skipped_not_in_allowlist": not_in_allowlist,
        "duplicate_codes": dup,
        "facts_written": inserted,
        "field_non_null_counts": field_counts,
        "elapsed_seconds": round(elapsed, 1),
        "dry_run": args.dry_run,
    }
    print(json.dumps(summary, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
