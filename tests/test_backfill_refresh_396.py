"""DB-layer regression tests for Luna BLOCK findings 1+2 on PR #396.

Finding 1 (lemma refresh on rename): the old batch SELECT only matched
``WHERE l.chain_product_id IS NULL``, so listings that already had a lemma
row were never refreshed — a renamed product kept stale lemmas. The fix
stores ``name_hash = md5(chain_products.name)`` (migration
2026-12-11_name_lemma_refresh.sql) and re-lemmatises rows whose stored
hash differs; lemma rows for deleted listings are removed.

Finding 2 (transactional lookup rebuild): the old code upserted new
``query_lemma_lookup`` entries but never removed old ones, so changed
dictionary data left stale surface->lemma mappings. The fix replaces the
lookup contents in ONE transaction (DELETE + INSERT commit together).

These tests run the script's REAL SQL/helpers against a scratch database
(the provisioned schema + all lemma migrations), using a stub lemmatiser —
no CLASSLA, no torch — so CI (which provisions postgres but not the
``lemmas`` extra) runs them. asyncpg drives the script-side SQL as the
provisioned private role; seeding/DDL runs as the admin superuser via
``_pg``.
"""

import asyncio
import importlib.util
from pathlib import Path

import asyncpg
import pytest

from tests._db_provision import _pg, deprovision, provision_scratch

_SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "backfill_name_lemmas.py"
_spec = importlib.util.spec_from_file_location("backfill_name_lemmas", _SCRIPT)
assert _spec is not None and _spec.loader is not None
bfl = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(bfl)

_MIGRATION_BASE = (
    Path(__file__).resolve().parents[1]
    / "service/db/migrations/2026-12-11_name_lemmas.sql"
)
_MIGRATION_REFRESH = (
    Path(__file__).resolve().parents[1]
    / "service/db/migrations/2026-12-11_name_lemma_refresh.sql"
)
_MIGRATION_MULTI = (
    Path(__file__).resolve().parents[1]
    / "service/db/migrations/2026-12-11_name_lemma_multi.sql"
)


def _run(coro):
    """Run a coroutine to completion (no pytest-asyncio dependency)."""
    return asyncio.run(coro)


@pytest.fixture
def db():
    """Fresh scratch DB with the schema + ALL THREE lemma migrations applied
    and the private role granted DML on the public schema. One per test: the
    tests mutate the lemma tables, so isolation is cheaper than cleanup."""
    provision = provision_scratch(with_schema=True)
    try:
        _pg(_MIGRATION_BASE.read_text(), database=provision.database)
        _pg(_MIGRATION_REFRESH.read_text(), database=provision.database)
        _pg(_MIGRATION_MULTI.read_text(), database=provision.database)
        _pg(
            f"GRANT USAGE ON SCHEMA public TO {provision.role};"
            f"GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public "
            f"TO {provision.role};",
            database=provision.database,
        )
        # Seed one chain so chain_products rows have a valid chain_id.
        _pg("INSERT INTO chains(code) VALUES ('spar');", database=provision.database)
        yield provision
    finally:
        deprovision(provision)


def _seed_listing(db, code: str, name: str) -> int:
    """Insert one chain_products listing; return its id (admin superuser).

    psql prints the RETURNING value followed by the command tag
    (``INSERT 0 1``); the id is the first line.
    """
    out = _pg(
        "INSERT INTO chain_products(chain_id, code, name) "
        f"SELECT id, '{code}', '{name}' FROM chains WHERE code='spar' "
        "RETURNING id;",
        database=db.database,
    )
    first = out.strip().splitlines()[0]
    return int(first)


# --- Finding 1: the pending-row query --------------------------------------


def test_pending_select_skips_row_whose_hash_matches(db):
    """A listing whose stored name_hash already equals md5(name) is NOT
    pending — the old query skipped it only because it had no row; the fix
    must skip it because its hash matches (no needless re-lemmatise)."""
    cid = _seed_listing(db, "a", "JOGURT PRIRODNI 500ml")
    _pg(
        "INSERT INTO public.product_name_lemmas(chain_product_id, name_lemmas, name_hash) "
        f"VALUES ({cid}, ARRAY['jogurt']::text[], md5('JOGURT PRIRODNI 500ml'));",
        database=db.database,
    )

    async def go():
        conn = await asyncpg.connect(db.dsn)
        try:
            return await conn.fetch(bfl._SELECT_PENDING_SQL, 100)
        finally:
            await conn.close()

    rows = _run(go())
    assert rows == [], f"hash-matching row was re-selected: {[dict(r) for r in rows]}"


def test_pending_select_includes_renamed_row(db):
    """A listing whose name changed since the last run (stored hash != the
    current md5(name)) IS pending — the renamed product gets re-lemmatised
    instead of keeping stale lemmas."""
    cid = _seed_listing(db, "b", "STARO IME 1L")
    # Lemma row stored against the OLD name's hash; the name is now different.
    _pg(
        "INSERT INTO public.product_name_lemmas(chain_product_id, name_lemmas, name_hash) "
        f"VALUES ({cid}, ARRAY['staro']::text[], md5('STARO IME 1L'));"
        f"UPDATE public.chain_products SET name='NOVO IME 2L' WHERE id={cid};",
        database=db.database,
    )

    async def go():
        conn = await asyncpg.connect(db.dsn)
        try:
            return await conn.fetch(bfl._SELECT_PENDING_SQL, 100)
        finally:
            await conn.close()

    rows = _run(go())
    assert [r["id"] for r in rows] == [cid], (
        f"renamed row not pending: {[dict(r) for r in rows]}"
    )


def test_upsert_stores_hash_and_converges(db):
    """The upsert writes name_hash = md5(name); after one pass the row is no
    longer pending (the batch converges and is re-runnable)."""
    cid = _seed_listing(db, "c", "PIVO SVJETLO 0.5L")

    async def go():
        conn = await asyncpg.connect(db.dsn)
        try:
            # First pass: the row is pending (no lemma row yet).
            before = await conn.fetch(bfl._SELECT_PENDING_SQL, 100)
            assert [r["id"] for r in before] == [cid]
            # Upsert as the worker would: (id, lemmas, name).
            await conn.execute(
                bfl._UPSERT_LEMMA_SQL, cid, ["pivo"], "PIVO SVJETLO 0.5L"
            )
            # Second pass: the row converged (hash now matches).
            after = await conn.fetch(bfl._SELECT_PENDING_SQL, 100)
            stored = await conn.fetchval(
                "SELECT name_hash FROM public.product_name_lemmas "
                "WHERE chain_product_id = $1",
                cid,
            )
            return after, stored
        finally:
            await conn.close()

    after, stored = _run(go())
    assert after == [], f"row still pending after upsert: {[dict(r) for r in after]}"
    # The convergence assertion above already proves stored == md5(name)
    # (the pending query compares name_hash IS DISTINCT FROM md5(name));
    # pin the shape too: 32-char lowercase md5 hex.
    assert stored and len(stored) == 32 and stored == stored.lower(), (
        f"name_hash not stored as md5 hex: {stored!r}"
    )


def test_rename_after_upsert_makes_row_pending_again(db):
    """Full refresh cycle: upsert converges, then a rename re-pends the row
    (this is exactly the stale-lemma bug Luna blocked on)."""
    cid = _seed_listing(db, "d", "PRVOTNO IME")

    async def go():
        conn = await asyncpg.connect(db.dsn)
        try:
            await conn.execute(bfl._UPSERT_LEMMA_SQL, cid, ["prvotno"], "PRVOTNO IME")
            assert await conn.fetch(bfl._SELECT_PENDING_SQL, 100) == []
            # Rename the listing.
            await conn.execute(
                "UPDATE public.chain_products SET name='DRUGO IME' WHERE id=$1", cid
            )
            return await conn.fetch(bfl._SELECT_PENDING_SQL, 100)
        finally:
            await conn.close()

    rows = _run(go())
    assert [r["id"] for r in rows] == [cid], (
        f"renamed row not re-pended: {[dict(r) for r in rows]}"
    )


def test_delete_orphan_lemmas(db):
    """Lemma rows whose listing is gone are removed (belt-and-braces cleanup;
    the FK cascade normally prevents orphans, so the test drops the FK to
    create the orphan state the cleanup must handle)."""
    cid = _seed_listing(db, "e", "OBICAN PROIZVOD")
    _pg(
        "INSERT INTO public.product_name_lemmas(chain_product_id, name_lemmas) "
        f"VALUES ({cid}, ARRAY['obicnan']::text[]);",
        database=db.database,
    )
    # Drop the FK so an orphan lemma row can exist (simulates a DB populated
    # before the constraint / loaded with it dropped).
    _pg(
        "ALTER TABLE public.product_name_lemmas "
        "DROP CONSTRAINT product_name_lemmas_chain_product_id_fkey;",
        database=db.database,
    )
    _pg(
        "INSERT INTO public.product_name_lemmas(chain_product_id, name_lemmas) "
        "VALUES (999999, ARRAY['usihan']::text[]);",
        database=db.database,
    )

    async def go():
        conn = await asyncpg.connect(db.dsn)
        try:
            return await bfl._delete_orphan_lemmas(conn)
        finally:
            await conn.close()

    deleted = _run(go())
    assert deleted == 1, f"expected 1 orphan removed, got {deleted}"
    remaining = _pg(
        "SELECT chain_product_id FROM public.product_name_lemmas ORDER BY 1;",
        database=db.database,
    ).split()
    assert remaining == [str(cid)], f"wrong rows left: {remaining}"


# --- Finding 2: the transactional lookup rebuild ---------------------------


def test_rebuild_lookup_replaces_contents(db):
    """Obsolete surface->lemma mappings are removed when the lookup is
    rebuilt: the old row is gone, the new row is present."""
    _pg(
        "INSERT INTO public.query_lemma_lookup(surface, lemma) "
        "VALUES ('stalepovrsina', 'stalelemma');",
        database=db.database,
    )

    async def go():
        conn = await asyncpg.connect(db.dsn)
        try:
            await bfl._rebuild_lookup(conn, [("jogurta", "jogurt")])
            return await conn.fetch(
                "SELECT surface, lemma FROM public.query_lemma_lookup ORDER BY surface"
            )
        finally:
            await conn.close()

    rows = _run(go())
    got = {(r["surface"], r["lemma"]) for r in rows}
    assert got == {("jogurta", "jogurt")}, f"lookup not replaced: {got}"


def test_rebuild_lookup_stores_multiple_lemmas_per_surface(db):
    """Luna review FIX round 8 (PR #396): one surface may carry MULTIPLE
    lemma rows. With the composite (surface, lemma) primary key the rebuild
    stores every pair; on the old surface-only key the second row would
    fail the INSERT (duplicate key) and the whole transaction would roll
    back — the fail-closed shape the migration removes."""

    async def go():
        conn = await asyncpg.connect(db.dsn)
        try:
            await bfl._rebuild_lookup(conn, [("paze", "pag"), ("paze", "paziti")])
            return await conn.fetch(
                "SELECT surface, lemma FROM public.query_lemma_lookup "
                "ORDER BY surface, lemma"
            )
        finally:
            await conn.close()

    rows = _run(go())
    got = {(r["surface"], r["lemma"]) for r in rows}
    assert got == {("paze", "pag"), ("paze", "paziti")}, (
        f"multi-lemma surface not stored: {got}"
    )


def test_rebuild_lookup_rolls_back_on_failure(db):
    """A crash mid-rebuild must not leave an empty or half-loaded lookup:
    the DELETE and the INSERT share one transaction, so a failing INSERT
    rolls the whole thing back and the previous contents survive."""
    _pg(
        "INSERT INTO public.query_lemma_lookup(surface, lemma) "
        "VALUES ('stalepovrsina', 'stalelemma');",
        database=db.database,
    )

    async def go():
        conn = await asyncpg.connect(db.dsn)
        try:
            with pytest.raises(asyncpg.PostgresError):
                # lemma NULL violates the NOT NULL constraint mid-transaction.
                await bfl._rebuild_lookup(
                    conn, [("dobra", "dobra_lemma"), ("pao", None)]
                )
            # After the rollback the old row must still be there.
            return await conn.fetch(
                "SELECT surface, lemma FROM public.query_lemma_lookup ORDER BY surface"
            )
        finally:
            await conn.close()

    rows = _run(go())
    got = {(r["surface"], r["lemma"]) for r in rows}
    assert got == {("stalepovrsina", "stalelemma")}, (
        f"rollback lost the previous lookup: {got}"
    )
