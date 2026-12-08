"""Issue bureksirovic-web/cjena-hr#785 (S2): placeholder brands leak into
the trigram/LIKE match expression and make accent-free searches return
irrelevant top hits.

Root cause (investigation lane, invest-785-nobrand-report.md): the match
expression folded ``name || ' ' || brand`` together. 2,078 live
chain_products rows carry the source-data placeholder brand "NO BRAND" /
"No Brand". For the accent-free query "brahno" the placeholder text pulls
spurious candidates in on brand text ALONE — measured with pg_trgm:
``mrkva no brand`` scores 0.2222 and ``radič no brand`` 0.2222 against
"brahno" at the 0.15 pool threshold, while their name-only folds score 0
(the real MRKVA record has no field containing "bra"). The fix CASEs out
the literal placeholder brands ('no brand'/'nema brend') in the match
expression (service/db/psql.py::MATCH_EXPR_SQL, mirrored by the GIN index
idx_chain_products_name_trgm in service/db/psql.sql), so placeholder rows
can only enter via their own name.

Falsification (must FAIL pre-fix, PASS post-fix):
  * test_placeholder_brand_rows_stay_out: q=brahno must NOT return the
    MRKVA/RADIČ rows (pre-fix they enter at similarity 0.2222 >= 0.15);
    the real flour row must be returned. The flour fixture name folds to
    0.2857 vs "brahno" (measured), above the threshold in both versions —
    the assertion on the placeholder rows is the falsifier.
  * test_town_priced_placeholder_does_not_outrank_unpriced_flour: the
    exact issue scenario — MRKVA carries a town price, the flour row does
    not. Pre-fix the town priced-tier promotes MRKVA to #1 (the #785
    repro); post-fix MRKVA never enters the candidate set, so flour is
    the only result.

Runs against the seeded test DB (cjena_api_test) via the shared `client`
fixture (read-only cjena_ro) plus a cjena_rw connection for the fixture
rows (same credential pattern as tests/test_add_ean_112.py). Test EANs
are outside the real GTIN prefix space and are deleted in a finally-block
cleanup; an inert residue can never collide with a crawled product.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import os
import subprocess

import pytest

# Test-only EANs: outside the real GTIN prefix space (issue #112 pattern).
MRKVA_EAN = "997850000001"
RADIC_EAN = "997850000002"
BRASNO_EAN = "997850000003"
TEST_EANS = (MRKVA_EAN, RADIC_EAN, BRASNO_EAN)

# chain_products rows use these codes; unique per chain (UNIQUE(chain_id,
# code)) and unguessable, so cleanup residue is inert.
TEST_CODES = ("NB785A", "NB785B", "NB785C")


def _resolve_rw_dsn() -> str | None:
    """cjena_rw DSN for the test DB. Mirrors tests/test_add_ean_112.py:
    the password is decrypted at runtime via systemd-creds, never written
    to a file. CJENA_V2_TEST_RW_DSN overrides for scratch runs."""
    override = os.environ.get("CJENA_V2_TEST_RW_DSN", "").strip()
    if override:
        return override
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


async def _seed_fixture(dsn: str) -> None:
    """Insert the #785 fixture rows; returns nothing, cleans up via
    _cleanup_fixture. Idempotent: deletes any residue first."""
    import asyncpg

    conn = await asyncpg.connect(dsn)
    try:
        await _cleanup_fixture(conn)
        chain_id = await conn.fetchval(
            "SELECT id FROM public.chains WHERE code = 'lidl'"
        )
        assert chain_id is not None, "seed DB has no lidl chain"
        await conn.execute(
            """
            INSERT INTO public.products (ean, brand, name, quantity, unit)
            VALUES ($1, 'NO BRAND', 'MRKVA', 1.0, 'kg'),
                   ($2, 'No Brand', 'RADIČ', 1.0, 'kg'),
                   ($3, 'TEST MLIN', 'BRAŠNO 5kg', 5.0, 'kg')
            """,
            MRKVA_EAN,
            RADIC_EAN,
            BRASNO_EAN,
        )
        await conn.execute(
            """
            INSERT INTO public.chain_products
                (chain_id, product_id, code, brand, name)
            SELECT c.id, p.id, v.code, v.brand, v.name
            FROM public.chains c
            CROSS JOIN (VALUES
                ($1::text, $4::text, $5::text, $6::text),
                ($2::text, $7::text, $8::text, $9::text),
                ($3::text, $10::text, $11::text, $12::text)
            ) AS v(ean, code, brand, name)
            JOIN public.products p ON p.ean = v.ean
            WHERE c.code = 'lidl'
            """,
            MRKVA_EAN,
            RADIC_EAN,
            BRASNO_EAN,
            TEST_CODES[0],
            "NO BRAND",
            "MRKVA",
            TEST_CODES[1],
            "No Brand",
            "RADIČ",
            TEST_CODES[2],
            "TEST MLIN",
            "BRAŠNO 5kg",
        )
    finally:
        await conn.close()


async def _seed_town_price(dsn: str) -> None:
    """Give the MRKVA fixture row a Virovitica town price (the #785 repro:
    priced placeholder row vs unpriced flour).

    The price goes on the lidl store that cjena.store_town maps to
    'virovitica' (store code L13 in the seed). That store is found through
    public.stores (cjena_rw already has SELECT on public), so the fixture
    needs no cjena-schema grant.
    """
    import asyncpg

    conn = await asyncpg.connect(dsn)
    try:
        await conn.execute(
            """
            INSERT INTO public.prices
                (chain_product_id, store_id, price_date, regular_price,
                 available)
            SELECT cp.id, s.id, $1::date, 0.59, TRUE
            FROM public.chain_products cp
            JOIN public.products p ON p.id = cp.product_id
            JOIN public.chains c ON c.id = cp.chain_id
            JOIN public.stores s ON s.chain_id = c.id AND s.code = 'L13'
            WHERE p.ean = $2::text AND cp.code = $3::text
              AND s.city = 'Virovitica'
            """,
            dt.date.today(),
            MRKVA_EAN,
            TEST_CODES[0],
        )
    finally:
        await conn.close()


async def _cleanup_fixture(conn) -> None:
    """Remove fixture rows. Order matters: prices -> chain_products ->
    products (no CASCADE on chain_products_product_id_fkey)."""
    await conn.execute(
        """
        DELETE FROM public.prices
        WHERE chain_product_id IN (
            SELECT cp.id FROM public.chain_products cp
            JOIN public.products p ON p.id = cp.product_id
            WHERE p.ean = ANY($1::text[]))
        """,
        list(TEST_EANS),
    )
    await conn.execute(
        """
        DELETE FROM public.chain_products
        WHERE product_id IN (
            SELECT id FROM public.products WHERE ean = ANY($1::text[]))
        """,
        list(TEST_EANS),
    )
    await conn.execute(
        "DELETE FROM public.products WHERE ean = ANY($1::text[])",
        list(TEST_EANS),
    )


def _run_scenario(corofn, *args):
    dsn = _resolve_rw_dsn()
    if dsn is None:
        if os.environ.get("CJENA_REQUIRE_V2_DB") == "1":
            pytest.fail(
                "cjena_rw credential could not be decrypted (or "
                "CJENA_V2_TEST_RW_DSN is unset) — refusing to pass by "
                "skipping"
            )
        pytest.skip("no cjena_rw DSN available for #785 fixture tests")
    return asyncio.run(_scenario_runner(corofn, dsn, *args))


async def _scenario_runner(corofn, dsn: str, *args):
    await _seed_fixture(dsn)
    try:
        return await corofn(*args)
    finally:
        import asyncpg

        conn = await asyncpg.connect(dsn)
        try:
            await _cleanup_fixture(conn)
        finally:
            await conn.close()


def test_placeholder_brand_rows_stay_out(client):
    """q=brahno must NOT return the MRKVA/RADIČ placeholder-brand rows.

    Pre-fix this FAILS: both rows enter the candidate set on brand text
    alone ("mrkva no brand" / "radič no brand" score 0.2222 vs "brahno",
    >= the 0.15 pool threshold). Post-fix the placeholder brand is CASEd
    out of the match expression; their name-only folds score 0, so they
    cannot enter. The flour row (fold 0.2857 vs "brahno") must still be
    returned — the fix is not a blanket brand drop.
    """

    async def _check():
        r = client.get("/v2/search/", params={"q": "brahno", "limit": 50})
        assert r.status_code == 200, r.text
        eans = [p["ean"] for p in r.json()["products"]]
        assert MRKVA_EAN not in eans, (
            f"MRKVA (brand 'NO BRAND') leaked into q=brahno results "
            f"(cjena-hr#785): {eans}"
        )
        assert RADIC_EAN not in eans, (
            f"RADIČ (brand 'No Brand') leaked into q=brahno results "
            f"(cjena-hr#785): {eans}"
        )
        assert BRASNO_EAN in eans, (
            f"BRAŠNO 5kg missing from q=brahno results — the fix must not "
            f"drop real flour matches (cjena-hr#785): {eans}"
        )

    _run_scenario(_check)


def test_town_priced_placeholder_does_not_outrank_unpriced_flour(client):
    """The exact #785 repro: MRKVA priced in Virovitica, flour unpriced.

    Pre-fix this FAILS: MRKVA enters the candidate set on placeholder
    brand text (0.2222 >= 0.15) and the town priced-tier promotes it to
    #1 above the unpriced flour. Post-fix MRKVA never enters, so the
    flour row is the only result.
    """

    async def _check():
        dsn = _resolve_rw_dsn()
        assert dsn is not None
        await _seed_town_price(dsn)
        r = client.get(
            "/v2/search/",
            params={"q": "brahno", "town": "virovitica", "limit": 50},
        )
        assert r.status_code == 200, r.text
        eans = [p["ean"] for p in r.json()["products"]]
        assert MRKVA_EAN not in eans, (
            f"MRKVA (priced, placeholder brand) outranked unpriced flour "
            f"in q=brahno&town=virovitica (cjena-hr#785): {eans}"
        )
        assert eans and eans[0] == BRASNO_EAN, (
            f"expected the flour row first in q=brahno&town=virovitica "
            f"(cjena-hr#785): {eans}"
        )

    _run_scenario(_check)
