#!/usr/bin/env python3
"""Backfill ``cjena.fold_runs`` freshness rows for chains loaded before the
issue #129 fix (S2, bureksirovic-web/cjena-hr).

WHY
    GET /v2/freshness/ (service/routers/v2.py, Demand 6) answers "what is
    the newest price date I can trust for this chain?" exclusively from
    ``cjena.fold_runs`` rows with ``verdict='folded'``. The coverage/f11
    overnight loads ran ``service.db.import`` (via ops/run-import.sh), which
    committed prices to ``public.prices`` but never wrote a ``fold_runs``
    row — so 33 of 36 chains reported ``latest_price_date: null`` and the
    UI could not show "podaci od DD.MM." for them (measured 2026-12-07;
    evidence/freshness-129/report.md). The import path is fixed
    (``record_freshness`` in service/db/import.py); this script heals the
    rows already missed.

WHAT IT WRITES
    One ``cjena.fold_runs`` row per chain for its newest price date (or for
    ``--date`` if given), with ``verdict='folded'``, the real
    ``prices_in``/``n_stores`` counts for that (chain, date), and the
    documented ungated gate label from ``service.db.import``
    (FRESHNESS_GATE_LABEL — contains the "A1 NOT enforced" token that
    service/routers/v2.py matches to report ``gate_verified: false``). The
    date is real (the prices are in ``public.prices`` and served from
    there); the trust marker is honest until the ETL folds the day with the
    real publication gate, whose own upsert replaces this row.

GUARDS (same semantics as service.db.import.record_freshness)
    * Existing rows the gate validated are NEVER touched: gated 'folded'
      rows (gate_reason NULL or prose without the ungated token),
      'blocked' and 'aborted_close_ratio' rows stand.
    * An existing ungated 'folded' row is refreshed in place (counts), and
      an existing ungated 'no_data' row is upgraded to 'folded' — never
      the other way round.
    * Chains with no price rows at all are skipped (nothing to date).

DSN (REQUIRED — the script refuses to run without it)
    Set CJENA_BACKFILL_DSN to a PostgreSQL DSN. --apply WRITES, so the DSN
    must be a read-write role (cjena_rw). A dry run (the default) only
    reads, so a cjena_ro DSN is fine there. On the rig the rw password is
    decrypted like ops/run-import.sh does::

        sudo systemd-creds decrypt /etc/cjena/importer-db-password.cred
        CJENA_BACKFILL_DSN="postgresql://cjena_rw:${PW}@127.0.0.1:5432/cjena"

USAGE
    Dry run (default — writes nothing, prints the plan)::

        CJENA_BACKFILL_DSN=... uv run python scripts/backfill_freshness.py
        CJENA_BACKFILL_DSN=... uv run python scripts/backfill_freshness.py --date 2026-12-06

    Apply (single transaction; all-or-nothing)::

        CJENA_BACKFILL_DSN=... uv run python scripts/backfill_freshness.py --apply

EXIT CODES
    0  plan complete (dry run) or rows written (apply); an empty plan is 0.
    1  misconfiguration: missing DSN, cjena_ro DSN with --apply, missing
       cjena.fold_runs table, or insufficient INSERT/UPDATE privileges.
"""

import argparse
import asyncio
import importlib
import logging
import os
import sys
from datetime import date, datetime
from pathlib import Path

import asyncpg

# Make the repo root importable when the script is run directly
# (``uv run python scripts/backfill_freshness.py`` puts scripts/ on sys.path,
# not the repo root).
_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

# Single source of truth for the ungated gate label: the importer and this
# script must write the SAME token service/routers/v2.py matches on.
# ("import" is a keyword, so the module needs importlib — same pattern as
# tests/service/db/test_import.py.)
_importer = importlib.import_module("service.db.import")
FRESHNESS_GATE_LABEL = _importer.FRESHNESS_GATE_LABEL
UNGATED_TOKEN = _importer.UNGATED_TOKEN

logger = logging.getLogger("backfill_freshness")

#: Step 1: newest price date per chain. One grouped scan (measured ~10.6 s
#: against the 45.7M-row live prices table, inside the 30 s server-side
#: statement_timeout). A per-chain LATERAL version timed out: it ran 36
#: separate scans.
PLAN_SQL = """
SELECT cp.chain_id AS chain_id,
       max(p.price_date) AS price_date
FROM public.prices p
JOIN public.chain_products cp ON cp.id = p.chain_product_id
GROUP BY cp.chain_id
"""

#: --date variant: only chains that have prices on the given date. Uses the
#: idx_prices_price_date_chain_product index — fast.
PLAN_DATE_SQL = """
SELECT cp.chain_id AS chain_id,
       $1::date AS price_date
FROM public.prices p
JOIN public.chain_products cp ON cp.id = p.chain_product_id
WHERE p.price_date = $1::date
GROUP BY cp.chain_id
"""

#: Step 2: real prices_in/n_stores per chain for the dates found in step 1.
#: Filtered by date via idx_prices_price_date_chain_product; grouped by
#: chain. One scan over the rows of the few dates involved.
COUNTS_SQL = """
SELECT cp.chain_id AS chain_id,
       p.price_date AS price_date,
       count(*) AS n_prices,
       count(DISTINCT p.store_id) AS n_stores
FROM public.prices p
JOIN public.chain_products cp ON cp.id = p.chain_product_id
WHERE p.price_date = ANY($1::date[])
GROUP BY cp.chain_id, p.price_date
"""

EXISTING_SQL = """
SELECT chain_id, price_date, verdict, gate_reason
FROM cjena.fold_runs
"""

PRIVILEGE_SQL = """
SELECT has_table_privilege(current_user, 'cjena.fold_runs', 'INSERT')
       AS can_insert,
       has_table_privilege(current_user, 'cjena.fold_runs', 'UPDATE')
       AS can_update
"""

UPSERT_SQL = """
INSERT INTO cjena.fold_runs (chain_id, price_date, folded_at, verdict,
                             gate_reason, prices_in, n_stores)
VALUES ($1, $2, now(), 'folded', $3, $4, $5)
ON CONFLICT (chain_id, price_date) DO UPDATE SET
    folded_at   = EXCLUDED.folded_at,
    verdict     = EXCLUDED.verdict,
    gate_reason = EXCLUDED.gate_reason,
    prices_in   = EXCLUDED.prices_in,
    n_stores    = EXCLUDED.n_stores
WHERE cjena.fold_runs.gate_reason LIKE '%A1 NOT enforced%'
  AND (EXCLUDED.verdict = 'folded'
       OR cjena.fold_runs.verdict <> 'folded')
"""


def _dsn_username(dsn: str) -> str:
    """Extract the role name from a DSN (``postgresql://user:pw@host/db``)."""
    try:
        rest = dsn.split("://", 1)[1]
        return rest.split("@", 1)[0].rsplit(":", 1)[0]
    except IndexError:
        return ""


def _replaceable(existing_verdict: str, existing_gate_reason: str | None) -> bool:
    """May the backfill row replace an existing fold_runs row?

    Mirrors service.db.import._freshness_row_replaceable for the incoming
    verdict 'folded' (the backfill only ever writes 'folded': it dates
    dates that HAVE prices). Gated rows stand; ungated rows are refreshed.
    """
    if existing_gate_reason is None or UNGATED_TOKEN not in existing_gate_reason:
        return False
    return True  # incoming is always 'folded', so no downgrade is possible


async def build_plan(conn, target_date: date | None) -> list[dict]:
    """Read-only plan: what would be written, and why not otherwise.

    Two indexed queries instead of one per-chain LATERAL (which timed out
    on the live 45.7M-row table): step 1 finds each chain's newest price
    date (or filters to --date), step 2 counts prices/stores for exactly
    those (chain, date) pairs.
    """
    if target_date is None:
        dated = await conn.fetch(PLAN_SQL)
    else:
        dated = await conn.fetch(PLAN_DATE_SQL, target_date)

    dates = sorted({r["price_date"] for r in dated})
    counts = {
        (r["chain_id"], r["price_date"]): r for r in await conn.fetch(COUNTS_SQL, dates)
    }
    chains = {
        r["id"]: r["code"]
        for r in await conn.fetch("SELECT id, code FROM public.chains")
    }
    existing = {
        (r["chain_id"], r["price_date"]): r for r in await conn.fetch(EXISTING_SQL)
    }

    plan = []
    for r in dated:
        key = (r["chain_id"], r["price_date"])
        c = counts.get(key)
        if c is None:  # pragma: no cover — step 2 covers step 1's dates
            continue
        ex = existing.get(key)
        if ex is None:
            action = "INSERT"
        elif _replaceable(ex["verdict"], ex["gate_reason"]):
            action = "REFRESH"
        else:
            action = f"SKIP (existing {ex['verdict']!r} is a gate verdict)"
        plan.append(
            {
                "chain_id": r["chain_id"],
                "chain_code": chains.get(r["chain_id"], str(r["chain_id"])),
                "price_date": r["price_date"],
                "prices_in": c["n_prices"],
                "n_stores": c["n_stores"],
                "action": action,
            }
        )
    plan.sort(key=lambda p: p["chain_code"])
    return plan


def _print_plan(plan: list[dict], apply: bool) -> None:
    writes = [p for p in plan if p["action"] in ("INSERT", "REFRESH")]
    print(f"{'chain':<20} {'date':<12} {'prices_in':>10} {'stores':>7}  action")
    for p in plan:
        print(
            f"{p['chain_code']:<20} {p['price_date']:%Y-%m-%d}  "
            f"{p['prices_in']:>10} {p['n_stores']:>7}  {p['action']}"
        )
    print()
    if apply:
        print(f"APPLY: writing {len(writes)} row(s) in one transaction.")
    else:
        print(
            f"DRY RUN: {len(writes)} row(s) would be written "
            f"({len(plan) - len(writes)} skipped). Re-run with --apply to write."
        )


async def run(dsn: str, apply: bool, target_date: date | None) -> int:
    conn = await asyncpg.connect(dsn)
    try:
        # The cjena schema may be absent on a fresh database; say so plainly
        # instead of raising a bare UndefinedTableError.
        schema_ok = await conn.fetchval("SELECT to_regnamespace('cjena') IS NOT NULL")
        if not schema_ok:
            logger.error(
                "schema 'cjena' does not exist on this database — nothing to "
                "backfill; run the ETL schema setup (cjena_etl/spans.sql) first"
            )
            return 1

        if apply:
            priv = await conn.fetchrow(PRIVILEGE_SQL)
            if not (priv["can_insert"] and priv["can_update"]):
                logger.error(
                    "role %r lacks INSERT (%s) or UPDATE (%s) on "
                    "cjena.fold_runs — the backfill needs a read-write DSN "
                    "(cjena_rw), not the SELECT-only cjena_ro",
                    _dsn_username(dsn),
                    priv["can_insert"],
                    priv["can_update"],
                )
                return 1

        plan = await build_plan(conn, target_date)
        _print_plan(plan, apply)

        if not apply:
            return 0

        writes = [p for p in plan if p["action"] in ("INSERT", "REFRESH")]
        if not writes:
            print("Nothing to write — every chain already has a gate row.")
            return 0

        async with conn.transaction():
            for p in writes:
                await conn.execute(
                    UPSERT_SQL,
                    p["chain_id"],
                    p["price_date"],
                    FRESHNESS_GATE_LABEL,
                    p["prices_in"],
                    p["n_stores"],
                )
        print(f"Wrote {len(writes)} freshness row(s).")
        return 0
    finally:
        await conn.close()


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawTextHelpFormatter,
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="write the rows (default: dry run — reads only, writes nothing)",
    )
    parser.add_argument(
        "--date",
        type=str,
        default=None,
        metavar="YYYY-MM-DD",
        help="restrict to chains that have prices on this date (issue #129 "
        "asked for a 2026-12-06 backfill); default: each chain's newest date",
    )
    parser.add_argument(
        "-d",
        "--debug",
        action="store_true",
        help="enable debug logging",
    )
    args = parser.parse_args()

    logging.basicConfig(
        level=logging.DEBUG if args.debug else logging.INFO,
        format="%(asctime)s:%(name)s:%(levelname)s:%(message)s",
    )

    dsn = os.environ.get("CJENA_BACKFILL_DSN", "")
    if not dsn:
        logger.error(
            "CJENA_BACKFILL_DSN is not set. The backfill needs a DSN: a "
            "dry run accepts the SELECT-only cjena_ro DSN, --apply requires "
            "the read-write cjena_rw DSN (see the script docstring for the "
            "rig credential pattern)."
        )
        return 1

    if args.apply and _dsn_username(dsn) == "cjena_ro":
        logger.error(
            "CJENA_BACKFILL_DSN names the SELECT-only role 'cjena_ro' but "
            "--apply writes: use the cjena_rw DSN (or drop --apply for a "
            "dry run)."
        )
        return 1

    target_date = None
    if args.date:
        try:
            target_date = datetime.strptime(args.date, "%Y-%m-%d").date()
        except ValueError:
            logger.error(f"--date {args.date!r} is not a valid YYYY-MM-DD date")
            return 1

    try:
        return asyncio.run(run(dsn, args.apply, target_date))
    except asyncpg.PostgresError as e:
        logger.error("database error: %s", e)
        return 1


if __name__ == "__main__":
    sys.exit(main())
