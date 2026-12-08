#!/usr/bin/env python3
"""STEP 4 verification for issue #177 lane 2: geocode real Croatian store
addresses against the LIVE self-hosted Nominatim on 127.0.0.1:8220 and
confirm every result lands inside the Croatia bbox (lat 42.4-46.6,
lon 13.4-19.5).

Addresses are real store rows read from the staging DB (cjena_ro, read-only)
on 2026-12-08 — chains 4/5/6 among the stores missing lat/lon.

Usage (service must be up; see docs/geocoder-177.md runbook):
    .venv/bin/python evidence/geocoder-177/verify_live.py
Writes evidence/geocoder-177/verification.json + verification.md.
"""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from crawler.store.geocoder_client import (  # noqa: E402
    CROATIA_LAT_MAX,
    CROATIA_LAT_MIN,
    CROATIA_LON_MAX,
    CROATIA_LON_MIN,
    GeocoderClient,
)

EVIDENCE = Path(__file__).resolve().parent

# Real store addresses from cjena_ro (stores.lat IS NULL), 2026-12-08.
# Queried as (address, city) — the shape lane 3 will use (city hint makes
# the client reject wrong-town street matches).
SAMPLES = [
    ("4", "Bartola Kašića 70", "Osijek"),
    ("4", "Eugen Kumičića 51", "Slavonski Brod"),
    ("4", "Kralja Zvonimira 128 A", "Vinkovci"),
    ("5", "Ulica Franje Glada 13", "Prelog"),
    ("5", "Ulica Benkovačke Bojne 1A", "Benkovac"),
    ("6", "Frana Galovica 11A", "Krapina"),
    ("6", "Augusta Senoe 12", "Varaždin"),
    ("6", "Alojzija Stepinca 8B", "Zaprešić"),
    ("6", "P.Preradovića 35", "Đakovo"),
    ("6", "Sime Kurelica 28", "Pazin"),
]


def main() -> int:
    client = GeocoderClient()
    rows = []
    md_rows: list[str] = []
    ok = 0
    for chain, address, city in SAMPLES:
        # Realistic lane-3 call: the store's full address (street + city) as
        # the query, with the city column also passed as a safety-net hint so
        # a wrong-town street match is rejected honestly.
        result = client.geocode(f"{address}, {city}", city=city)
        inside = (
            result is not None
            and CROATIA_LAT_MIN <= result.lat <= CROATIA_LAT_MAX
            and CROATIA_LON_MIN <= result.lon <= CROATIA_LON_MAX
        )
        rows.append(
            {
                "chain_id": chain,
                "address": address,
                "city": city,
                "result": None
                if result is None
                else {
                    "lat": result.lat,
                    "lon": result.lon,
                    "quality": result.quality,
                    "display_name": result.display_name,
                },
                "in_croatia_bbox": inside,
            }
        )
        ok += int(inside)
        # Build the markdown row here, where `result`'s type is narrowed.
        if result is None:
            md_rows.append(f"| {chain} | {address}, {city} | — | — | — | MISS |")
        else:
            md_rows.append(
                f"| {chain} | {address}, {city} | {result.lat:.5f} | "
                f"{result.lon:.5f} | {result.quality} | "
                f"{'yes' if inside else 'NO'} |"
            )
        print(f"{'OK ' if inside else 'MISS'} [{chain}] {address}, {city} -> {result}")
    client.close()

    summary = {
        "timestamp_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "service": "http://127.0.0.1:8220 (self-hosted Nominatim 5.3.3)",
        "croatia_bbox": [
            CROATIA_LAT_MIN,
            CROATIA_LON_MIN,
            CROATIA_LAT_MAX,
            CROATIA_LON_MAX,
        ],
        "total": len(SAMPLES),
        "inside_bbox": ok,
        "missed": len(SAMPLES) - ok,
        "rows": rows,
    }
    (EVIDENCE / "verification.json").write_text(
        json.dumps(summary, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    md = [
        "# Geocoder verification (issue #177 lane 2)",
        "",
        f"- timestamp (UTC): {summary['timestamp_utc']}",
        f"- service: {summary['service']}",
        f"- Croatia bbox: lat {CROATIA_LAT_MIN}-{CROATIA_LAT_MAX}, "
        f"lon {CROATIA_LON_MIN}-{CROATIA_LON_MAX}",
        f"- **{ok}/{len(SAMPLES)} addresses geocoded inside the bbox**",
        "",
        "| chain | address, city | lat | lon | quality | in bbox |",
        "|---|---|---|---|---|---|",
        *md_rows,
    ]
    (EVIDENCE / "verification.md").write_text("\n".join(md) + "\n", encoding="utf-8")
    print(f"\n{ok}/{len(SAMPLES)} inside Croatia bbox")
    # Sanity gate: every geocoded result must be inside the bbox. A MISS is
    # an honest "town fallback applies" answer, not a failure — but a hit
    # outside the bbox would be a real defect.
    all_hits_sane = all(r["in_croatia_bbox"] for r in rows if r["result"] is not None)
    return 0 if all_hits_sane else 1


if __name__ == "__main__":
    raise SystemExit(main())
