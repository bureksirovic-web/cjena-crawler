#!/usr/bin/env python3
"""SWEEP (read-only, live cjena as cjena_ro): does the CURRENT code still
publish contradictory unit/size/unit-price for ANY grocery pack row, or was
#482 (92b3c0e) the complete root-cause fix for cjena-hr#598?

Sample: chain_products whose NAME carries a pack-size token (g/gr/gram/ml/l
with a number), capped, grouped per product, run through the real
_aggregate_chains. Flags:
  A  unit=='kom' while unit_price_min != min_price  (€/kom mislabel)
  B  unit in (kg, L) and base_quantity > 100        (sub-scale gram/ml leak)
  C  unit=='kom' and base_quantity is None but unit_price_min exists
"""

import asyncio
import datetime as dt
import re
import sys

sys.path.insert(0, ".")

import asyncpg

PACK_TOKEN = re.compile(
    r"(?<!\d)(\d+[.,]?\d*\s?(g|gr|grams?\b|kg|ml|l)\b)", re.IGNORECASE
)


async def main():
    pw = open("/tmp/.cjena_ro_pw").read().strip()
    dsn = f"postgresql://cjena_ro:{pw}@127.0.0.1:5432/cjena"
    conn = await asyncpg.connect(dsn)
    try:
        # Sample: name carries a pack token; cap the sample for the sweep.
        cps = [
            dict(r)
            for r in await conn.fetch(
                """SELECT id, chain_id, product_id, code, name, brand, category,
                          quantity, unit
                   FROM chain_products
                   WHERE name ~ '(^|[^0-9a-z])[0-9]+[.,]?[0-9]*[[:space:]]*(g|gr|gram|kg|ml|l)([^a-z]|$)'
                   ORDER BY id
                   LIMIT 4000"""
            )
        ]
        print(f"sampled {len(cps)} chain_products with pack tokens in name")
        from service.routers.v2 import _EFF, _LATEST_PRICES_SQL

        latest = [
            dict(r)
            for r in await conn.fetch(
                _LATEST_PRICES_SQL.format(eff=_EFF.format(a="p")),
                [c["id"] for c in cps],
                dt.date(2026, 12, 8),
                None,
                False,
            )
        ]
        print(f"fetched {len(latest)} latest-price rows")
        codes = {
            r["id"]: r["code"] for r in await conn.fetch("SELECT id, code FROM chains")
        }
    finally:
        await conn.close()

    from service.routers.v2 import _aggregate_chains

    by_product: dict[int, list[dict]] = {}
    for cp in cps:
        if cp["product_id"] is not None:
            by_product.setdefault(cp["product_id"], []).append(cp)

    latest_by_cp: dict[int, list[dict]] = {}
    for row in latest:
        latest_by_cp.setdefault(row["chain_product_id"], []).append(row)

    flags = {"A": [], "B": [], "C": []}
    checked = 0
    for pid, group in by_product.items():
        rows = [r for c in group for r in latest_by_cp.get(c["id"], [])]
        if not rows:
            continue
        grouped = _aggregate_chains(group, rows, codes)
        for code, out_rows in grouped.items():
            for row in out_rows:
                checked += 1
                u = row.get("unit")
                mp = row.get("min_price")
                upm = row.get("unit_price_min")
                bq = row.get("base_quantity")
                if (
                    u == "kom"
                    and mp is not None
                    and upm is not None
                    and abs(upm - mp) > 1e-9
                ):
                    flags["A"].append((code, row["name"], mp, upm, bq))
                if u in ("kg", "L") and bq is not None and bq > 100:
                    flags["B"].append((code, row["name"], u, bq, mp, upm))
                if u == "kom" and bq is None and upm is not None:
                    flags["C"].append((code, row["name"], mp, upm))

    print(f"checked {checked} aggregated chain rows across {len(by_product)} products")
    for k, label in (
        ("A", "€/kom mislabel (unit_price_min != min_price under unit=kom)"),
        ("B", "sub-scale base_quantity under kg/l label"),
        ("C", "unit=kom, no base_quantity, but unit_price_min present"),
    ):
        hits = flags[k]
        print(f"\n[{k}] {label}: {len(hits)} rows")
        for h in hits[:12]:
            print("   ", h)


asyncio.run(main())
