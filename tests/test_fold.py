"""Self-heal regression test for the scratch-DB schema, ported from cjena-hr.

Provenance
----------
Focused port of the twin of ``test_ensure_schema_self_heals_a_stale_scratch_db``
from ``bureksirovic-web/cjena-hr`` ``tests/test_fold.py`` (regression test
for issue #41 there; its twin lives in that repo's ``tests/test_robustness.py``,
issue #39). The full fold-semantics suites stay in cjena-hr, where
``cjena_etl`` lives; this fork carries only the self-heal machinery, which is
exactly what ``bureksirovic-web/cjena-hr#333`` is about. Keep the two in sync
(and in sync with ``tests/test_robustness.py`` in this repo).

The defect this test pins (cjena-hr #39/#41)
---------------------------------------------
``_ensure_schema`` used to apply ``cjena_etl/spans.sql`` only when the schema
did not exist yet, so a scratch database built once tracked an older schema
than the code under test forever: every column added after first deploy
(``n_stores``, ``failure_code``, ``spans_changed``, ``spans_product_absent``,
``spans_store_absent``, ``guard_armed``) reproduced the ``UndefinedColumnError``
that turned the combined suite red on 2026-12-06. The repair: re-apply
``spans.sql`` on EVERY run (it is idempotent by design).

The attribute-slot leak this file fixes (cjena-hr #333)
--------------------------------------------------------
The original test recreated the stale state with ``ALTER TABLE cjena.fold_runs
DROP COLUMN IF EXISTS ...`` and relied on ``_ensure_schema`` to re-add the
columns. In PostgreSQL a dropped column keeps occupying a slot in the table's
attribute tuple, and the hard limit is 1600 columns INCLUDING dropped ones;
the table is never rewritten, so every run of the test consumed 6 slots
permanently. Measured 2026-12-07 on PG 18.6 (evidence/fold-slots-333/):
neither ``VACUUM FULL``, ``CLUSTER`` nor ``ALTER COLUMN ... TYPE`` reclaims
the slots. CI is immune (fresh container per run) but the local scratch
databases accumulated the leak until any ``ADD COLUMN`` failed with
``TooManyColumnsError`` (cjena_test measured at 1524/1600 slots).

The fix: run the drop -> re-add cycle inside an explicit transaction and
ROLL IT BACK. Catalog changes are transactional, so the rollback reverts the
``attisdropped`` entries exactly -- zero slots consumed, ever (measured:
DROP COLUMN + ADD COLUMN + ROLLBACK leaves the slot count unchanged, and
asyncpg nested transactions behave as savepoints). The self-heal proof is
unchanged: the same ``ALTER TABLE ... ADD COLUMN IF NOT EXISTS`` statements
from ``spans.sql`` execute against the same table and the columns verifiably
come back. The test additionally asserts the slot count did not grow, so a
future regression of the mechanism fails here instead of leaking silently.

One-time repair for databases that already leaked (the fix prevents new
leaks; it does not reclaim old ones)::

    psql -d cjena_test -c "DROP TABLE cjena.fold_runs"

(The next run recreates the table from ``spans.sql``; 0 rows of test data
are lost in a scratch database.)

Run::

    uv run --frozen pytest tests/test_fold.py -q

Skips (never fails) when PostgreSQL is unreachable at ``CJENA_TEST_DSN``
(default ``postgresql:///cjena_test?host=/run/postgresql``, peer auth) or
when no ``spans.sql`` is found. Search order for ``spans.sql``:
``$CJENA_SPANS_SQL``, ``cjena_etl/spans.sql`` in this repo,
``upstream/cjena_etl/spans.sql``, then the sibling cjena-hr job directory on
the rig. This suite owns its scratch database for the duration of a run; two
pytest processes on the same DSN interleave (same caveat as the cjena-hr
originals document).
"""

from __future__ import annotations

import asyncio
import os
import re
from pathlib import Path

import asyncpg
import pytest

REPO = Path(__file__).resolve().parents[1]

DSN = os.environ.get("CJENA_TEST_DSN", "postgresql:///cjena_test?host=/run/postgresql")

#: The six columns that landed after the first deploy of the scratch schema
#: (cjena-hr issues #39/#41). Dropping and re-adding them is how the test
#: simulates "a database built before 2026-12-06 evening".
_STALE_FOLD_RUNS_COLUMNS = (
    "n_stores",
    "failure_code",
    "spans_changed",
    "spans_product_absent",
    "spans_store_absent",
    "guard_armed",
)


def _pg_available() -> bool:
    async def probe():
        conn = await asyncpg.connect(DSN)
        await conn.close()

    # Any failure to reach the scratch database means the same thing here:
    # skip rather than fail on an environment problem that has nothing to
    # do with the code under test.
    try:
        asyncio.run(asyncio.wait_for(probe(), timeout=5))
        return True
    except Exception:  # noqa: BLE001
        return False


def _find_spans_sql() -> Path | None:
    """Locate the ETL schema file the self-heal re-applies (cjena-hr #333)."""
    env = os.environ.get("CJENA_SPANS_SQL")
    candidates = [Path(env)] if env else []
    candidates += [
        REPO / "cjena_etl" / "spans.sql",
        REPO / "upstream" / "cjena_etl" / "spans.sql",
        # The rig layout: the ETL lives in the sibling cjena-hr job dir.
        Path("/home/tomi/Research/jobs/2026-12-06-cjena-hr/cjena_etl/spans.sql"),
    ]
    for c in candidates:
        if c.is_file():
            return c
    return None


def _find_psql_sql() -> Path | None:
    """Upstream's base schema, applied at creation only (this repo has it)."""
    for c in (
        REPO / "service" / "db" / "psql.sql",
        REPO / "upstream" / "service" / "db" / "psql.sql",
    ):
        if c.is_file():
            return c
    return None


_SPANS_SQL = _find_spans_sql()
_PSQL_SQL = _find_psql_sql()


def _skip_reason() -> str | None:
    if _SPANS_SQL is None:
        return (
            "no spans.sql found (set CJENA_SPANS_SQL, or run where cjena_etl "
            "is present) — self-heal test skipped"
        )
    if not _pg_available():
        return f"PostgreSQL not reachable at CJENA_TEST_DSN={DSN}"
    return None


requires_deps = pytest.mark.skipif(
    _skip_reason() is not None, reason=_skip_reason() or ""
)

_DOLLAR_TAG = re.compile(r"\$[A-Za-z_]\w*\$|\$\$")


def _split_sql(sql: str) -> list[str]:
    """Statement splitter that understands ``--`` comments, string literals
    and PostgreSQL dollar quoting. Needed because spans.sql nests
    ``$do$ ... $fn$ ... $inner$ ... $fn$ ... $do$``. (Ported verbatim from
    the cjena-hr original.)"""
    stmts: list[str] = []
    buf: list[str] = []
    i, n = 0, len(sql)
    while i < n:
        ch = sql[i]
        if sql.startswith("--", i):
            j = sql.find("\n", i)
            i = n if j < 0 else j
            continue
        if ch == "'":
            j = i + 1
            while j < n:
                if sql[j] == "'":
                    if j + 1 < n and sql[j + 1] == "'":
                        j += 2
                        continue
                    break
                j += 1
            buf.append(sql[i : j + 1])
            i = j + 1
            continue
        m = _DOLLAR_TAG.match(sql, i)
        if m:
            tag = m.group(0)
            end = sql.find(tag, m.end())
            if end < 0:
                raise ValueError(f"unterminated dollar quote {tag}")
            buf.append(sql[i : end + len(tag)])
            i = end + len(tag)
            continue
        if ch == ";":
            buf.append(ch)
            stmts.append("".join(buf))
            buf = []
            i += 1
            continue
        buf.append(ch)
        i += 1
    tail = "".join(buf).strip()
    if tail:
        stmts.append(tail)
    return [s for s in stmts if s.strip()]


async def _fold_runs_columns(conn: asyncpg.Connection) -> set[str]:
    rows = await conn.fetch(
        "SELECT column_name FROM information_schema.columns "
        "WHERE table_schema = 'cjena' AND table_name = 'fold_runs'"
    )
    return {r["column_name"] for r in rows}


async def _dropped_attr_slots(conn: asyncpg.Connection) -> int:
    """Attribute slots consumed by dropped columns (cjena-hr #333).

    PostgreSQL counts these against the hard 1600-column table limit; a
    table that has never been rebuilt only ever grows this number.
    """
    return await conn.fetchval(
        "SELECT count(*) FROM pg_attribute "
        "WHERE attrelid = 'cjena.fold_runs'::regclass AND attisdropped"
    )


async def _ensure_schema(conn: asyncpg.Connection) -> None:
    """Bring the scratch database up to the schema the code under test expects.

    Re-applies ``spans.sql`` on EVERY run (cjena-hr #39/#41), not only at
    creation: spans.sql is idempotent by design (``CREATE ... IF NOT EXISTS``,
    per-column ``ALTER TABLE ... ADD COLUMN IF NOT EXISTS``, ``CREATE OR
    REPLACE FUNCTION``), so re-application on a current database is a
    verified no-op. The file is read in-process via asyncpg, not by shelling
    out to psql: it is mode 0600 tomi and psql under another role fails with
    "Permission denied".

    Upstream's psql.sql stays creation-only (gated on ``public.prices``
    not existing); its statements run savepoint-wrapped so the known issue
    #7 ``unaccent`` defect cannot abort a surrounding transaction.
    """
    assert _SPANS_SQL is not None  # guaranteed by the skip guard
    have = await conn.fetchval(
        "SELECT count(*) FROM information_schema.tables "
        "WHERE table_schema = 'public' AND table_name = 'prices'"
    )
    if not have:
        assert _PSQL_SQL is not None
        # Statement-wise apply, so one bad statement cannot roll the whole
        # schema back. Each statement gets its own (savepoint) transaction:
        # outside a transaction that is a plain BEGIN/COMMIT, inside one it
        # is a SAVEPOINT, so the tolerated failure of one statement never
        # aborts the rest.
        for stmt in _split_sql(_PSQL_SQL.read_text()):
            try:
                async with conn.transaction():
                    await conn.execute(stmt)
            except Exception:  # noqa: BLE001, S110
                pass
        await conn.execute(
            "ALTER FUNCTION immutable_unaccent(text) "
            "SET search_path = public, pg_catalog"
        )
        await conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_chain_products_name_trgm "
            "ON chain_products USING gin (lower(immutable_unaccent(name || ' ' "
            "|| COALESCE(brand, ''))) gin_trgm_ops)"
        )
    # Re-applied on EVERY run — deliberately NOT gated on cjena.price_spans
    # existing. A scratch database must self-heal.
    for stmt in _split_sql(_SPANS_SQL.read_text()):
        await conn.execute(stmt)


@requires_deps
def test_ensure_schema_self_heals_a_stale_scratch_db():
    """``_ensure_schema`` re-adds columns a stale scratch database is missing,
    and the run leaves zero attribute slots behind (cjena-hr #333).

    Fails on the pre-#41 code at the first post-repair assertion, and also
    proves re-application on a current database is a clean no-op (the second
    ``_ensure_schema`` call must not error and must not lose anything).

    The stale state is simulated inside a transaction that is rolled back:
    the drop -> re-add cycle executes the exact same SQL the original test
    committed, but the catalog changes (including the ``attisdropped``
    entries the original test leaked) are reverted, so repeat runs cannot
    walk the scratch database toward the 1600-slot limit.
    """

    async def main():
        conn = await asyncpg.connect(DSN)
        try:
            # Bring the schema current first, committed: the transaction
            # below then exercises the re-add path, not the creation path.
            await _ensure_schema(conn)
            baseline_slots = await _dropped_attr_slots(conn)

            trw = conn.transaction()
            await trw.start()
            try:
                # Recreate the stale state: a database built before the six
                # columns landed.
                for col in _STALE_FOLD_RUNS_COLUMNS:
                    await conn.execute(
                        f"ALTER TABLE cjena.fold_runs DROP COLUMN IF EXISTS {col}"
                    )
                missing = set(_STALE_FOLD_RUNS_COLUMNS) - await _fold_runs_columns(conn)
                assert missing == set(_STALE_FOLD_RUNS_COLUMNS), (
                    "precondition failed: expected all six columns gone, "
                    f"got {sorted(missing)}"
                )

                # The repair under test (cjena-hr #41): _ensure_schema must
                # re-apply spans.sql on every run, not only at creation.
                await _ensure_schema(conn)

                still_missing = set(
                    _STALE_FOLD_RUNS_COLUMNS
                ) - await _fold_runs_columns(conn)
                assert not still_missing, (
                    "_ensure_schema left the scratch database stale — "
                    "cjena-hr #41: missing columns "
                    f"{sorted(still_missing)} on cjena.fold_runs"
                )

                # Idempotency: a second application over a current database
                # must be a verified no-op — no error, nothing lost.
                await _ensure_schema(conn)
                cols = await _fold_runs_columns(conn)
                assert set(_STALE_FOLD_RUNS_COLUMNS) <= cols
                # The rest of the table must survive too (18 columns on a
                # current DB).
                assert len(cols) >= 18, f"re-application lost columns: {sorted(cols)}"
            finally:
                # The fix for cjena-hr #333: rollback, not commit. Catalog
                # changes are transactional, so the six attisdropped entries
                # this cycle would otherwise leak are reverted exactly.
                await trw.rollback()

            # No attribute slot was consumed by this run (cjena-hr #333).
            after_slots = await _dropped_attr_slots(conn)
            assert after_slots <= baseline_slots, (
                "the self-heal run leaked attribute slots — cjena-hr #333: "
                f"before={baseline_slots}, after={after_slots}; the drop/"
                "re-add cycle must stay inside a rolled-back transaction"
            )
            # And the rollback left the table intact and queryable.
            assert len(await _fold_runs_columns(conn)) >= 18, (
                "rollback corrupted cjena.fold_runs"
            )
        finally:
            await conn.close()

    asyncio.run(main())
