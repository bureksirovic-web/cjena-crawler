#!/usr/bin/env python3
"""Scratch-DB repro for cjena-hr #610 — `_aggregate_chains` wipes a valid
`unit_price_min` to None for size-less product names already in the right
unit family.

NEVER touches the live `cjena` database: it provisions a private scratch
database + private role via tests/_db_provision.provision_scratch (the same
#193 race-free pattern the test suite uses), seeds SYNTHETIC rows into it as
the postgres superuser, grants the private role SELECT-only, and runs the
REAL v2 router (service/routers/v2.py) against the scratch DB through a real
ReadOnlyDatabase pool. The scratch DB and role are dropped at the end.

Scenarios (all synthetic; unit/quantity/price shapes follow the issue's
evidence: pack_size.py returns trusted=False for size-less names like
"BANANA"/"JABUKA"):

  1. BANANA  — name has NO size token, chain publishes per kg (unit "kg",
     quantity "1 KG", unit_price == price, the crawler's fallback). Before
     #610: canonical untrusted + #45 gate returns None ("already in the
     right family") -> unit_price_min wiped to None. After: preserved.
  2. JABUKA  — same shape, different price; preserved after the fix.
  3. KRUH BIJELI — genuinely ambiguous: size-less name, unit "kom" but
     quantity "1 L" and unit_price == price (per-piece fallback). The #45
     row check fails closed -> unit_price_min stays None BEFORE and AFTER.
  4. MLIJEKO ZBREGOV 2.8% — the #45 milk case (cross-family relabel):
     unit_price_min 2.25 per L must survive unchanged before AND after.

Usage:
    uv run python evidence/agg-610/repro_agg610.py            # observe only
    uv run python evidence/agg-610/repro_agg610.py --expect fixed
                                                 # assert the post-fix shape
"""

from __future__ import annotations

import subprocess
import sys
from contextlib import asynccontextmanager
from types import MethodType
from datetime import date
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT))

from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

import service.routers.v2 as v2mod  # noqa: E402
from service.config import settings  # noqa: E402
from service.db.ro import ReadOnlyDatabase  # noqa: E402
from service.pack_size import canonicalise_pack  # noqa: E402
from service.ratelimit import SlidingWindowRateLimiter  # noqa: E402
from tests._db_provision import deprovision, provision_scratch  # noqa: E402

PRICE_DATE = date(2026, 12, 7)
CHAIN = "agg610"

# ean -> (chain_products.name, unit, quantity, regular, unit_price, expect)
# expect: "preserved" = unit_price_min must equal the unit_price after the
# fix; "none" = unit_price_min stays None (gate failure, fail closed).
SCENARIOS = {
    "5550000000001": ("BANANA", "kg", "1 KG", "1.89", "1.89", "preserved"),
    "5550000000002": ("JABUKA", "kg", "0,5 KG", "2.49", "2.49", "preserved"),
    "5550000000003": ("KRUH BIJELI", "kom", "1 L", "0.99", "0.99", "none"),
    "5550000000004": (
        "MLIJEKO ZBREGOV 2.8% 1/5 VINDIJA",
        "kom",
        "1 L",
        "0.45",
        "2.25",
        "relabel",
    ),
}


def _pg_superuser(sql: str, database: str) -> None:
    """Seed/GRANT SQL as the postgres superuser on the scratch DB only."""
    r = subprocess.run(
        [
            "sudo",
            "-n",
            "-u",
            "postgres",
            "psql",
            "-d",
            database,
            "-v",
            "ON_ERROR_STOP=1",
            "-tAc",
            sql,
        ],
        capture_output=True,
        text=True,
        timeout=120,
    )
    if r.returncode != 0:
        raise SystemExit(f"seed SQL failed: {r.stderr}")


def seed(provision) -> None:
    role = provision.role
    # Build each INSERT explicitly (products.unit has a CHECK constraint;
    # scenario units are all in ('L','kg','m','kom')).
    product_inserts = []
    cp_inserts = []
    price_inserts = []
    for ean, (name, unit, quantity, regular, unit_price, _expect) in SCENARIOS.items():
        product_inserts.append(
            f"INSERT INTO public.products (ean, name, unit) VALUES "
            f"('{ean}', 'seed', '{unit}') ON CONFLICT (ean) DO NOTHING;"
        )
        cp_inserts.append(
            f"INSERT INTO public.chain_products "
            f"(chain_id, product_id, code, name, unit, quantity) VALUES "
            f"((SELECT id FROM public.chains WHERE code = '{CHAIN}'), "
            f"(SELECT id FROM public.products WHERE ean = '{ean}'), "
            f"'AGG610-{ean}', '{name}', '{unit}', '{quantity}') "
            f"ON CONFLICT (chain_id, code) DO NOTHING;"
        )
        price_inserts.append(
            f"INSERT INTO public.prices "
            f"(chain_product_id, store_id, price_date, regular_price, "
            f"unit_price, available) VALUES "
            f"((SELECT id FROM public.chain_products WHERE code = "
            f"'AGG610-{ean}'), "
            f"(SELECT id FROM public.stores WHERE code = 'AGG610-S1'), "
            f"'{PRICE_DATE.isoformat()}', {regular}, {unit_price}, TRUE) "
            f"ON CONFLICT (chain_product_id, store_id, price_date) "
            f"DO NOTHING;"
        )
    sql = (
        f"INSERT INTO public.chains (code) VALUES ('{CHAIN}') "
        f"ON CONFLICT (code) DO NOTHING;\n"
        f"INSERT INTO public.stores (chain_id, code) VALUES "
        f"((SELECT id FROM public.chains WHERE code = '{CHAIN}'), "
        f"'AGG610-S1') ON CONFLICT (chain_id, code) DO NOTHING;\n"
        + "\n".join(product_inserts)
        + "\n"
        + "\n".join(cp_inserts)
        + "\n"
        + "\n".join(price_inserts)
        + f"\nGRANT USAGE ON SCHEMA public TO {role};\n"
        f"GRANT SELECT ON ALL TABLES IN SCHEMA public TO {role};\n"
    )
    _pg_superuser(sql, provision.database)


def observe(client: TestClient, expect: bool) -> int:
    """Query each scenario through the real router; print the verdict row."""
    failures = 0
    for ean, (name, unit, quantity, _reg, unit_price, mode) in SCENARIOS.items():
        r = client.get(f"/v2/products/{ean}/", params={"date": PRICE_DATE.isoformat()})
        if r.status_code != 200:
            print(f"{name:<30} HTTP {r.status_code}: {r.text}")
            failures += 1
            continue
        chains = r.json().get("chains", [])
        row = chains[0] if chains else {}
        upm = row.get("unit_price_min")
        trusted = canonicalise_pack(name=name, quantity=quantity, unit=unit).trusted
        print(
            f"{name:<30} canonical_trusted={trusted!s:<5} "
            f"unit={row.get('unit')!r:<6} "
            f"unit_price_min={upm!r:<8} "
            f"(crawled unit_price={unit_price})"
        )
        if not expect:
            continue
        if mode == "preserved":
            if upm != float(unit_price):
                print(f"  FAIL: expected unit_price_min={unit_price}, got {upm!r}")
                failures += 1
        elif mode == "none":
            if upm is not None:
                print(f"  FAIL: expected unit_price_min=None, got {upm!r}")
                failures += 1
        elif mode == "relabel":
            if row.get("unit") != "L" or upm != 2.25:
                print(
                    f"  FAIL: expected unit='L', unit_price_min=2.25, "
                    f"got unit={row.get('unit')!r}, upm={upm!r}"
                )
                failures += 1
    return failures


def main() -> int:
    expect = (
        "--expect" in sys.argv and sys.argv[sys.argv.index("--expect") + 1] == "fixed"
    )
    provision = provision_scratch(with_schema=True)
    print(f"scratch DB: {provision.database} (role {provision.role})")
    rc = 0
    try:
        seed(provision)
        db = ReadOnlyDatabase(provision.dsn, min_size=1, max_size=2)

        @asynccontextmanager
        async def lifespan(_app: FastAPI):
            await db.connect()
            try:
                yield
            finally:
                await db.close()

        v2mod._limiter = SlidingWindowRateLimiter(1_000_000)

        def _get_v2_db(_self) -> ReadOnlyDatabase:  # replaces settings.get_v2_db
            return db

        # Bound so `settings.get_v2_db()` (the router's call shape) works.
        setattr(settings, "get_v2_db", MethodType(_get_v2_db, settings))
        app = FastAPI(lifespan=lifespan)
        app.include_router(v2mod.router, prefix="/v2")
        with TestClient(app) as client:
            print(f"mode: {'ASSERT post-fix shape' if expect else 'OBSERVE only'}")
            rc = observe(client, expect)
    finally:
        deprovision(provision)
        print(f"scratch DB dropped: {provision.database}")
    if rc:
        print(f"RESULT: {rc} scenario(s) failed expectation")
        return 1
    print("RESULT: all scenarios as expected")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
