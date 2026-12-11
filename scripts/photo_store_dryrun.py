#!/usr/bin/env python3
"""Dry run for the photo store (issue #388, epic #306).

Proves the shared photo helper end-to-end on a batch of real EANs:

1. Resolves each EAN's Open Food Facts product image (the ``x:image`` meta
   on the OFF product page) — robots.txt honoured, <= 1 req/s per host,
   generic User-Agent, via crawler.store.locator.LocatorHttp.
2. Downloads + stores the image and its 320 px WebP thumbnail under
   PHOTO_ROOT (default /mnt/e/cjena/photos), appending to progress.jsonl.
3. Writes one ``product_photo`` row per stored photo to the STAGING database
   (default cjena_facts_konzum), creating the table idempotently.
4. Prints per-source counts.

Safety (issue #388 constraints):
* Writes ONLY to the staging DB (cjena_facts_konzum) — never prod ``cjena``,
  never a 5432 TCP connection to prod. The staging table is additive
  (CREATE TABLE IF NOT EXISTS); the local user has CREATE on schema public,
  so no admin rights are needed. Prod DDL ships separately as
  service/db/migrations/2026-12-11_product_photo.sql via the normal release.
* Writes image files ONLY under PHOTO_ROOT — never in the repo, never /tmp.
* Never re-hosts chain photos here: this dry run exercises the OFF source.
  Chain-page photo resolution is the job of #307/#308/#310/#312.

Usage:
    uv run python scripts/photo_store_dryrun.py --limit 50
    uv run python scripts/photo_store_dryrun.py --limit 50 --dry-db   # no staging write

The ``--dry-db`` flag runs the fetch + file store but skips the staging DB
write (useful to rehearse without touching staging).
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import re
import sys
from collections import Counter
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

import asyncpg  # noqa: E402

from crawler.store.locator import LocatorError, LocatorHttp  # noqa: E402
from crawler.store.photo_store import (  # noqa: E402
    OFF_SOURCE,
    PRODUCT_PHOTO_DDL,
    PHOTO_UPSERT_SQL,
    PhotoStore,
    is_valid_ean,
)

OFF_PRODUCT_URL = "https://world.openfoodfacts.org/product/{ean}"

# The OFF product page carries the product image in <meta name="x:image">.
# (og:image is sometimes the OFF logo, not the product image — issue #388
# probe 2026-12-11.) Attribute order is handled defensively.
_X_IMAGE_PATTERNS = (
    re.compile(r'<meta[^>]*name="x:image"[^>]*content="([^"]+)"'),
    re.compile(r'<meta[^>]*content="([^"]+)"[^>]*name="x:image"'),
)


def resolve_off_image_url(ean: str, http: LocatorHttp) -> str | None:
    """Return the OFF product-image URL for ``ean``, or None if OFF has none.

    Fetches the OFF product page (robots + throttle enforced by LocatorHttp)
    and extracts the ``x:image`` meta. A 404 / no-image page yields None.
    """
    url = OFF_PRODUCT_URL.format(ean=ean)
    try:
        resp = http.get(url)
    except LocatorError as exc:
        print(f"  {ean}: page fetch failed ({exc})", file=sys.stderr)
        return None
    if resp.status_code != 200:
        return None
    for pattern in _X_IMAGE_PATTERNS:
        m = pattern.search(resp.text)
        if m:
            return m.group(1)
    return None


def read_eans(csv_path: Path, limit: int | None) -> list[str]:
    """Valid, deduped EANs from the enrichment CSV (barcode column)."""
    eans: list[str] = []
    seen: set[str] = set()
    with open(csv_path, newline="", encoding="utf-8") as fh:
        for row in csv.DictReader(fh):
            ean = (row.get("barcode") or "").strip()
            if not is_valid_ean(ean) or ean in seen:
                continue
            seen.add(ean)
            eans.append(ean)
            if limit and len(eans) >= limit:
                break
    return eans


async def write_staging_rows(dsn: str, records: list) -> int:
    """Create product_photo (idempotent) and upsert one row per record.

    Returns the number of rows written. Additive only — no prod DDL.
    """
    conn = await asyncpg.connect(dsn)
    try:
        await conn.execute(PRODUCT_PHOTO_DDL)
        for rec in records:
            await conn.execute(
                PHOTO_UPSERT_SQL,
                rec.ean,
                rec.source,
                rec.source_url,
                rec.sha256,
                rec.width,
                rec.height,
                rec.licence,
            )
    finally:
        await conn.close()
    return len(records)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--csv", default=str(_REPO_ROOT / "enrichment" / "products.csv"))
    ap.add_argument("--limit", type=int, default=50, help="target number of photos")
    ap.add_argument(
        "--max-scan",
        type=int,
        default=200,
        help="cap on EANs scanned before giving up on the target",
    )
    ap.add_argument(
        "--root",
        default="/mnt/e/cjena/photos",
        help="photo store root (never the repo, never /tmp)",
    )
    ap.add_argument(
        "--staging-dsn",
        default="postgresql:///cjena_facts_konzum",
        help="staging DB DSN (default: our own staging DB)",
    )
    ap.add_argument(
        "--dry-db",
        action="store_true",
        help="fetch + store files but skip the staging DB write",
    )
    args = ap.parse_args()

    root = Path(args.root)
    if root.is_relative_to(_REPO_ROOT) or str(root) == "/tmp":
        print(
            f"ERROR: photo root {root} must be outside the repo and /tmp",
            file=sys.stderr,
        )
        return 2

    # Scan EANs until we have `limit` stored photos (or hit max-scan).
    # One shared LocatorHttp enforces robots + throttle + retries for both
    # the product-page lookups and the image downloads.
    http = LocatorHttp(
        log_path=_REPO_ROOT / "evidence" / "photo-store-388" / "dryrun-fetch-log.txt"
    )
    store = PhotoStore(root=root, http=http)
    records = []
    scanned = 0
    no_image = 0
    try:
        for ean in read_eans(Path(args.csv), args.max_scan):
            scanned += 1
            image_url = resolve_off_image_url(ean, http)
            if image_url is None:
                no_image += 1
                continue
            try:
                rec = store.fetch(ean, OFF_SOURCE, image_url)
            except Exception as exc:  # noqa: BLE001 - dry run reports, never aborts
                print(f"  {ean}: store failed ({exc})", file=sys.stderr)
                continue
            records.append(rec)
            if len(records) >= args.limit:
                break
    finally:
        store.close()

    # Per-source counts (issue #388 AC2).
    counts = Counter(rec.source for rec in records)
    print(
        f"\nScanned {scanned} EANs; {no_image} had no OFF image; "
        f"{len(records)} photos stored."
    )
    print("Per-source counts:")
    for source, n in sorted(counts.items()):
        print(f"  {source}: {n}")
    print(f"Photos root: {root}")
    print(f"  originals: {sum(1 for r in records if r.path.is_file())}")
    print(f"  thumbs:    {sum(1 for r in records if r.thumb_path.is_file())}")
    print(f"  progress log: {root / 'progress.jsonl'}")

    if args.dry_db:
        print("\n--dry-db: skipped staging DB write.")
        return 0

    written = asyncio.run(write_staging_rows(args.staging_dsn, records))
    print(f"\nWrote {written} rows to staging ({args.staging_dsn}).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
