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

    PYTHONPATH=. uv run --frozen python evidence/price-flags/live_demo.py <db> [--allow-live]

The target database is REQUIRED and never defaults to live (fleet rule from
incident hr#1528, issue hr#1541): pass a plain database name explicitly; the
live ``cjena`` additionally requires the explicit ``--allow-live`` opt-in.
Any guard failure exits 2 with a FATAL message BEFORE any credential
decryption or connection (mirrors ops/check_fn_resolution.sh in cjena-hr).

DSN resolution (never written to any file): env ``CJENA_RO_DSN``, else
``/etc/cjena/ro-db-password.cred`` decrypted in-memory via
``sudo -n systemd-creds`` (same pattern as tests/conftest.py). The DSN is
never printed.
"""

from __future__ import annotations

import asyncio
import os
import re
import subprocess
import sys

import asyncpg

from service.price_flags import PriceRow, Verdict, classify_akcija

CRED_FILE = "/etc/cjena/ro-db-password.cred"
SAMPLE_LIMIT = 5

# Fail-closed DB gate (issue hr#1541, incident hr#1528 fleet rule): the target
# database is REQUIRED (never defaults to live) and the live `cjena` is opt-in
# via --allow-live — the same contract as ops/check_fn_resolution.sh in
# cjena-hr. Every guard failure exits 2 before any credential decryption or
# connection.
USAGE = (
    "usage: PYTHONPATH=. uv run --frozen python "
    "evidence/price-flags/live_demo.py <db> [--allow-live]"
)
_PLAIN_DB_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


def _require_db(argv: list[str]) -> str:
    """Parse argv under the fail-closed DB gate; return the target DB name."""
    allow_live = False
    db: str | None = None
    for a in argv:
        if a == "--allow-live":
            allow_live = True
        elif a in ("-h", "--help"):
            print(USAGE)
            raise SystemExit(0)
        elif a.startswith("-"):
            print(f"FATAL: unknown option: {a}\n{USAGE}", file=sys.stderr)
            raise SystemExit(2)
        elif db is None:
            db = a
        else:
            print(f"FATAL: unexpected extra argument: {a}\n{USAGE}", file=sys.stderr)
            raise SystemExit(2)
    if db is None:
        print(
            f"FATAL: a target database is required (never defaults to live).\n{USAGE}",
            file=sys.stderr,
        )
        raise SystemExit(2)
    if not _PLAIN_DB_RE.fullmatch(db):
        # A conninfo/URI-style target can hide the real database behind a
        # libpq keyword; refuse it (fail closed) and require a plain name.
        print(
            f"FATAL: '{db}' is not a plain database name — a conninfo/URI "
            "target can hide the real database, so it is refused (fail "
            "closed). Pass a plain name such as cjena_scratchdb_1.\n"
            f"{USAGE}",
            file=sys.stderr,
        )
        raise SystemExit(2)
    if db == "cjena" and not allow_live:
        print(
            f"FATAL: '{db}' is the live database. This demo is read-only "
            "(cjena_ro, SELECT-only), but live access is opt-in per the "
            "fleet rule (incident hr#1528). Re-run with --allow-live to "
            f"opt in, or point it at a scratch/staging DB.\n{USAGE}",
            file=sys.stderr,
        )
        raise SystemExit(2)
    if allow_live and db != "cjena":
        # The opt-in applies to production only (hr#1541 contract, same rule
        # as scripts/check_accuracy.py in cjena-hr).
        print(
            f"FATAL: --allow-live applies only to the live database "
            f"'cjena' (got '{db}'); drop the flag, or re-run it with "
            f"--allow-live against 'cjena'.\n{USAGE}",
            file=sys.stderr,
        )
        raise SystemExit(2)
    return db


def resolve_ro_dsn(argv: list[str]) -> str:
    """Return a cjena_ro DSN for the gated DB, from env or the credential.

    ``argv`` must carry the explicit target database (fail-closed gate,
    hr#1541); the guard fires before the env bypass or any credential I/O.
    """
    db = _require_db(argv)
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
    return f"postgresql://cjena_ro:{password}@127.0.0.1:5432/{db}"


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


async def main(argv: list[str]) -> None:
    dsn = resolve_ro_dsn(argv)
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
    # SystemExit(2) from the DB gate propagates through asyncio.run: the
    # script fails closed before any connection (hr#1541).
    asyncio.run(main(sys.argv[1:]))
    sys.exit(0)
