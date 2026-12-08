#!/usr/bin/env python3
"""Hand-check tool for the Konzum facts crawler (cjena-crawler#178).

Picks N random pages the crawler reported as "ok", re-extracts the key fields
from the RAW cached HTML with independent proximity regexes (a different
mechanism than the crawler's table/DL parsers), and compares them against the
rows in the staging DB. Prints a PASS/FAIL table; exit code 1 on any mismatch.

Usage:
  uv run python scripts/konzum_facts_handcheck.py --n 30 [--seed 178]
"""

from __future__ import annotations

import argparse
import asyncio
import json
import random
import re
import sys
from pathlib import Path

try:
    import asyncpg
except ImportError:
    sys.exit("asyncpg is required; run with the repo venv (uv run python ...)")

CACHE_DIR = "/home/tomi/Research/jobs/2026-12-06-cjena-hr/pdp-cache"
STAGING_DSN = "postgresql:///cjena_facts_konzum"

# label -> independent regex into the raw HTML (proximity match, not table parse)
NUTRIENT_PATTERNS = {
    "energy_kJ": r"Energija \(kJ/kcal\)</td>\s*<td[^>]*>\s*([0-9.,]+)\s*/",
    "energy_kcal": r"Energija \(kJ/kcal\)</td>\s*<td[^>]*>\s*[0-9.,]+\s*/\s*([0-9.,]+)",
    "fat_g": r"Masti \(g\)</td>\s*<td[^>]*>\s*([0-9.,]+)",
    "saturates_g": r"zasićene masne kiseline \(g\)</td>\s*<td[^>]*>\s*([0-9.,]+)",
    "carbohydrates_g": r"Ugljikohidrati \(g\)</td>\s*<td[^>]*>\s*([0-9.,]+)",
    "sugars_g": r"šećeri? \(g\)</td>\s*<td[^>]*>\s*([0-9.,]+)",
    "protein_g": r"Bjelančevine \(g\)</td>\s*<td[^>]*>\s*([0-9.,]+)",
    "salt_g": r"Sol \(g\)</td>\s*<td[^>]*>\s*([0-9.,]+)",
}


def dec(s: str) -> float | None:
    try:
        return float(s.replace(",", "."))
    except ValueError:
        return None


async def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--n", type=int, default=30)
    ap.add_argument("--seed", type=int, default=178)
    args = ap.parse_args()

    progress: dict[str, dict] = {}
    for line in (
        (Path(CACHE_DIR) / "progress.jsonl").read_text(encoding="utf-8").splitlines()
    ):
        try:
            rec = json.loads(line)
            progress[rec["url"]] = rec
        except (json.JSONDecodeError, KeyError):
            continue
    ok_urls = sorted(
        u for u, r in progress.items() if r.get("status") == "ok" and r.get("ean")
    )
    rng = random.Random(args.seed)
    sample = rng.sample(ok_urls, min(args.n, len(ok_urls)))
    print(
        f"{len(ok_urls)} pages parsed ok; hand-checking {len(sample)} random ones (seed {args.seed})\n"
    )

    conn = await asyncpg.connect(STAGING_DSN)
    failures = 0
    try:
        for url in sample:
            ean = progress[url]["ean"]
            import hashlib

            key = hashlib.sha1(url.encode()).hexdigest()
            html_path = Path(CACHE_DIR) / f"{key}.html"
            if not html_path.exists():
                print(f"FAIL {url}: cache file missing")
                failures += 1
                continue
            html = html_path.read_text(encoding="utf-8", errors="replace")
            row = await conn.fetchrow("SELECT * FROM product_info WHERE ean = $1", ean)
            if row is None:
                print(f"FAIL {url}: ean {ean} not in staging product_info")
                failures += 1
                continue
            checks: list[str] = []
            # nutrition: independent proximity regex vs stored jsonb
            # asyncpg returns jsonb as str; parse defensively either way.
            nut = row["nutrition"]
            if isinstance(nut, str):
                nut = json.loads(nut) if nut else {}
            stored = (nut or {}).get("values", {})
            for field, pattern in NUTRIENT_PATTERNS.items():
                m = re.search(pattern, html)
                raw_val = dec(m.group(1)) if m else None
                db_val = stored.get(field)
                if raw_val is None and db_val is None:
                    continue  # field absent on both sides
                if (
                    raw_val is None
                    or db_val is None
                    or abs(raw_val - float(db_val)) > 1e-9
                ):
                    checks.append(
                        f"nutrition.{field}: raw={raw_val} db={db_val} MISMATCH"
                    )
            # net quantity: raw HTML "Neto količina:" dd vs db
            m = re.search(r"Neto količina:\s*</dt>\s*<dd[^>]*>([^<]+)", html)
            if m and row["net_qty"] and m.group(1).strip() != row["net_qty"].strip():
                checks.append(
                    f"net_qty: raw='{m.group(1).strip()}' db='{row['net_qty']}' MISMATCH"
                )
            # ingredients presence: first 30 chars must appear in the raw HTML
            if row["ingredients"]:
                frag = re.sub(r"\s+", " ", row["ingredients"])[:30]
                if frag not in re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", html)):
                    checks.append("ingredients: not found in raw HTML MISMATCH")
            status = "PASS" if not checks else "FAIL"
            if checks:
                failures += 1
            print(f"{status} {ean} {url}")
            for c in checks:
                print(f"      {c}")
    finally:
        await conn.close()
    print(f"\n{len(sample) - failures}/{len(sample)} pages hand-check PASS")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
