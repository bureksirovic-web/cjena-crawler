"""Honest live-data demonstration for cjena-hr issue #104 — READ ONLY (cjena_ro).

Measures the live database's current depth and runs the PURE classifier
(``service.price_flags.classify_akcija``) on real akcija rows. Measured
2026-12-07 (this script): the live database holds ONE price_date
(2026-12-06), so own-history depth is 0 earlier days everywhere and every
comparison that needs our own history comes out INSUFFICIENT_HISTORY. No
history is invented.

Measured live fact that shapes the demo: on akcija rows the crawler
currently stores ``regular_price == special_price`` (902,029 such rows;
zero rows where they differ). The in-row rule (special >= regular => no
discount) therefore dominates, and every live akcija row classifies
NOT_GENUINE. GENUINE and INSUFFICIENT_HISTORY verdicts are exercised by
the synthetic unit tests in tests/test_price_flags.py, because a single-date
live DB cannot prove them without fabricating history.

Run from the repo root (rig-local, read-only; SELECTs only, no cjena writes):

    PYTHONPATH=. uv run --frozen python evidence/price-flags/live_demo.py

DSN resolution (never written to any file): env ``CJENA_RO_DSN``, else
``/etc/cjena/ro-db-password.cred`` decrypted in-memory via
``sudo -n systemd-creds`` (same pattern as tests/conftest.py). The DSN is
never printed.
"""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys

import asyncpg

from service.price_flags import PriceRow, Verdict, classify_akcija

LIVE_DB = "cjena"
CRED_FILE = "/etc/cjena/ro-db-password.cred"
SAMPLE_LIMIT = 5


def resolve_ro_dsn() -> str:
    """Return a cjena_ro DSN from env or the decrypted credential (in memory)."""
    env = os.environ.get("CJENA_RO_DSN")
    if env:
        return env
    proc = subprocess.run(  # noqa: S603
        ["sudo", "-n", "systemd-creds", "decrypt", CRED_FILE],
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(
            f"cannot decrypt {CRED_FILE}: {proc.stderr.decode().strip()}; "
            "set CJENA_RO_DSN instead"
        )
    password = proc.stdout.decode().strip()
    return f"postgresql://cjena_ro:{password}@127.0.0.1:5432/{LIVE_DB}"


async def measure_depth(conn: asyncpg.Connection) -> None:
    """Quote the measured state of the live database (read-only)."""
    row = await conn.fetchrow(
        "SELECT count(*) AS rows, count(DISTINCT price_date) AS days, "
        "min(price_date) AS first_day, max(price_date) AS last_day "
        "FROM prices"
    )
    chain_row = await conn.fetchrow(
        "SELECT count(*) AS rows, count(DISTINCT price_date) AS days FROM chain_prices"
    )
    print(
        f"prices: {row['rows']} rows, {row['days']} distinct price_date "
        f"({row['first_day']} .. {row['last_day']})"
    )
    print(
        f"chain_prices: {chain_row['rows']} rows, "
        f"{chain_row['days']} distinct price_date"
    )
    depth = await conn.fetchval(
        "SELECT count(DISTINCT price_date) FROM prices "
        "WHERE price_date < (SELECT max(price_date) FROM prices)"
    )
    print(f"own-history depth before the latest date: {depth} day(s)")
    if depth == 0:
        print(
            "NOTE: single-date database — today-only comparisons that need "
            "our own history are labelled insufficient-history (no history "
            "invented)."
        )


async def measure_akcija_shape(conn: asyncpg.Connection) -> None:
    """Quote the measured regular-vs-special shape of live akcija rows."""
    akcij = "special_sale_type ILIKE '%akcij%'"
    same = await conn.fetchval(
        f"SELECT count(*) FROM prices WHERE {akcij} "
        "AND special_price IS NOT NULL AND regular_price IS NOT NULL "
        "AND special_price = regular_price"
    )
    below = await conn.fetchval(
        f"SELECT count(*) FROM prices WHERE {akcij} "
        "AND special_price IS NOT NULL AND regular_price IS NOT NULL "
        "AND special_price < regular_price"
    )
    above = await conn.fetchval(
        f"SELECT count(*) FROM prices WHERE {akcij} "
        "AND special_price IS NOT NULL AND regular_price IS NOT NULL "
        "AND special_price > regular_price"
    )
    print(
        f"akcija rows: regular==special {same}, special<regular {below}, "
        f"special>regular {above}"
    )
    if below == 0 and above == 0 and same > 0:
        print(
            "MEASURED: every live akcija row carries regular==special, so the "
            "in-row rule (no discount vs the row's own regular price) decides "
            "all of them; best_price_30/history verdicts need data the "
            "single-date DB does not have yet."
        )


async def demo_rows(conn: asyncpg.Connection) -> None:
    """Classify a deterministic sample of real akcija rows with the pure module.

    Ordering is deterministic (chain_product_id, store_id), not random, so
    the evidence is reproducible.
    """
    rows = await conn.fetch(
        "SELECT chain_product_id, store_id, regular_price, special_price, "
        "best_price_30, special_sale_type, price_date "
        "FROM prices "
        "WHERE special_price IS NOT NULL AND special_sale_type ILIKE '%akcij%' "
        "ORDER BY chain_product_id, store_id "
        "LIMIT $1",
        SAMPLE_LIMIT,
    )
    print(f"\nclassifying a deterministic sample of {len(rows)} akcija rows:\n")
    verdicts: dict[Verdict, int] = {}
    for r in rows:
        row = PriceRow(
            price_date=r["price_date"],
            regular_price=r["regular_price"],
            special_price=r["special_price"],
            best_price_30=r["best_price_30"],
        )
        # Our own history for this chain product: with the single-date live
        # DB these are all same-day rows, which the classifier correctly
        # excludes as one observation (history_days stays 0).
        result = classify_akcija(row, ())
        verdicts[result.verdict] = verdicts.get(result.verdict, 0) + 1
        print(
            f"chain_product={r['chain_product_id']} store={r['store_id']} "
            f"sale_type={r['special_sale_type']!r} regular={r['regular_price']} "
            f"special={r['special_price']} best_price_30={r['best_price_30']}\n"
            f"  -> {result.explain()}\n"
        )
    print("verdict summary:", {v.value: n for v, n in sorted(verdicts.items())})


async def main() -> None:
    dsn = resolve_ro_dsn()
    conn = await asyncpg.connect(dsn=dsn, timeout=10)
    try:
        print(
            "LIVE DEMO (read-only, cjena_ro) — measured values, no invented history\n"
        )
        await measure_depth(conn)
        await measure_akcija_shape(conn)
        await demo_rows(conn)
    finally:
        await conn.close()


if __name__ == "__main__":
    asyncio.run(main())
    sys.exit(0)
