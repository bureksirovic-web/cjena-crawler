"""Live verification of the cjena-crawler #45 fix — READ-ONLY on cjena.

Runs the REAL service.routers.v2._aggregate_chains against the live cjena
database (cjena_ro, SELECT-only) for:
  1. the exact bug case: EAN 3850108020601 (MLIJEKO 0,2 ZB) at stridon;
  2. a blast-radius count: for every chain_product whose unit column is
     piece-family and whose quantity ends in a base-unit token, what does
     the router now publish for that (product, chain) row?

Usage: uv run python evidence/unit-headline-45/verify_live.py
"""

from __future__ import annotations

import asyncio
import datetime as dt
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))

import asyncpg  # noqa: E402

from service.routers.v2 import (  # noqa: E402
    _EFF,
    _LATEST_PRICES_SQL,
    _aggregate_chains,
    parse_base_unit,
)
from service.pack_size import _UNIT_ALIASES  # noqa: E402

_LATEST_SQL = _LATEST_PRICES_SQL.format(eff=_EFF.format(a="p"))
# Candidate quantity tokens: every token service.pack_size maps to a family
# (the #45 rule reads the family from ANY known token, not only base units).
_QTY_TOKENS = "|".join(sorted(_UNIT_ALIASES))


def ro_dsn(db: str = "cjena") -> str:
    pw = subprocess.run(
        ["sudo", "-n", "systemd-creds", "decrypt", "/etc/cjena/ro-db-password.cred"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    return f"postgresql://cjena_ro:{pw}@127.0.0.1:5432/{db}"


async def main() -> None:
    conn = await asyncpg.connect(ro_dsn())
    try:
        chains = {
            r["id"]: r["code"]
            for r in await conn.fetch("SELECT id, code FROM public.chains")
        }
        code_to_chain_id = {c: i for i, c in chains.items()}

        # ---- 1. the exact bug case --------------------------------------
        ean = "3850108020601"
        prod = await conn.fetchrow(
            "SELECT id, ean, brand, name, quantity, unit FROM public.products "
            "WHERE ean = $1",
            ean,
        )
        cps = [
            dict(r)
            for r in await conn.fetch(
                "SELECT id, chain_id, product_id, code, name, brand, category, "
                "unit, quantity FROM public.chain_products WHERE product_id = ANY($1::int[])",
                [prod["id"]],
            )
        ]
        latest = [
            dict(r)
            for r in await conn.fetch(
                _LATEST_SQL, [cp["id"] for cp in cps], dt.date.today(), None, False
            )
        ]
        grouped = _aggregate_chains(cps, latest, chains, None)
        print(f"== bug case: EAN {ean} (MLIJEKO 0,2 ZB) ==")
        for code in sorted(grouped):
            for row in grouped[code]:
                print(
                    f"  chain={code:<12} unit={row['unit']!r:<6} "
                    f"raw_unit={row['raw_unit']!r:<6} quantity={row['quantity']!r:<8} "
                    f"unit_price_min={row['unit_price_min']}"
                )

        # ---- 2. blast radius over candidate chain rows ------------------
        cand = await conn.fetch(
            f"""
            SELECT DISTINCT cp.product_id, cp.chain_id
            FROM public.chain_products cp
            WHERE cp.unit ILIKE ANY (ARRAY['kom%','ko','kos','komad%','bez','pcs','par','jed%','prs'])
              AND lower(cp.quantity) ~ '^[0-9]+([.,][0-9]+)? ?({_QTY_TOKENS}) ?$'
            """
        )
        print(f"\n== blast radius: {len(cand)} candidate (product, chain) rows ==")
        relabeled = kept = 0
        by_chain: dict[str, list[int]] = {}
        samples: list[str] = []
        B = 400
        for i in range(0, len(cand), B):
            batch = cand[i : i + B]
            pids = sorted({r["product_id"] for r in batch})
            cp_rows = [
                dict(r)
                for r in await conn.fetch(
                    "SELECT id, chain_id, product_id, code, name, brand, category, "
                    "unit, quantity FROM public.chain_products "
                    "WHERE product_id = ANY($1::int[])",
                    pids,
                )
            ]
            latest_rows = [
                dict(r)
                for r in await conn.fetch(
                    _LATEST_SQL,
                    [cp["id"] for cp in cp_rows],
                    dt.date.today(),
                    None,
                    False,
                )
            ]
            cp_pid = {cp["id"]: cp["product_id"] for cp in cp_rows}
            rows_by_pid: dict[int, list] = {}
            for r in latest_rows:
                pid = cp_pid.get(r["chain_product_id"])
                if pid is not None:
                    rows_by_pid.setdefault(pid, []).append(r)
            for pid in pids:
                prod_cps = [cp for cp in cp_rows if cp["product_id"] == pid]
                grouped = _aggregate_chains(
                    prod_cps, rows_by_pid.get(pid, []), chains, None
                )
                for code, rows in grouped.items():
                    # is this (product, chain) pair a candidate?
                    if not any(
                        r["product_id"] == pid
                        and r["chain_id"] == code_to_chain_id.get(code)
                        for r in batch
                    ):
                        continue
                    chain_cps = [
                        cp for cp in prod_cps if chains.get(cp["chain_id"]) == code
                    ]
                    if not chain_cps:
                        continue
                    head = max(chain_cps, key=lambda c: len(c["name"] or ""))
                    base_unit, _, _ = parse_base_unit(head["unit"], name=head["name"])
                    published = base_unit or head["unit"]
                    for row in rows:
                        slot = by_chain.setdefault(code, [0, 0])
                        if row["unit"] != published:
                            relabeled += 1
                            slot[0] += 1
                            if len(samples) < 15:
                                samples.append(
                                    f"  RELABELED chain={code} unit {published!r}->"
                                    f"{row['unit']!r} qty={head['quantity']!r} "
                                    f"up_min={row['unit_price_min']} "
                                    f"name={(head['name'] or '')[:44]!r}"
                                )
                        else:
                            kept += 1
                            slot[1] += 1
        print(f"  relabeled rows: {relabeled}")
        print(f"  kept rows:      {kept}")
        print("  per chain (relabeled, kept):")
        for code in sorted(by_chain):
            r, k = by_chain[code]
            print(f"    {code:<14} relabeled={r:<6} kept={k}")
        print("  sample relabeled rows:")
        for s in samples:
            print(s)
    finally:
        await conn.close()


if __name__ == "__main__":
    asyncio.run(main())
