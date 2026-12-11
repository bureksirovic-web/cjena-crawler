"""Regression coverage for issue #169's town-search price-scope replacement.

The old correlated anti-join visited a listing/store's complete price history.
The current-offers projection keeps one latest row per listing/store, avoiding
the lateral probe's per-town-store fan-out while retaining the historical
fallback for an as-of search. This fixture compares both forms on real
PostgreSQL data and pins their public result IDs and order.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from service.db.ro import ReadOnlyDatabase
from service.ratelimit import SlidingWindowRateLimiter
from service.routers import v2
from tests._db_provision import (
    _pg,
    deprovision,
    load_current_store_prices,
    provision_scratch,
)

DATE = "2026-12-10"
STAPLES = (
    "mlijeko",
    "kruh",
    "jaja",
    "ulje",
    "sol",
    "secer",
    "brasno",
    "riza",
    "tjestenina",
    "kava",
)
TOWNS = ("djakovo", "zagreb")
_UNAVAILABLE_EAN = "1690000000011"
_NULL_EFFECTIVE_EAN = "1690000000012"

# Fixture contract pinned by the PR #238 review (finding 2): every staple
# resolves to exactly one payable product per town.  The EAN is
# '16900000000' || product id in _SEED; product ids 11 (unavailable latest
# row) and 12 (NULL effective price) are the exclusion cases and must never
# appear in any result list.  Asserting the exact expected list — not merely
# a nonempty one — makes a wrong fixture (missing product, wrong town scope,
# or a query matching an unrelated product) fail instead of pass.
_EXPECTED_EAN = {
    "mlijeko": "169000000001",
    "kruh": "169000000002",
    "jaja": "169000000003",
    "ulje": "169000000004",
    "sol": "169000000005",
    "secer": "169000000006",
    "brasno": "169000000007",
    "riza": "169000000008",
    "tjestenina": "169000000009",
    "kava": "1690000000010",
}

# Kept only to prove semantic parity during the migration from the old query
# shape. It deliberately mirrors the pre-#169 SQL, including the
# availability-insensitive newer-row check.
_LEGACY_PRICE_SCOPE = """
        FROM public.prices p
        WHERE p.chain_product_id = cp.id
          AND p.store_id = ANY({stores}::int[])
          AND p.price_date <= {date}::date
          AND ({unavailable}::bool OR p.available IS DISTINCT FROM FALSE)
          AND {eff} IS NOT NULL
          AND NOT EXISTS (
              SELECT 1 FROM public.prices newer
              WHERE newer.chain_product_id = p.chain_product_id
                AND newer.store_id = p.store_id
                AND newer.price_date > p.price_date
                AND newer.price_date <= {date}::date
          )
"""

_SEED = """
INSERT INTO cjena.towns(slug, name)
VALUES ('djakovo', 'Đakovo'), ('zagreb', 'Zagreb');

INSERT INTO chains(code) VALUES ('speed169');
INSERT INTO stores(chain_id, code)
SELECT c.id, store.code
FROM chains c CROSS JOIN (VALUES ('DJAKOVO'), ('ZAGREB')) AS store(code)
WHERE c.code = 'speed169';

INSERT INTO cjena.store_town
    (store_key, chain_code, store_code, town_slug, method, confidence)
VALUES ('speed169:DJAKOVO', 'speed169', 'DJAKOVO', 'djakovo', 'manual', 1),
       ('speed169:ZAGREB', 'speed169', 'ZAGREB', 'zagreb', 'manual', 1);

INSERT INTO products(ean, name)
SELECT '16900000000' || item.id, item.name
FROM (VALUES
    (1, 'MLIJEKO 1 L'), (2, 'KRUH 500 G'), (3, 'JAJA 10 KOM'),
    (4, 'ULJE 1 L'), (5, 'SOL 1 KG'), (6, 'ŠEĆER 1 KG'),
    (7, 'BRAŠNO 1 KG'), (8, 'RIŽA 1 KG'), (9, 'TJESTENINA 500 G'),
    (10, 'KAVA 500 G'),
    (11, 'MLIJEKO STARA CIJENA'),
    (12, 'KRUH STARA CIJENA')
) AS item(id, name);

INSERT INTO chain_products(chain_id, product_id, code, name)
SELECT c.id, p.id, 'speed169-' || p.id, p.name
FROM chains c CROSS JOIN products p
WHERE c.code = 'speed169' AND p.ean LIKE '16900000000%';

-- Ninety daily rows make the pre-fix anti-join inspect history. The projection
-- maintains one current row per listing/store and uses its bounded historical
-- fallback only for as-of requests before that current row.
INSERT INTO prices(chain_product_id, store_id, price_date, regular_price, available)
SELECT cp.id, s.id, day::date, 1.00 + cp.id / 100.0, TRUE
FROM chain_products cp
JOIN stores s ON s.chain_id = cp.chain_id
CROSS JOIN generate_series(DATE '2026-09-12', DATE '2026-12-10', INTERVAL '1 day') day
WHERE cp.code LIKE 'speed169-%';

-- The latest row is authoritative. Neither form may revive the preceding
-- payable row when that latest row is unavailable or lacks an effective price.
UPDATE prices p
SET available = FALSE
FROM chain_products cp
WHERE cp.id = p.chain_product_id
  AND cp.code = 'speed169-11'
  AND p.price_date = DATE '2026-12-10';

-- Production regular_price is NOT NULL. Dropping that check only in this
-- scratch fixture lets us exercise the defensive effective-price predicate.
ALTER TABLE prices ALTER COLUMN regular_price DROP NOT NULL;
ALTER TABLE cjena.current_store_prices ALTER COLUMN regular_price DROP NOT NULL;
UPDATE prices p
SET regular_price = NULL, special_price = NULL
FROM chain_products cp
WHERE cp.id = p.chain_product_id
  AND cp.code = 'speed169-12'
  AND p.price_date = DATE '2026-12-10';
"""


@pytest.fixture(scope="module")
def speed_db():
    provision = provision_scratch(with_schema=True)
    try:
        schema = Path(__file__).parents[1] / "service/db/cjena_schema.sql"
        _pg(schema.read_text(), database=provision.database)
        # cjena_schema.sql recreates the cjena schema, so restore the
        # current-offers table and its maintenance triggers before seeding.
        load_current_store_prices(provision.database)
        _pg(_SEED, database=provision.database)
        _pg(
            f"GRANT USAGE ON SCHEMA public, cjena TO {provision.role};"
            f"GRANT SELECT ON ALL TABLES IN SCHEMA public, cjena TO {provision.role}",
            database=provision.database,
        )
        yield provision.dsn
    finally:
        deprovision(provision)


@pytest.fixture
def api(speed_db, monkeypatch):
    db = ReadOnlyDatabase(speed_db, min_size=1, max_size=1)
    monkeypatch.setattr(v2, "_v2db", lambda: db)
    monkeypatch.setattr(v2, "_limiter", SlidingWindowRateLimiter(10_000))

    @asynccontextmanager
    async def lifespan(_app):
        await db.connect()
        try:
            yield
        finally:
            await db.close()

    app = FastAPI(lifespan=lifespan)
    app.include_router(v2.router, prefix="/v2")
    with TestClient(app) as client:
        yield client


def _snapshot(client: TestClient) -> dict[tuple[str, str], list[str]]:
    results: dict[tuple[str, str], list[str]] = {}
    for town in TOWNS:
        for query in STAPLES:
            response = client.get(
                "/v2/search/",
                params={"q": query, "town": town, "date": DATE, "limit": 24},
            )
            assert response.status_code == 200, response.text
            # EAN is the public, stable product identifier. Its list order is
            # precisely the result order exposed by the endpoint.
            results[(town, query)] = [p["ean"] for p in response.json()["products"]]
    return results


def test_169_scope_uses_current_offers_projection():
    """Always-run guard; the result-matrix test below needs PostgreSQL."""
    optimized_scope = v2._SEARCH_PRICE_SCOPE_SQL
    assert "FROM cjena.current_store_prices p" in optimized_scope
    assert "{offer}" in optimized_scope
    assert "p.store_id = ANY({stores}::int[])" in optimized_scope
    assert "public.prices" not in optimized_scope
    assert "NOT EXISTS" not in optimized_scope


def test_169_projection_scope_preserves_all_staple_town_result_ids_and_order(
    api, monkeypatch
):
    optimized_scope = v2._SEARCH_PRICE_SCOPE_SQL
    monkeypatch.setattr(v2, "_SEARCH_PRICE_SCOPE_SQL", _LEGACY_PRICE_SCOPE)
    before = _snapshot(api)

    monkeypatch.setattr(v2, "_SEARCH_PRICE_SCOPE_SQL", optimized_scope)
    after = _snapshot(api)

    assert len(before) == 20
    # Pin the expected fixture contract before comparing query shapes: each
    # (town, staple) must return exactly its own product's EAN, in order.
    # A nonempty-list assertion alone would pass when the fixture is wrong
    # (product missing) or when every query returns the same unrelated
    # product (PR #238 review finding 2).
    for town in TOWNS:
        for query in STAPLES:
            expected = [_EXPECTED_EAN[query]]
            assert before[(town, query)] == expected, (
                f"{town}/{query}: expected {expected}, got {before[(town, query)]}"
            )
        # The two exclusion cases: the latest row is authoritative, so the
        # product whose latest row is unavailable and the one whose latest
        # row has no effective price must not appear, even though older
        # payable rows exist in the fixture.
        assert _UNAVAILABLE_EAN not in before[(town, "mlijeko")]
        assert _NULL_EFFECTIVE_EAN not in before[(town, "kruh")]
    assert after == before
