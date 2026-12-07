"""Issue #112 (S2): add_ean races on products.ean UNIQUE.

``service/db/psql.py`` ``add_ean`` used a bare
``INSERT INTO products (ean) VALUES ($1)`` against
``products.ean VARCHAR(50) UNIQUE NOT NULL`` (service/db/psql.sql). Two
importers importing different chains concurrently both hit the same EAN
(measured collisions: 9062300131380 in plodine AND spar, 4008600433750 in
bipa AND spar), and one of them got ``UniqueViolationError``
(``products_ean_key``) — an import interrupted mid products-phase then
poisoned the chain re-run.

These tests exercise the REAL ``PostgresDatabase.add_ean`` against the
seeded test DB (cjena_api_test) through the read-write cjena_rw credential
(decrypted at runtime via systemd-creds, same pattern as
tests/test_fold_visibility.py — no credential is ever written to a file).

Falsification: against the pre-fix bare INSERT,
``test_same_ean_twice_returns_same_id`` and
``test_concurrent_same_ean_inserts_both_succeed`` FAIL with
UniqueViolationError; ``test_different_ean_still_creates_new_row`` passes
(a bare INSERT does create distinct rows). Red output is preserved in
evidence/add-ean-race-112/prefix-run.log.

Run (from the repo root):
    CJENA_REQUIRE_V2_DB=1 uv run --frozen pytest tests/test_add_ean_112.py -v

Test rows use EANs outside the real GTIN prefix space and are deleted in a
finally-block cleanup; if cleanup ever fails the residue is inert (the
EANs are unguessable test values no chain file contains).
"""

from __future__ import annotations

import asyncio
import os
import subprocess

import pytest

from service.db.psql import PostgresDatabase

# Test-only EANs: outside the real GTIN prefix space, so an inert residue
# (failed cleanup) can never collide with a crawled product.
EAN_A = "9900000000112"
EAN_B = "9900000000129"
TEST_EANS = (EAN_A, EAN_B)


def _resolve_rw_dsn() -> str | None:
    """cjena_rw DSN for the test DB; password decrypted at runtime, never
    written to a file. Mirrors tests/test_fold_visibility.py::_resolve_rw_dsn
    (same cred pattern as tests/conftest.py::_resolve_ro_dsn)."""
    if os.environ.get("CJENA_V2_TEST_DSN"):
        # The ro DSN override may point at a different DB; these tests WRITE
        # (they need cjena_rw on the same DB). Be explicit.
        return None
    try:
        pw = subprocess.run(
            [
                "sudo",
                "-n",
                "systemd-creds",
                "decrypt",
                "/etc/cjena/importer-db-password.cred",
            ],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
    except (OSError, TimeoutError):
        return None
    if pw.returncode == 0 and pw.stdout.strip():
        db = os.environ.get("TEST_DB", "cjena_api_test")
        return f"postgresql://cjena_rw:{pw.stdout.strip()}@127.0.0.1:5432/{db}"
    return None


async def _cleanup_eans(dsn: str) -> None:
    """Remove any residue from previous runs so each test starts clean."""
    import asyncpg

    conn = await asyncpg.connect(dsn)
    try:
        await conn.execute(
            "DELETE FROM products WHERE ean = ANY($1::text[])",
            list(TEST_EANS),
        )
    finally:
        await conn.close()


async def _scenario(corofn, *args):
    """Run one test scenario against a fresh, cleaned PostgresDatabase."""
    dsn = _resolve_rw_dsn()
    if dsn is None:
        if os.environ.get("CJENA_REQUIRE_V2_DB") == "1":
            pytest.fail(
                "cjena_rw credential could not be decrypted (or "
                "CJENA_V2_TEST_DSN points at another DB) — refusing to "
                "pass by skipping"
            )
        pytest.skip("no cjena_rw DSN available for add_ean tests")

    await _cleanup_eans(dsn)
    db = PostgresDatabase(dsn, min_size=2, max_size=4)
    await db.connect()
    try:
        return await corofn(db, *args)
    finally:
        await db.close()
        try:
            await _cleanup_eans(dsn)
        except Exception as exc:  # noqa: BLE001 - cleanup must not fail tests
            print(
                f"\nWARNING: add_ean-112 cleanup failed ({exc!r}); repair "
                f"manually: DELETE FROM products WHERE ean IN "
                f"({', '.join(repr(e) for e in TEST_EANS)});"
            )


def test_same_ean_twice_returns_same_id():
    """(a) The core falsifier: inserting the same EAN twice returns the
    SAME id and raises no error.

    Pre-fix (bare INSERT): the second call raises
    asyncpg.exceptions.UniqueViolationError -> test FAILS (red).
    Post-fix (ON CONFLICT DO UPDATE): both calls return the existing id.
    """

    async def scenario(db):
        id1 = await db.add_ean(EAN_A)
        id2 = await db.add_ean(EAN_A)
        assert id1 == id2, f"same EAN returned different ids: {id1} vs {id2}"

    asyncio.run(_scenario(scenario))


def test_concurrent_same_ean_inserts_both_succeed():
    """(b) Two concurrent inserts of the same EAN (asyncio.gather over two
    pooled connections) BOTH succeed and return the same id.

    This is the production race shape: two importer processes importing
    different chains hit the same EAN at the same time. Pre-fix, one of
    the two coroutines raises UniqueViolationError -> gather FAILS (red).
    min_size=2 on the pool guarantees two distinct backend connections.
    """

    async def scenario(db):
        id1, id2 = await asyncio.gather(
            db.add_ean(EAN_B),
            db.add_ean(EAN_B),
        )
        assert id1 == id2, f"concurrent inserts returned different ids: {id1} vs {id2}"

    asyncio.run(_scenario(scenario))


def test_different_ean_still_creates_new_row():
    """(c) A genuinely different EAN still creates its own new row with a
    different id (the conflict path must not swallow distinct products).
    This passes even pre-fix; it guards the fix against an over-broad
    'always return the same id' regression."""

    async def scenario(db):
        id_a = await db.add_ean(EAN_A)
        id_b = await db.add_ean(EAN_B)
        assert id_a != id_b, f"distinct EANs collided on id {id_a}"
        # And the row count for the test EANs is exactly 2.
        import asyncpg

        conn = await asyncpg.connect(db.dsn)
        try:
            n = await conn.fetchval(
                "SELECT count(*) FROM products WHERE ean = ANY($1::text[])",
                list(TEST_EANS),
            )
        finally:
            await conn.close()
        assert n == 2

    asyncio.run(_scenario(scenario))
