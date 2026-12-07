"""cjena-hr#333 measurement: dropped-column slots on PG 18.6 (2026-12-07).

Run: uv run --frozen python /tmp/slot333_measure.py  (against a scratch DB
CJENA_SLOT333_PROBE; creates and drops table `slotprobe` in schema cjena).
"""

import asyncio
import os

import asyncpg

DSN = os.environ.get(
    "CJENA_SLOT333_PROBE", "postgresql:///slot333_probe?host=/run/postgresql"
)
COLS = [
    "n_stores",
    "failure_code",
    "spans_changed",
    "spans_product_absent",
    "spans_store_absent",
    "guard_armed",
]


async def slots(c):
    return await c.fetchval(
        "SELECT count(*) FROM pg_attribute WHERE attrelid='cjena.slotprobe'::regclass AND attisdropped"
    )


async def main():
    c = await asyncpg.connect(DSN)
    await c.execute("DROP TABLE IF EXISTS cjena.slotprobe CASCADE")
    await c.execute("CREATE SCHEMA IF NOT EXISTS cjena")
    await c.execute("CREATE TABLE cjena.slotprobe (id serial PRIMARY KEY, a int)")
    for col in COLS:
        await c.execute(f"ALTER TABLE cjena.slotprobe ADD COLUMN {col} int")
    print(f"baseline dropped slots: {await slots(c)}")
    # Option (b) candidates: do they reclaim?
    for i in range(3):
        for col in COLS:
            await c.execute(f"ALTER TABLE cjena.slotprobe DROP COLUMN {col}")
            await c.execute(f"ALTER TABLE cjena.slotprobe ADD COLUMN {col} int")
    print(
        f"after 3 committed drop+re-add cycles: {await slots(c)}  (expected 18 = 3x6)"
    )
    await c.execute("VACUUM FULL cjena.slotprobe")
    print(f"after VACUUM FULL: {await slots(c)}")
    await c.execute("CLUSTER cjena.slotprobe USING slotprobe_pkey")
    print(f"after CLUSTER: {await slots(c)}")
    await c.execute("ALTER TABLE cjena.slotprobe ALTER COLUMN a TYPE bigint")
    print(f"after ALTER COLUMN TYPE (full rewrite): {await slots(c)}")
    # The fix: transaction rollback reverts attisdropped exactly.
    before = await slots(c)
    trw = c.transaction()
    await trw.start()
    for col in COLS:
        await c.execute(f"ALTER TABLE cjena.slotprobe DROP COLUMN {col}")
        await c.execute(f"ALTER TABLE cjena.slotprobe ADD COLUMN {col} int")
    await trw.rollback()
    after = await slots(c)
    print(
        f"drop+re-add inside ROLLBACK'd txn: before={before} after={after}  (leak-free: {after == before})"
    )
    await c.execute("DROP TABLE cjena.slotprobe CASCADE")
    await c.close()


asyncio.run(main())
