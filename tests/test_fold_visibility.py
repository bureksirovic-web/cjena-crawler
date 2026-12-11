"""Falsifiable tests for issue #61: fold visibility on /v2/freshness/.

The defect: `fold_chain_day(gate=None, allow_missing_checks=True)` — the
documented dev/test escape hatch — writes verdict='folded' AND gate_reason
labelled "...(A1 NOT enforced)" (cjena_etl/fold.py:594-597; fold.py's module
docstring makes that label a contract: "every run it produces is labelled in
fold_runs.gate_reason"). The freshness endpoint selected only on
verdict='folded' and never read gate_reason, so an ungated fold was served
indistinguishably from a gate-validated one. The fix adds a per-chain
`gate_verified` marker (true/false/null) computed from that label.

These tests construct BOTH states against the seeded test DB — one gated fold
row (gate_reason NULL, the shape the real PublicationGate writes) and one
ungated fold row (the exact label string fold.py writes) — and assert the API
distinguishes them. WITHOUT the fix, every test here fails (the marker field
is absent). The ungated row shape is proven end-to-end against the real ETL
in fold-visibility/ungated-refold.py (job dir); see fold-visibility-report.md.

Why failure_code cannot carry this marker: ungated rows have failure_code
NULL, exactly like gated-pass rows (verified on cjena_foldvis_demo), so the
gate_reason label is the only signal that distinguishes the two states
without changing the ETL. The "do not branch on gate_reason" note in
spans.sql/fold.py governs blocked-row triage (failure_code = wiring failure);
the ungated label is a separate documented contract, and this endpoint only
REPORTS it — no fold behaviour branches on it.

Run (from fork/):
    CJENA_REQUIRE_V2_DB=1 uv run --frozen pytest tests/test_fold_visibility.py -v

Requires the seeded test DB (cjena_api_test — see api-v2-report.md) AND the
cjena_rw credential at runtime (decrypted via systemd-creds, same pattern as
api-v2/fold_seed.py and tests/conftest.py) to insert the synthetic rows. No
credential is ever written to a file. The insert fixture uses the default
TEST_DB resolution; a CJENA_V2_TEST_DSN override pointing at a different DB
is not supported here (the write and read DBs must match).
"""

from __future__ import annotations

import asyncio
import datetime as dt
import os
import subprocess

import pytest

# The exact label cjena_etl/fold.py:594-597 writes for every ungated fold.
UNGATED_LABEL = (
    "checks unavailable: folded with allow_missing_checks=True (A1 NOT enforced)"
)
# The token the endpoint matches on — must stay in sync with the SQL in
# service/routers/v2.py and with fold.py's label.
UNGATED_TOKEN = "A1 NOT enforced"

GATED_CHAIN = "foldvis-gated-demo"
UNGATED_CHAIN = "foldvis-ungated-demo"
# Before the seed day (2026-12-06): if cleanup ever fails, the residue cannot
# change any chain's latest folded date, the top-level latest_price_date, or
# lidl's stale_days — every api-v2 assertion stays true (inert residue).
TEST_DAY = dt.date(2026, 12, 5)

# Idempotent, monotone seed of cjena.chain_latest_price in the shared test
# DB — the migration 2026-12-08_chain_latest_price.sql's own upsert shape.
# RC5-T7 (issue #291): GET /v2/freshness/ reads that table ONLY (the legacy
# grouped-scan fallback is gone); cjena_api_test was migrated but never
# seeded, so without this seed the endpoint answers the honest empty shape
# and these #61 tests would see no chains at all.
_SHARED_SUMMARY_SEED_SQL = """
INSERT INTO cjena.chain_latest_price (chain_id, latest_price)
SELECT cp.chain_id, MAX(p.price_date)
FROM public.prices p
JOIN public.chain_products cp ON cp.id = p.chain_product_id
GROUP BY cp.chain_id
ON CONFLICT (chain_id) DO UPDATE
SET latest_price = GREATEST(
    cjena.chain_latest_price.latest_price, EXCLUDED.latest_price)
"""


@pytest.fixture(scope="module", autouse=True)
def seeded_summary_table():
    """Seed the shared test DB's summary table before ANY test in this module
    reads /v2/freshness/ (RC5-T7, issue #291). The two demo chains need no
    summary rows of their own: their served date comes from their fold_runs
    rows (GREATEST with a NULL summary side), and the global
    present-but-empty check passes on the real chains' seeded rows."""
    dsn = _resolve_rw_dsn()
    if dsn is None:
        if os.environ.get("CJENA_REQUIRE_V2_DB") == "1":
            pytest.fail(
                "cjena_rw credential could not be decrypted (or "
                "CJENA_V2_TEST_DSN points at another DB) — refusing to pass "
                "by skipping"
            )
        pytest.skip("no cjena_rw DSN available for the shared-DB summary seed")

    async def _seed():
        import asyncpg

        conn = await asyncpg.connect(dsn)
        try:
            await conn.execute(_SHARED_SUMMARY_SEED_SQL)
        finally:
            await conn.close()

    asyncio.run(_seed())


def _resolve_rw_dsn() -> str | None:
    """cjena_rw DSN for the test DB; password decrypted at runtime, never
    written to a file. Mirrors conftest._resolve_ro_dsn (same cred pattern)."""
    if os.environ.get("CJENA_V2_TEST_DSN"):
        # The ro DSN override may point at a different DB; the insert fixture
        # needs cjena_rw on the SAME database the client reads. Be explicit.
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


async def _insert_rows(dsn: str) -> tuple[int, int]:
    """Insert the two synthetic chains + their fold_runs rows, atomically.

    Row shape mirrors cjena_etl.fold.FOLD_RUN_UPSERT_SQL's column list minus
    the defaulted columns; verdict='folded' for both (the defect is precisely
    that both states carry that verdict).
    """
    import asyncpg

    conn = await asyncpg.connect(dsn)
    try:
        async with conn.transaction():
            gated_id = await conn.fetchval(
                "INSERT INTO public.chains (code) VALUES ($1) RETURNING id",
                GATED_CHAIN,
            )
            ungated_id = await conn.fetchval(
                "INSERT INTO public.chains (code) VALUES ($1) RETURNING id",
                UNGATED_CHAIN,
            )
            await conn.execute(
                "INSERT INTO cjena.fold_runs (chain_id, price_date, verdict, gate_reason) "
                "VALUES ($1, $2, 'folded', NULL)",
                gated_id,
                TEST_DAY,
            )
            await conn.execute(
                "INSERT INTO cjena.fold_runs (chain_id, price_date, verdict, gate_reason) "
                "VALUES ($1, $2, 'folded', $3)",
                ungated_id,
                TEST_DAY,
                UNGATED_LABEL,
            )
        return gated_id, ungated_id
    finally:
        await conn.close()


async def _delete_rows(dsn: str, chain_ids: tuple[int, int]) -> None:
    import asyncpg

    conn = await asyncpg.connect(dsn)
    try:
        async with conn.transaction():
            await conn.execute(
                "DELETE FROM cjena.fold_runs WHERE chain_id = ANY($1::int[])",
                list(chain_ids),
            )
            await conn.execute(
                "DELETE FROM public.chains WHERE id = ANY($1::int[])",
                list(chain_ids),
            )
    finally:
        await conn.close()


@pytest.fixture
def foldvis_rows():
    """Both fold states present in the test DB for the duration of one test."""
    dsn = _resolve_rw_dsn()
    if dsn is None:
        if os.environ.get("CJENA_REQUIRE_V2_DB") == "1":
            pytest.fail(
                "cjena_rw credential could not be decrypted (or "
                "CJENA_V2_TEST_DSN points at another DB) — refusing to pass "
                "by skipping"
            )
        pytest.skip("no cjena_rw DSN available for fold-visibility inserts")
    ids = asyncio.run(_insert_rows(dsn))
    try:
        yield GATED_CHAIN, UNGATED_CHAIN
    finally:
        try:
            asyncio.run(_delete_rows(dsn, ids))
        except Exception as exc:  # noqa: BLE001
            # cleanup must never fail the suite: every failure mode
            # (connection, asyncpg, asyncio) is handled by printing the
            # manual repair SQL below.
            print(
                f"\nWARNING: fold-visibility cleanup failed ({exc!r}); repair "
                f"manually: DELETE FROM cjena.fold_runs WHERE chain_id IN "
                f"({ids[0]},{ids[1]}); DELETE FROM public.chains WHERE id IN "
                f"({ids[0]},{ids[1]});"
            )


def test_ungated_fold_is_visibly_different_from_gated_fold(client, foldvis_rows):
    """#61 core: same date, same staleness — the marker must differ."""
    gated_code, ungated_code = foldvis_rows
    body = client.get("/v2/freshness/").json()
    by_chain = {c["chain"]: c for c in body["chains"]}
    g = by_chain[gated_code]
    u = by_chain[ungated_code]

    # Both states are verdict='folded' on the same day — identical dates.
    assert g["latest_price_date"] == TEST_DAY.isoformat()
    assert u["latest_price_date"] == TEST_DAY.isoformat()
    assert g["stale_days"] == u["stale_days"] == (dt.date.today() - TEST_DAY).days

    # The fix: the gate-validated fold says so; the ungated fold says so too.
    # Without the fix these keys do not exist -> KeyError -> test fails.
    assert g["gate_verified"] is True
    assert u["gate_verified"] is False

    # The point of the issue: the two chain payloads are now distinguishable.
    assert g != u


def test_gate_verified_matches_independent_computation(client, dbq):
    """Every chain's marker equals an independently computed expectation.

    The expectation is computed in PYTHON from a raw query (different shape
    from the endpoint's SQL, no shared logic): latest folded row per chain,
    marker = (gate_reason does not contain the ungated token); chains with no
    folded row expect null. On the seeded DB this exercises the real
    PublicationGate-folded rows (gate_reason NULL -> true).
    """
    body = client.get("/v2/freshness/").json()
    rows = dbq(
        """
        SELECT c.code AS chain, fr.price_date, fr.gate_reason
        FROM cjena.fold_runs fr
        JOIN public.chains c ON c.id = fr.chain_id
        WHERE fr.verdict = 'folded'
        """
    )
    latest: dict[str, dict] = {}
    for r in rows:
        cur = latest.get(r["chain"])
        if cur is None or r["price_date"] > cur["price_date"]:
            latest[r["chain"]] = r

    assert body["chains"], "freshness returned no chains"
    for c in body["chains"]:
        row = latest.get(c["chain"])
        if row is None:
            assert c["gate_verified"] is None, (
                f"{c['chain']}: no folded row in DB, expected null marker"
            )
            assert c["latest_price_date"] is None
        else:
            expected = UNGATED_TOKEN not in (row["gate_reason"] or "")
            assert c["gate_verified"] is expected, (
                f"{c['chain']}: API marker {c['gate_verified']!r} != expected "
                f"{expected!r} (gate_reason={row['gate_reason']!r})"
            )
            assert c["latest_price_date"] == row["price_date"].isoformat()


def test_freshness_chain_shape_is_pinned(client):
    """The response contract is pinned: five keys per chain, marker null iff
    there is no date to verify. Without the fix the key set lacks
    gate_verified -> fails."""
    body = client.get("/v2/freshness/").json()
    assert set(body) == {"generated_at", "latest_price_date", "chains"}
    for c in body["chains"]:
        assert set(c) == {
            "chain",
            "chain_name",
            "latest_price_date",
            "stale_days",
            "gate_verified",
        }
        # #61 invariant: the marker is null exactly when there is no folded
        # date to verify; a date always carries a verdict (true or false).
        assert (c["gate_verified"] is None) == (c["latest_price_date"] is None)
