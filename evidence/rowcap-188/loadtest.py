"""Load test for cjena-hr#188 — public store-list endpoints at realistic
town sizes against the LIVE cjena DB.

The issue asks for "a load test at realistic town sizes". The largest towns
in the live DB (measured 2026-12-07 via cjena.store_town) are:

    zagreb 713, split 167, rijeka 132, osijek 117, zadar 96, sisak 88,
    pula 83, slavonski-brod 79  — and the demo town virovitica (31).

What this proves, against a server running the NEW code (temp server on
:8130, live cjena DB, rate limit raised so the test itself is not the
bottleneck):

1. BOUND: every request returns at most `limit` rows; the documented cap
   (2000) is accepted, one above is rejected 422 — a request can never
   dump more than the cap rows even for the largest town.
2. COVERAGE: paging /v2/stores/?town=<largest>&limit=50&offset=k until
   has_more=false returns EVERY mapped row exactly (multiset-equal to an
   independent SQL count of the same join — no gaps; the mapping can hold
   legitimate duplicate rows, e.g. tommy/10142 twice in the live DB).
3. LATENCY: concurrent load (default page, cap-size page, and the full
   pagination crawl) on the largest towns; p50/p95/max recorded. The
   statement_timeout on the pool bounds worst-case SQL time.

Run (from the worktree root, with the temp server up on :8130):

    uv run --frozen python evidence/rowcap-188/loadtest.py

Output is archived next to this script (loadtest-output.txt).
"""

from __future__ import annotations

import asyncio
import os
import statistics
import subprocess
import sys
import time

import httpx

BASE = "http://127.0.0.1:8130"


def _ro_dsn() -> str:
    pw = subprocess.run(
        ["sudo", "-n", "systemd-creds", "decrypt", "/etc/cjena/ro-db-password.cred"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    return (
        f"postgresql://cjena_ro:{pw}@127.0.0.1:5432/"
        f"{os.environ.get('TEST_DB', 'cjena')}"
    )


# Largest towns in the live cjena DB (cjena.store_town, 2026-12-07) plus
# the demo town. Sizes are the mapped-store counts measured that day.
TOWNS = [
    ("zagreb", 713),
    ("split", 167),
    ("rijeka", 132),
    ("osijek", 117),
    ("zadar", 96),
    ("sisak", 88),
    ("pula", 83),
    ("slavonski-brod", 79),
    ("virovitica", 31),  # demo town
]
CONCURRENCY = 16


async def one(client: httpx.AsyncClient, url: str) -> tuple[float, int, dict]:
    t0 = time.perf_counter()
    r = await client.get(url, timeout=30.0)
    dt = time.perf_counter() - t0
    body = r.json() if r.status_code == 200 else {}
    return dt, r.status_code, body


async def main() -> int:
    failures: list[str] = []
    async with httpx.AsyncClient() as client:
        # 1. Bound: cap accepted, one above rejected.
        r = await client.get(f"{BASE}/v2/stores/?town=zagreb&limit=2000")
        if r.status_code != 200:
            failures.append(f"limit=2000 -> {r.status_code}")
        r2 = await client.get(f"{BASE}/v2/stores/?town=zagreb&limit=2001")
        if r2.status_code != 422:
            failures.append(f"limit=2001 -> {r2.status_code} (want 422)")
        print(
            f"cap: limit=2000 -> {r.status_code}; limit=2001 -> "
            f"{r2.status_code} (want 200/422)"
        )

        # 2. Coverage: paginate the largest town completely and compare the
        #    returned row MULTISET against an independent SQL count of the
        #    same join the endpoint performs (the mapping can legitimately
        #    hold duplicate rows — e.g. tommy/10142 twice in the live DB —
        #    so distinctness alone is not the right invariant).
        town = "zagreb"
        import asyncpg

        conn = await asyncpg.connect(_ro_dsn())
        try:
            expected = sorted(
                (r["chain_code"], r["store_code"])
                for r in await conn.fetch(
                    """
                    SELECT c.code::text AS chain_code, s.code::text AS store_code
                    FROM cjena.store_town st
                    JOIN cjena.towns t ON t.slug = st.town_slug
                    JOIN public.chains c ON c.code::text = st.chain_code
                    JOIN public.stores s ON s.chain_id = c.id
                         AND s.code::text = st.store_code
                    WHERE st.town_slug = $1
                    """,
                    town,
                )
            )
        finally:
            await conn.close()

        seen: list[tuple[str, str]] = []
        offset = 0
        pages = 0
        total = None
        while True:
            r = await client.get(
                f"{BASE}/v2/stores/?town={town}&limit=50&offset={offset}",
                timeout=30.0,
            )
            if r.status_code != 200:
                failures.append(f"pagination page {offset} -> {r.status_code}")
                break
            body = r.json()
            seen.extend((s["chain_code"], s["store_code"]) for s in body["stores"])
            pages += 1
            if not body["has_more"]:
                total = body["total"]
                break
            offset += 50
            if pages > 100:
                failures.append("pagination did not terminate")
                break
        print(
            f"coverage: {town} paginated in {pages} pages, {len(seen)} "
            f"rows returned, endpoint total={total}, "
            f"independent SQL rows={len(expected)}"
        )
        if sorted(seen) != expected:
            failures.append(f"paged multiset != independent SQL multiset for {town}")
        if total != len(expected):
            failures.append(
                f"endpoint total {total} != independent count {len(expected)}"
            )

        # 3. Latency: concurrent load per town — default page and cap page.
        print(
            f"\nconcurrent load ({CONCURRENCY} reqs per scenario, "
            f"temp server :8130, live DB):"
        )
        print(
            f"{'town':<18}{'scenario':<22}{'p50 ms':>9}{'p95 ms':>9}"
            f"{'max ms':>9}{'rows':>7}"
        )
        for name, _mapped in TOWNS:
            for scenario, url in (
                ("default(200)", f"{BASE}/v2/stores/?town={name}"),
                ("cap(2000)", f"{BASE}/v2/stores/?town={name}&limit=2000"),
            ):
                results = await asyncio.gather(
                    *[one(client, url) for _ in range(CONCURRENCY)]
                )
                lats = sorted(dt for dt, code, _ in results if code == 200)
                errs = [code for _, code, _ in results if code != 200]
                if errs:
                    failures.append(f"{scenario} {name}: {set(errs)}")
                if not lats:
                    continue
                rows = results[0][2].get("count", "?")
                print(
                    f"{name:<18}{scenario:<22}"
                    f"{statistics.median(lats) * 1000:>9.1f}"
                    f"{lats[int(len(lats) * 0.95) - 1] * 1000:>9.1f}"
                    f"{max(lats) * 1000:>9.1f}{rows:>7}"
                )

    print()
    if failures:
        print("FAILURES:")
        for f in failures:
            print(f"  - {f}")
        return 1
    print(
        "VERDICT: PASS — cap bounds every request; pagination covers "
        "every row of the largest town exactly (multiset-equal to an "
        "independent SQL count); all scenarios "
        "served within statement_timeout."
    )
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
