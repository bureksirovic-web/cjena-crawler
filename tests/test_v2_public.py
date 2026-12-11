"""Shape/proving tests for the public v2 API (Cjena.hr fork addition).

Every test asserts the endpoint returns REAL shaped data from the seeded test
DB (cjena_api_test: the real 2026-12-06 crawl, folded into price_spans).
Expected values are computed INDEPENDENTLY in SQL from the raw tables
(public.prices / chain_prices / chain_weekly / fold_runs) and compared against
the API response — a hardcoded fixture would prove nothing about the data.

Run (from fork/):
    CJENA_REQUIRE_V2_DB=1 uv run --frozen pytest tests/test_v2_public.py -v
"""

from __future__ import annotations

import asyncio
import datetime as dt
import os
import subprocess

import pytest

from service.chain_names import chain_display_name

# NOTE: service.routers.v2 must NOT be imported at module level here: it builds
# the v2 pool singleton from settings at import time, and the `client` fixture
# patches settings before importing service.main. Pure-function tests import it
# lazily (after patching is irrelevant for them, but keeps one import path).

TOWN = "zagreb"
DATA_DAY = dt.date(2026, 12, 6)  # the real crawl date folded into spans

EFF = (
    "LEAST(COALESCE(p.regular_price, p.special_price), "
    "COALESCE(p.special_price, p.regular_price))"
)


# --------------------------------------------------------------------------
# Session-scoped data discovery against the seeded DB
# --------------------------------------------------------------------------


@pytest.fixture(scope="session")
def seeded(dbq):
    """Find real (ean, chain, town) fixtures by probing the seeded DB."""
    # A Lidl EAN with a bazna/sidrena cijena (anchor_price) — demand 4.
    # Issue #83: the plain "ORDER BY count(*) DESC LIMIT 1" had an arbitrary
    # tie-break and could pick an EAN whose NON-lidl chains carry anchor rows
    # WITHOUT anchor_price_date; the endpoint then correctly exposes
    # reference_price_date=None and test_reference_price_exposed fails.
    # Measured 2026-12-06: the tie is 8-way at count=63, and the tied EAN
    # 11210000018 has ALL 63 of its lidl anchor rows dated (the 636 undated
    # anchor rows sit on konzum/ntl/studenac), so a lidl-only HAVING filter
    # would not exclude it. Exclude any EAN with an undated anchor row on ANY
    # chain, and make the tie-break deterministic (count DESC, then ean).
    anchor = dbq(
        """
        SELECT pr.ean
        FROM public.products pr
        JOIN public.chain_products cp ON cp.product_id = pr.id
        JOIN public.prices p ON p.chain_product_id = cp.id
        JOIN public.chains c ON c.id = cp.chain_id
        WHERE c.code = 'lidl' AND p.anchor_price IS NOT NULL
          AND NOT EXISTS (
              SELECT 1
              FROM public.chain_products cp2
              JOIN public.prices p2 ON p2.chain_product_id = cp2.id
              WHERE cp2.product_id = pr.id
                AND p2.anchor_price IS NOT NULL
                AND p2.anchor_price_date IS NULL
          )
        GROUP BY pr.ean
        ORDER BY count(*) DESC, pr.ean
        LIMIT 1
        """
    )
    # A Lidl EAN sold in MANY Zagreb stores AND nationally — for town scoping.
    popular = dbq(
        """
        WITH lidl AS (SELECT id FROM public.chains WHERE code = 'lidl'),
             town_stores AS (
                SELECT s.id AS store_id
                FROM cjena.store_town st
                JOIN cjena.towns t ON t.slug = st.town_slug
                JOIN public.chains ch ON ch.code::text = st.chain_code
                JOIN public.stores s ON s.chain_id = ch.id AND s.code::text = st.store_code
                WHERE st.town_slug = $1 AND st.chain_code = 'lidl'
             ),
             latest AS (
                SELECT DISTINCT ON (p.chain_product_id, p.store_id)
                       p.chain_product_id, p.store_id,
                       {eff} AS eff
                FROM public.prices p
                JOIN public.chain_products cp ON cp.id = p.chain_product_id
                WHERE cp.chain_id = (SELECT id FROM lidl)
                  AND p.price_date <= CURRENT_DATE
                ORDER BY p.chain_product_id, p.store_id, p.price_date DESC
             )
        SELECT cp.product_id, pr.ean,
               count(DISTINCT l.store_id) FILTER (
                   WHERE l.store_id IN (SELECT store_id FROM town_stores)) AS town_stores,
               count(DISTINCT l.store_id) AS national_stores,
               min(l.eff) FILTER (
                   WHERE l.store_id IN (SELECT store_id FROM town_stores)) AS town_min,
               min(l.eff) AS national_min
        FROM latest l
        JOIN public.chain_products cp ON cp.id = l.chain_product_id
        JOIN public.products pr ON pr.id = cp.product_id
        GROUP BY cp.product_id, pr.ean
        HAVING count(DISTINCT l.store_id) FILTER (
                   WHERE l.store_id IN (SELECT store_id FROM town_stores)) >= 3
        ORDER BY town_stores DESC
        LIMIT 5
        """.format(eff=EFF),
        TOWN,
    )
    assert anchor, (
        "seed DB has no lidl anchor_price EAN whose anchor rows are all "
        "dated (issue #83 filter) — was the import run?"
    )
    assert popular, "seed DB has no lidl Zagreb-sold products — was the import run?"
    # Prefer a product where the town min differs from the national min, so
    # town scoping is PROVEN, not just asserted-equal.
    differing = next((p for p in popular if p["town_min"] != p["national_min"]), None)
    return {
        "anchor_ean": anchor[0]["ean"],
        "town_ean": (differing or popular[0])["ean"],
        "town_ean_row": differing or popular[0],
        "differing_found": differing is not None,
    }


# --------------------------------------------------------------------------
# Demand 1 — public read access (and /v1 untouched)
# --------------------------------------------------------------------------


def test_v2_reads_are_unauthenticated(client):
    r = client.get("/v2/chains/")
    assert r.status_code == 200, r.text
    assert "chains" in r.json()


def test_v1_still_requires_auth(client):
    """v1 still requires auth — 401 per RFC 6750 on FastAPI >=0.122; 403 on
    older. Additive-only rule: relaxing /v1 auth was NOT done; unauthenticated
    /v1 calls are still rejected (401/403), never silently allowed."""
    for path in ("/v1/chains/", "/v1/products/search/?q=mlijeko", "/v1/stores/"):
        r = client.get(path)
        # fastapi <=0.121.0 raised HTTP_403_FORBIDDEN for missing bearer creds;
        # >=0.122.0 returns 401 + WWW-Authenticate (RFC 6750 alignment).
        # Evidence: evidence/dep-bump/fastapi-boundary-evidence.txt (#95 lane).
        assert r.status_code in (401, 403), (path, r.status_code, r.text)


def test_v2_has_no_write_routes(client):
    """Structural proof: every /v2 route accepts GET/HEAD only — except the
    sanctioned write routes below. Any NEW mutating /v2 route must be added
    to the allow-list deliberately, with its own threat review.

    Allow-list + threat review:
      - POST /v2/users/        registration (issue #66): INSERT-only cjena_reg
                               pool, bounded fields, rate-limited.
      - POST /v2/basket/plan/  two-store basket plan (issue #89): pure
                               computation over already-published price data —
                               no writes to any pool; read-only SQL with a
                               2 s statement_timeout; bounded input (<=1000
                               raw items, <=50 distinct EANs, else 400);
                               router-level rate limiting; response carries
                               public price data only.
      - POST /v2/basket/lines  generic-line basket comparison (issue #278):
                               pure computation over already-published price
                               data — no writes to any pool; read-only SQL
                               (cjena_ro, 2 s statement_timeout); bounded
                               input (<=50 lines, qty/amount <=999, else 422);
                               router-level rate limiting; response carries
                               public price data only. ean lines bypass the
                               relevance guard but are read-only lookups.
      - POST /v2/basket-lines/ THIN alias of /v2/basket/lines for the
                               frontend's #602 call shape (town as a query
                               parameter, body {lines}): SAME handler
                               (service/basket_lines.basket_lines_response),
                               so the #278 threat review above covers it
                               verbatim — no new logic, no new bounds."""
    import service.main as main

    methods = set()
    mutating = set()
    for route in main.app.routes:
        path = getattr(route, "path", "")
        if path.startswith("/v2"):
            route_methods = getattr(route, "methods", set()) or set()
            methods |= route_methods
            extra = route_methods - {"GET", "HEAD", "OPTIONS"}
            if extra:
                mutating.add((path, tuple(sorted(extra))))
    assert methods <= {"GET", "HEAD", "OPTIONS", "POST"}, methods
    assert mutating == {
        ("/v2/users/", ("POST",)),
        ("/v2/basket/plan/", ("POST",)),
        ("/v2/basket/lines", ("POST",)),
        ("/v2/basket-lines/", ("POST",)),
    }, mutating


# --------------------------------------------------------------------------
# Demand 5 — chain display names
# --------------------------------------------------------------------------


def test_chains_have_display_names(client, dbq):
    body = client.get("/v2/chains/").json()
    codes = {c["code"] for c in body["chains"]}
    db_codes = {r["code"] for r in dbq("SELECT code FROM public.chains")}
    assert codes == db_codes
    by_code = {c["code"]: c["name"] for c in body["chains"]}
    assert by_code["lidl"] == "Lidl"
    assert by_code["konzum"] == "Konzum"
    assert by_code == {c: chain_display_name(c) for c in codes}


# --------------------------------------------------------------------------
# Demand 2 — towns + town-scoped stores through the real mapping
# --------------------------------------------------------------------------


def test_town_search_and_detail(client):
    body = client.get("/v2/towns/", params={"q": "varazdin"}).json()
    assert body["towns"][0]["slug"] == "varazdin"
    assert body["towns"][0]["name"] == "Varaždin"  # diacritics restored

    detail = client.get(f"/v2/towns/{TOWN}").json()
    assert detail["name"] == "Zagreb"

    assert client.get("/v2/towns/nema-takvog-sluga").status_code == 404


def test_town_stores_come_from_real_mapping(client, dbq):
    body = client.get(
        f"/v2/towns/{TOWN}/stores/", params={"chains": "lidl", "limit": 500}
    ).json()
    stores = body["stores"]
    assert stores, "no lidl stores mapped to Zagreb in the seed DB"
    assert all(s["chain_code"] == "lidl" for s in stores)
    assert all(s["chain_name"] == "Lidl" for s in stores)
    # The `imported` flag must EXACTLY match which mapped stores exist in
    # public.stores after the import (a mapped store the crawler never saw is
    # legitimately imported=false — mapping is a superset of the crawl).
    # The seeded Zagreb municipality is bounded by the Grad Zagreb county.
    slugs = [
        row["slug"]
        for row in dbq(
            "SELECT slug FROM cjena.towns WHERE municipality = ANY($1) AND county = $2",
            ["Zagreb", "Grad Zagreb"],
            "Grad Zagreb",
        )
    ]
    assert TOWN in slugs
    db_rows = dbq(
        """
        SELECT store_code FROM cjena.store_town
        WHERE town_slug = ANY($1) AND chain_code = 'lidl'
        """,
        slugs,
    )
    assert {s["store_code"] for s in stores} == {r["store_code"] for r in db_rows}
    db_imported = {
        r["store_code"]
        for r in dbq(
            """
            SELECT st.store_code
            FROM cjena.store_town st
            JOIN public.chains c ON c.code = st.chain_code
            JOIN public.stores s ON s.chain_id = c.id AND s.code = st.store_code
            WHERE st.town_slug = ANY($1) AND st.chain_code = 'lidl'
            """,
            slugs,
        )
    }
    assert {s["store_code"] for s in stores if s["imported"]} == db_imported
    assert db_imported, "no lidl Zagreb store was imported — fixture broken"


# --------------------------------------------------------------------------
# Demand 8 — unit / base_quantity parsing (pure) + presence on responses
# --------------------------------------------------------------------------


def test_parse_base_unit():
    from service.routers.v2 import parse_base_unit

    assert parse_base_unit("ml (1 L)")[0] == "L"
    assert parse_base_unit("g (1kg)")[0] == "kg"
    assert parse_base_unit("bez (1 kom.)")[0] == "kom"
    assert parse_base_unit("KG")[0] == "kg"
    assert parse_base_unit("kom")[0] == "kom"
    # category text dumped into the unit column must not become a unit
    assert parse_base_unit("PAKIRANA HRANA I PIĆE")[0] is None
    assert parse_base_unit(None) == (None, None, None)


def test_parse_base_quantity():
    from service.routers.v2 import parse_base_quantity

    assert parse_base_quantity("1,5") == 1.5
    assert parse_base_quantity("0,57") == 0.57
    assert parse_base_quantity("") is None
    assert parse_base_quantity("abc") is None


def test_product_response_carries_unit_fields(client, seeded):
    body = client.get(f"/v2/products/{seeded['town_ean']}/").json()
    assert "unit" in body and "base_quantity" in body
    for ch in body["chains"]:
        assert "unit" in ch and "raw_unit" in ch and "quantity" in ch
        assert "base_quantity" in ch
        assert "unit_price_min" in ch  # the €/kg, €/l number the UI renders


# --------------------------------------------------------------------------
# Demand 4 — reference_price (bazna/sidrena cijena, NN 132/2026)
# --------------------------------------------------------------------------


def test_reference_price_exposed(client, dbq, seeded):
    ean = seeded["anchor_ean"]
    body = client.get(f"/v2/products/{ean}/").json()
    anchored = [ch for ch in body["chains"] if ch["reference_price"] is not None]
    assert anchored, f"no chain exposed reference_price for {ean}"
    for ch in anchored:
        assert ch["reference_price_date"] is not None
    # The API value must be the DB's newest anchor for that chain. Issue #83
    # hardening: several anchor rows can share the newest anchor_price_date
    # with different prices, and both the endpoint (max over unordered rows)
    # and a bare "ORDER BY anchor_price_date DESC LIMIT 1" pick among them
    # arbitrarily — so compare against the TIE SET of DB anchor prices at the
    # newest date, not one arbitrary row. Still falsifiable: a stale or
    # invented price/date is not in the set and fails.
    for ch in anchored:
        rows = dbq(
            """
            SELECT p.anchor_price, p.anchor_price_date
            FROM public.prices p
            JOIN public.chain_products cp ON cp.id = p.chain_product_id
            JOIN public.products pr ON pr.id = cp.product_id
            JOIN public.chains c ON c.id = cp.chain_id
            WHERE pr.ean = $1 AND c.code = $2 AND p.anchor_price IS NOT NULL
            """,
            ean,
            ch["chain"],
        )
        assert rows, "anchor rows vanished between discovery and assertion"
        newest = max(r["anchor_price_date"] for r in rows)
        assert ch["reference_price_date"] == newest.isoformat()
        tie_set = {
            float(r["anchor_price"]) for r in rows if r["anchor_price_date"] == newest
        }
        assert float(ch["reference_price"]) in tie_set


# --------------------------------------------------------------------------
# Demand 2 — town-scoped prices equal SQL-computed town scope, not national
# --------------------------------------------------------------------------


def test_product_detail_town_scoping(client, dbq, seeded):
    ean = seeded["town_ean"]

    national = client.get(f"/v2/products/{ean}/").json()
    town = client.get(f"/v2/products/{ean}/", params={"town": TOWN}).json()

    nat_lidl = next(ch for ch in national["chains"] if ch["chain"] == "lidl")
    town_lidl = next(ch for ch in town["chains"] if ch["chain"] == "lidl")

    # Independent SQL: latest price per store <= today, town vs national.
    exp_nat = dbq(
        """
        WITH latest AS (
            SELECT DISTINCT ON (p.chain_product_id, p.store_id) p.store_id, {eff} AS eff
            FROM public.prices p
            JOIN public.chain_products cp ON cp.id = p.chain_product_id
            JOIN public.products pr ON pr.id = cp.product_id
            JOIN public.chains c ON c.id = cp.chain_id
            WHERE pr.ean = $1 AND c.code = 'lidl' AND p.price_date <= CURRENT_DATE
              AND p.available IS DISTINCT FROM FALSE
            ORDER BY p.chain_product_id, p.store_id, p.price_date DESC)
        SELECT min(eff) AS min_price, max(eff) AS max_price,
               round(avg(eff), 2) AS avg_price, count(*) AS n_stores
        FROM latest
        """.format(eff=EFF),
        ean,
    )[0]
    exp_town = dbq(
        """
        WITH town_stores AS (
            SELECT s.id AS store_id
            FROM cjena.store_town st
            JOIN cjena.towns t ON t.slug = st.town_slug
            JOIN public.chains ch ON ch.code::text = st.chain_code
            JOIN public.stores s ON s.chain_id = ch.id AND s.code::text = st.store_code
            WHERE st.town_slug = $2 AND st.chain_code = 'lidl'),
             latest AS (
            SELECT DISTINCT ON (p.chain_product_id, p.store_id) p.store_id, {eff} AS eff
            FROM public.prices p
            JOIN public.chain_products cp ON cp.id = p.chain_product_id
            JOIN public.products pr ON pr.id = cp.product_id
            JOIN public.chains c ON c.id = cp.chain_id
            WHERE pr.ean = $1 AND c.code = 'lidl' AND p.price_date <= CURRENT_DATE
              AND p.store_id IN (SELECT store_id FROM town_stores)
              AND p.available IS DISTINCT FROM FALSE
            ORDER BY p.chain_product_id, p.store_id, p.price_date DESC)
        SELECT min(eff) AS min_price, max(eff) AS max_price,
               round(avg(eff), 2) AS avg_price, count(*) AS n_stores
        FROM latest
        """.format(eff=EFF),
        ean,
        TOWN,
    )[0]

    assert float(nat_lidl["min_price"]) == float(exp_nat["min_price"])
    assert float(nat_lidl["n_stores"]) == exp_nat["n_stores"]
    assert float(town_lidl["min_price"]) == float(exp_town["min_price"])
    assert town_lidl["n_stores"] == exp_town["n_stores"]
    assert town_lidl["n_stores"] < nat_lidl["n_stores"]  # scoped DOWN to the town

    if seeded["differing_found"]:
        assert float(town_lidl["min_price"]) != float(nat_lidl["min_price"]), (
            "fixture no longer distinguishes town from national scope"
        )


# --------------------------------------------------------------------------
# Search (trigram kept working, public, town-aware)
# --------------------------------------------------------------------------


def test_search_returns_real_shaped_products(client):
    body = client.get("/v2/search/", params={"q": "mlijeko", "limit": 5}).json()
    assert body["products"], "search for 'mlijeko' returned nothing"
    for p in body["products"]:
        assert p["ean"] and p["name"]
        assert p["chains"], f"product {p['ean']} matched but has no priced chain"
        for ch in p["chains"]:
            assert ch["chain_name"]
            if ch["min_price"] is not None:
                assert ch["min_price"] <= ch["avg_price"] <= ch["max_price"]
                assert ch["price_date"] is not None


def test_search_typo_tolerance_and_chain_filter(client):
    a = client.get("/v2/search/", params={"q": "mlijeko", "limit": 5}).json()
    b = client.get("/v2/search/", params={"q": "mljeko", "limit": 5}).json()
    assert {p["ean"] for p in a["products"]} & {p["ean"] for p in b["products"]}

    filtered = client.get(
        "/v2/search/", params={"q": "mlijeko", "chains": "lidl", "limit": 5}
    ).json()
    for p in filtered["products"]:
        assert all(ch["chain"] == "lidl" for ch in p["chains"])


def test_search_town_scope(client, dbq, seeded):
    """Search honours town scope: per-chain n_stores shrinks to the town."""
    ean = seeded["town_ean"]
    name = dbq(
        "SELECT name FROM public.chain_products WHERE product_id = (SELECT id FROM public.products WHERE ean = $1) LIMIT 1",
        ean,
    )[0]["name"]
    q = name.split()[0]
    town_results = client.get(
        "/v2/search/", params={"q": q, "chains": "lidl", "town": TOWN, "limit": 20}
    ).json()["products"]
    assert town_results
    for p in town_results:
        national = client.get(
            f"/v2/products/{p['ean']}", params={"chains": "lidl"}
        ).json()
        assert p["chains"]
        national_stores = sum(ch["n_stores"] for ch in national["chains"])
        assert 0 < sum(ch["n_stores"] for ch in p["chains"]) <= national_stores


# --------------------------------------------------------------------------
# Demand 7 — full product list (sitemap), keyset-paginated and capped
# --------------------------------------------------------------------------


def test_products_list_keyset_pagination(client, dbq):
    total = dbq("SELECT count(*) AS n FROM public.products")[0]["n"]
    p1 = client.get("/v2/products/list/", params={"limit": 10}).json()
    assert len(p1["products"]) == 10
    assert p1["has_more"] is True
    cursor = p1["next_cursor"]
    p2 = client.get("/v2/products/list/", params={"limit": 10, "cursor": cursor}).json()
    ids1 = [p["id"] for p in p1["products"]]
    ids2 = [p["id"] for p in p2["products"]]
    assert ids1 == sorted(ids1) and ids2 == sorted(ids2)
    assert min(ids2) > max(ids1)  # keyset: no overlap, strictly forward
    assert all(p["ean"] for p in p1["products"])

    # Walk far enough to prove full coverage of the table (bounded loop).
    seen = set(ids1) | set(ids2)
    c = cursor
    pages = 2
    while pages < 4000:  # cap: total/10 pages max; hard stop at 4000
        page = client.get(
            "/v2/products/list/", params={"limit": 1000, "cursor": c}
        ).json()
        if not page["products"]:
            break
        seen |= {p["id"] for p in page["products"]}
        c = page["next_cursor"]
        pages += 1
        if not page["has_more"]:
            break
    assert len(seen) == total, f"list covered {len(seen)} of {total} products"


def test_products_list_limit_capped(client):
    assert (
        client.get("/v2/products/list/", params={"limit": 100_000}).status_code == 422
    )


# --------------------------------------------------------------------------
# Demand 6 — freshness per chain
# --------------------------------------------------------------------------


def _resolve_rw_dsn() -> str | None:
    """cjena_rw DSN for the SHARED test DB; password decrypted at runtime,
    never written to a file (same cred pattern as conftest._resolve_ro_dsn
    and tests/test_fold_visibility.py). None when CJENA_V2_TEST_DSN points
    the reads at another DB — the write and read DBs must match."""
    if os.environ.get("CJENA_V2_TEST_DSN"):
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


# Idempotent, monotone seed of cjena.chain_latest_price in the shared test
# DB — the migration 2026-12-08_chain_latest_price.sql's own upsert shape.
# RC5-T7 (issue #291): GET /v2/freshness/ reads that table ONLY (the legacy
# grouped-scan fallback is gone); cjena_api_test was migrated but never
# seeded, so without this seed the endpoint answers the honest empty shape
# and this test would KeyError on 'boso'.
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


@pytest.fixture
def shared_summary_seeded():
    """Ensure cjena_api_test's summary table is seeded before a test reads
    /v2/freshness/ through the shared client (RC5-T7, issue #291)."""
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


def test_freshness_from_fold_runs(client, dbq, shared_summary_seeded):
    body = client.get("/v2/freshness/").json()
    by_chain = {c["chain"]: c for c in body["chains"]}
    folded = dbq(
        """
        SELECT c.code, max(fr.price_date) AS d
        FROM cjena.fold_runs fr JOIN public.chains c ON c.id = fr.chain_id
        WHERE fr.verdict = 'folded' GROUP BY c.code
        """
    )
    assert folded, "no folded fold_runs — was fold_seed.py run?"
    for row in folded:
        assert by_chain[row["code"]]["latest_price_date"] == row["d"].isoformat()
    assert body["latest_price_date"] == max(r["d"].isoformat() for r in folded)
    # Issue #100 gate-unblock: stale_days is defined by the endpoint as
    # (today - latest_price_date).days. Assert that identity against the
    # chain's ACTUAL latest_price_date (already validated against the DB
    # above), so the test stays correct on any run day AND with any folded
    # day newer than the original 2026-12-06 seed in the shared test DB.
    # The old literal == 0 only held on the seed day itself; this removes the
    # calendar coincidence without weakening the assertion.
    lidl_latest = by_chain["lidl"]["latest_price_date"]
    assert lidl_latest is not None, "lidl has no folded day — seed missing?"
    assert (
        by_chain["lidl"]["stale_days"]
        == (dt.date.today() - dt.date.fromisoformat(lidl_latest)).days
    )

    # Contract (lead, 2026-12-06): NO operational state on the exposure
    # surface — verdict/n_stores/ingest fields must not leak to consumers.
    for c in body["chains"]:
        assert "latest_verdict" not in c
        assert "n_stores" not in c
        assert "latest_ingest_status" not in c
    # A chain with no folded day yet reports null (NOT coerced to anything).
    unrolled = [c for c in body["chains"] if c["latest_price_date"] is None]
    assert all(c["stale_days"] is None for c in unrolled)


# --------------------------------------------------------------------------
# Demand 3 — history: daily points + weekly rollup, town and national
# --------------------------------------------------------------------------


def test_history_town_scope_matches_prices(client, dbq, seeded):
    """Town history from folded spans must equal an independent computation
    from public.prices for the same day (the only folded day)."""
    ean = seeded["town_ean"]
    day = DATA_DAY.isoformat()
    # Issue #100 gate-unblock: pin the window to the data day. The endpoint
    # defaults date_to to today and the folded spans are open (valid_to
    # NULL), so on any later "today" the next ISO week leaks into the
    # rollup and the week_start assertions below stop holding. With
    # from/to == DATA_DAY the window is exactly the folded day, on any run
    # date. (The weekly assertions are unchanged, not weakened.)
    body = client.get(
        "/v2/history/", params={"product": ean, "town": TOWN, "from": day, "to": day}
    ).json()
    assert body["scope"] == "town"
    assert body["points"], "town history returned no daily points"
    assert body["weekly"], "town history returned no weekly rollup"

    day_points = [p for p in body["points"] if p["date"] == day]
    assert day_points, f"no point for {day}"

    exp = dbq(
        """
        WITH town_stores AS (
            SELECT s.id AS store_id
            FROM cjena.store_town st
            JOIN cjena.towns t ON t.slug = st.town_slug
            JOIN public.chains ch ON ch.code::text = st.chain_code
            JOIN public.stores s ON s.chain_id = ch.id AND s.code::text = st.store_code
            WHERE st.town_slug = $2)
        SELECT c.code,
               min({eff}) AS min_price, max({eff}) AS max_price,
               round(avg({eff}), 2) AS avg_price,
               count(DISTINCT p.store_id) AS n_stores
        FROM public.prices p
        JOIN public.chain_products cp ON cp.id = p.chain_product_id
        JOIN public.products pr ON pr.id = cp.product_id
        JOIN public.chains c ON c.id = cp.chain_id
        WHERE pr.ean = $1 AND p.price_date = $3
          AND p.store_id IN (SELECT store_id FROM town_stores)
          AND p.available IS DISTINCT FROM FALSE
        GROUP BY c.code
        """.format(eff=EFF),
        ean,
        TOWN,
        DATA_DAY,
    )
    assert exp, "no prices for the fixture on the data day"
    api_by_chain = {p["chain"]: p for p in day_points}
    assert set(api_by_chain) == {r["code"] for r in exp}
    for r in exp:
        p = api_by_chain[r["code"]]
        assert float(p["min_price"]) == float(r["min_price"])
        assert float(p["max_price"]) == float(r["max_price"])
        assert abs(float(p["avg_price"]) - float(r["avg_price"])) < 0.011
        assert p["n_stores"] == r["n_stores"]

    # Weekly rollup: 2026-12-06 is a Sunday, so the whole folded history falls
    # in the ISO week starting Monday 2026-11-30. With one day folded, each
    # chain's weekly row must equal that chain's daily row, and the weekly
    # average is the weighted average over all store-day observations
    # (min-of-mins / max-of-maxs / weighted avg — demand 3).
    wk_by_chain = {(w["chain"], w["week_start"]): w for w in body["weekly"]}
    assert all(w["week_start"] == "2026-11-30" for w in body["weekly"])
    for p in day_points:
        w = wk_by_chain[(p["chain"], "2026-11-30")]
        assert float(w["min_price"]) == float(p["min_price"])
        assert float(w["max_price"]) == float(p["max_price"])
        assert abs(float(w["avg_price"]) - float(p["avg_price"])) < 0.011
        assert w["n_observations"] == p["n_observations"]
        assert w["min_price"] <= w["avg_price"] <= w["max_price"]


def test_history_national_scope(client, dbq, seeded):
    ean = seeded["town_ean"]
    body = client.get("/v2/history/", params={"product": ean}).json()
    assert body["scope"] == "national"
    assert body["points"], "national history returned no daily points"

    # Daily points must equal chain_prices for the data day.
    exp = dbq(
        """
        SELECT c.code, cpr.min_price, cpr.max_price, cpr.avg_price
        FROM public.chain_prices cpr
        JOIN public.chain_products cp ON cp.id = cpr.chain_product_id
        JOIN public.products pr ON pr.id = cp.product_id
        JOIN public.chains c ON c.id = cp.chain_id
        WHERE pr.ean = $1 AND cpr.price_date = $2
        """,
        ean,
        DATA_DAY,
    )
    api_by_chain = {
        p["chain"]: p for p in body["points"] if p["date"] == DATA_DAY.isoformat()
    }
    assert api_by_chain, "no national point for the data day"
    for r in exp:
        if r["code"] in api_by_chain:
            p = api_by_chain[r["code"]]
            assert float(p["min_price"]) <= float(r["min_price"]) + 1e-9
            assert float(p["max_price"]) >= float(r["max_price"]) - 1e-9

    # Weekly rows come from cjena.chain_weekly (weighted avg by construction:
    # compute_chain_weekly averages per-store-day observations from spans).
    exp_weekly = dbq(
        """
        SELECT c.code, cw.week_start, cw.min_price, cw.max_price, cw.avg_price
        FROM cjena.chain_weekly cw
        JOIN public.chains c ON c.id = cw.chain_id
        JOIN public.products pr ON pr.id = cw.product_id
        WHERE pr.ean = $1
        """,
        ean,
    )
    assert exp_weekly, "chain_weekly empty — was compute_chain_weekly run?"
    api_weekly = {(w["chain"], w["week_start"]): w for w in body["weekly"]}
    checked = 0
    for r in exp_weekly:
        key = (r["code"], r["week_start"].isoformat())
        if key in api_weekly:
            w = api_weekly[key]
            assert abs(float(w["avg_price"]) - float(r["avg_price"])) < 0.011
            assert float(w["min_price"]) == float(r["min_price"])
            assert float(w["max_price"]) == float(r["max_price"])
            checked += 1
    assert checked, "no chain_weekly row surfaced through the API"


def test_history_validation(client, seeded):
    ean = seeded["town_ean"]
    # unknown product
    assert (
        client.get("/v2/history/", params={"product": "0000000000000"}).status_code
        == 404
    )
    # unknown town
    assert (
        client.get(
            "/v2/history/", params={"product": ean, "town": "nema-takvog"}
        ).status_code
        == 404
    )
    # range cap
    r = client.get(
        "/v2/history/",
        params={"product": ean, "from": "2020-01-01", "to": "2026-12-06"},
    )
    assert r.status_code == 400
    # from > to
    r = client.get(
        "/v2/history/",
        params={"product": ean, "from": "2026-12-06", "to": "2026-01-01"},
    )
    assert r.status_code == 400
    # chain filter narrows the response
    body = client.get("/v2/history/", params={"product": ean, "chains": "lidl"}).json()
    assert {p["chain"] for p in body["points"]} <= {"lidl"}
