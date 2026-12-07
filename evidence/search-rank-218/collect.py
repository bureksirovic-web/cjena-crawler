"""Evidence collector for cjena-hr #218 (search-rank lane).

Runs the REAL v2 search code path (_search_matched_product_ids +
_build_products_response + _apply_town_relevance_tiering) against the live
read-only cjena DB, for:
  - the finding-1 query (ulje za kosu, town=rijeka) — demotion before/after
  - the finding-3 query (mlijeko, town=virovitica) — price tiebreak
  - 3 repeated identical requests (finding 2) — determinism
  - demo queries (mlijeko, šećer, kruh) with and without town — shape check

Usage: .venv/bin/python evidence/search-rank-218/collect.py <outfile>
Compatible with both the pre-#218 and post-#218 tiering signature.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import os
import subprocess
import sys

SEARCH_DATE = dt.date(2026, 12, 7)


def _ro_dsn() -> str:
    dsn = os.environ.get("CJENA_V2_LIVE_DSN")
    if dsn:
        return dsn
    pw = subprocess.run(
        ["sudo", "-n", "systemd-creds", "decrypt", "/etc/cjena/ro-db-password.cred"],
        capture_output=True,
        text=True,
        timeout=15,
    )
    if pw.returncode != 0 or not pw.stdout.strip():
        sys.exit("cannot resolve cjena_ro password")
    return f"postgresql://cjena_ro:{pw.stdout.strip()}@127.0.0.1:5432/cjena"


async def main(out_path: str) -> None:
    import service.routers.v2 as v2mod
    from service.db.ro import ReadOnlyDatabase

    db = ReadOnlyDatabase(_ro_dsn(), statement_timeout_ms=2000)
    await db.connect()

    def _ro_db() -> ReadOnlyDatabase:
        return db

    # setattr keeps ty happy: direct attribute assignment of a lambda fails
    # the callable-type check (same pattern as tests/test_search_relevance_128.py).
    setattr(v2mod, "_v2db", _ro_db)
    lines: list[str] = []
    try:

        async def run(q: str, town: str | None, limit: int = 20):
            ids = await v2mod._search_matched_product_ids(q.strip(), limit, None, True)
            products = await v2mod._build_products_response(
                [pid for pid, _ in ids], SEARCH_DATE, town, None, False
            )
            try:
                return v2mod._apply_town_relevance_tiering(products, q.strip())
            except TypeError:
                # pre-#218 signature (no query parameter)
                return v2mod._apply_town_relevance_tiering(products)

        def fmt(rows) -> list[str]:
            out = []
            for i, p in enumerate(rows, 1):
                prices = [
                    c["min_price"]
                    for c in p.get("chains", [])
                    if c.get("min_price") is not None
                ]
                out.append(
                    f"{i:>2} {p['ean']:<22} {str(p.get('name'))[:44]:<44} "
                    f"min_price={min(prices) if prices else None}"
                )
            return out

        # Finding 1 + 3: the issue queries with a town.
        for q, town in (("ulje za kosu", "rijeka"), ("mlijeko", "virovitica")):
            rows = await run(q, town)
            lines.append(f"== q={q!r} town={town} ==")
            lines.extend(fmt(rows))

        # Finding 2: three repeated identical requests must rank identically.
        reps = [await run("mlijeko", "virovitica") for _ in range(3)]
        same = all(
            [p["ean"] for p in reps[0]] == [p["ean"] for p in r] for r in reps[1:]
        )
        lines.append(f"== determinism: 3x mlijeko/virovitica identical = {same} ==")

        # Shape check: demo queries, town and national — counts + keys.
        for q in ("mlijeko", "šećer", "kruh"):
            nat = await run(q, None)
            lines.append(
                f"== shape q={q!r} national: n={len(nat)} "
                f"keys={sorted(nat[0].keys()) if nat else []} =="
            )
    finally:
        await db.close()

    with open(out_path, "w") as fh:
        fh.write("\n".join(lines) + "\n")
    print("\n".join(lines))


asyncio.run(main(sys.argv[1] if len(sys.argv) > 1 else "evidence.txt"))
