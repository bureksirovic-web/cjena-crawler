#!/usr/bin/env python3
"""DIAGNOSTIC (read-only): run the CURRENT code's _aggregate_chains against
the real production rows named in cjena-hr#598, to see what the data layer
publishes TODAY for the issue's examples.

Reads live cjena as cjena_ro (SELECT only — never writes). No scratch DB
needed: _aggregate_chains is a pure function of (cps, latest_rows, codes).
"""

import asyncio
import datetime as dt
import sys

sys.path.insert(0, ".")

import asyncpg

# The chain_products rows named in cjena-hr#598 (issue examples).
CP_IDS = [
    161172,  # bure    TOAST 500 g KLARA            (q=NULL, unit=KOM)
    934545,  # roto    TOAST 500g KLARA (8)         (q=0,5, unit=KOM)
    180787,  # metro   500G KLARA TOAST CLASSIC     (q=4000 G, unit=KG)
    190068,  # metro   500G KLARA TOAST CLASSIC     (q=500 G, unit=KG)
    4727,    # boso    DETER OPAL 375 ml METEOR     (q=375 ML, unit=KOM)
    172542,  # chain11 250G GLORIA MLJEVENA KAVA    (q=250 G, unit=KG)
    654868,  # chain29 FIT KRUH 420g                (q=0,42 kg, unit=KOMAD)
    605802,  # chain28 TOAST 500 g KLARA A51027     (q=500 G, unit=kom)
]


async def main():
    pw = open("/tmp/.cjena_ro_pw").read().strip()
    dsn = f"postgresql://cjena_ro:{pw}@127.0.0.1:5432/cjena"
    conn = await asyncpg.connect(dsn)
    try:
        cps = [
            dict(r)
            for r in await conn.fetch(
                """SELECT id, chain_id, product_id, code, name, brand, category,
                          quantity, unit
                   FROM chain_products WHERE id = ANY($1::int[])""",
                CP_IDS,
            )
        ]
        # latest prices, same SQL shape as service.routers.v2._LATEST_PRICES_SQL
        from service.routers.v2 import _EFF

        latest = [
            dict(r)
            for r in await conn.fetch(
                """SELECT latest.chain_product_id, latest.store_id,
                          latest.price_date, latest.eff_price,
                          latest.regular_price, latest.special_price,
                          latest.unit_price, latest.anchor_price,
                          latest.anchor_price_date
                   FROM (
                       SELECT DISTINCT ON (p.chain_product_id, p.store_id)
                              p.chain_product_id, p.store_id, p.price_date,
                              p.available,
                              {eff} AS eff_price,
                              p.regular_price, p.special_price, p.unit_price,
                              p.anchor_price, p.anchor_price_date
                       FROM public.prices p
                       WHERE p.chain_product_id = ANY($1::int[])
                         AND p.price_date <= $2::date
                       ORDER BY p.chain_product_id, p.store_id, p.price_date DESC
                   ) latest
                   WHERE latest.available IS DISTINCT FROM FALSE""".format(
                    eff=_EFF.format(a="p")
                ),
                CP_IDS,
                dt.date(2026, 12, 8),
            )
        ]
        codes = {
            r["id"]: r["code"]
            for r in await conn.fetch("SELECT id, code FROM chains")
        }
    finally:
        await conn.close()

    from service.routers.v2 import _aggregate_chains

    # group by product like the search endpoint does
    by_product: dict[int, list[dict]] = {}
    for cp in cps:
        if cp["product_id"] is None:
            continue
        by_product.setdefault(cp["product_id"], []).append(cp)

    print(
        f"{'chain':12} {'name':42} {'unit':5} {'qty':10} "
        f"{'base_qty':9} {'min_px':8} {'up_min':8} verdict"
    )
    for pid, group in sorted(by_product.items()):
        rows = [r for r in latest if r["chain_product_id"] in {c["id"] for c in group}]
        grouped = _aggregate_chains(group, rows, codes)
        for code, out_rows in grouped.items():
            for row in out_rows:
                upm = row.get("unit_price_min")
                mp = row.get("min_price")
                bq = row.get("base_quantity")
                u = row.get("unit")
                # verdict: does the published label agree with the numbers?
                bad = []
                if upm is not None and mp:
                    if u == "kom":
                        bad.append("€/kom but price/size is per kg or l")
                    elif u == "kg" and bq is not None and bq > 100:
                        bad.append("kg label but base_quantity in grams")
                    elif u == "L" and bq is not None and bq > 100:
                        bad.append("L label but base_quantity in ml")
                print(
                    f"{code:12} {row['name'][:42]:42} {str(u):5} "
                    f"{str(row.get('quantity')):10} {str(bq):9} "
                    f"{str(mp):8} {str(upm):8} {'; '.join(bad) or 'ok'}"
                )


asyncio.run(main())