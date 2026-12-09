"""Regression coverage for issue #169's town-search price-scope probe.

The old correlated anti-join visited a listing/store's complete price history
to discover its latest row.  This fixture keeps the same 20 town/staple
requests on both query forms and asserts that the lateral newest-row probe is
result-identical.  It uses a real PostgreSQL scratch database; a mocked query
would not exercise the unique prices access path or latest-availability rule.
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
from tests._db_provision import _pg, deprovision, provision_scratch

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

-- Ninety daily rows make the pre-fix anti-join inspect history while the
-- optimized form performs one reverse index probe per scoped store.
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


def test_169_scope_uses_latest_row_lateral_probe():
    """Always-run guard; the result-matrix test below needs PostgreSQL."""
    optimized_scope = v2._SEARCH_PRICE_SCOPE_SQL
    assert "CROSS JOIN LATERAL" in optimized_scope
    assert "ORDER BY candidate.price_date DESC" in optimized_scope
    assert "LIMIT 1" in optimized_scope
    assert "NOT EXISTS" not in optimized_scope


def test_169_lateral_scope_preserves_all_staple_town_result_ids_and_order(
    api, monkeypatch
):
    optimized_scope = v2._SEARCH_PRICE_SCOPE_SQL
    monkeypatch.setattr(v2, "_SEARCH_PRICE_SCOPE_SQL", _LEGACY_PRICE_SCOPE)
    before = _snapshot(api)

    monkeypatch.setattr(v2, "_SEARCH_PRICE_SCOPE_SQL", optimized_scope)
    after = _snapshot(api)

    assert len(before) == 20
    assert all(ids for ids in before.values())
    for town in TOWNS:
        assert _UNAVAILABLE_EAN not in before[(town, "mlijeko")]
        assert _NULL_EFFECTIVE_EAN not in before[(town, "kruh")]
    assert after == before
