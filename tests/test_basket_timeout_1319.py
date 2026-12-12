"""Typed basket eligibility must only probe requested stores in the listing's chain."""

import asyncio
import datetime as dt
import os
import re

import pytest

from service.db.ro import ReadOnlyDatabase
from service.routers import v2

AS_OF = dt.date(2026, 12, 11)
CHAIN_SCOPE = (
    "p.store_id = ANY((SELECT scoped.store_ids FROM search_stores AS scoped "
    "WHERE scoped.chain_id = cp.chain_id)::int[])"
)


@pytest.mark.parametrize("query", ["secer", "jaja", "kava"])
@pytest.mark.parametrize("fuzzy", [False, True])
def test_typed_listing_price_probe_uses_only_chain_local_store_ids(
    monkeypatch, query, fuzzy
):
    calls = []

    class Reader:
        async def fetch(self, sql, *args, **config):
            calls.append((" ".join(sql.split()), args))
            return []

    monkeypatch.setattr(v2, "_v2db", Reader)
    patterns = (query, query)

    async def lookup():
        for stores in ([2, 1, 2], list(range(1, 818)), []):
            result = await v2._search_matched_product_ids(
                query,
                20,
                None,
                fuzzy,
                store_ids=stores,
                price_date=AS_OF,
                basket_patterns=patterns,
            )
            assert result == []

    asyncio.run(lookup())
    assert len(calls) == 2, "empty store scope must avoid the database"
    (small_sql, small_args), (wide_sql, wide_args) = calls
    assert small_sql == wide_sql
    assert small_args[:-3] == wide_args[:-3]
    assert len(small_args) == len(wide_args)
    assert small_args[-3:] == ([2, 1, 2], AS_OF, False)
    assert wide_args[-3:] == (list(range(1, 818)), AS_OF, False)
    town_parameter = f"${len(small_args) - 2}"
    assert f"WHERE id = ANY({town_parameter}::int[]) GROUP BY chain_id" in small_sql
    assert CHAIN_SCOPE in small_sql
    assert len(re.findall(re.escape(town_parameter) + r"(?!\d)", small_sql)) == 1


@pytest.mark.parametrize("fuzzy", [False, True])
def test_ordinary_search_and_rebased_staple_queries_keep_existing_scope(fuzzy):
    sql, args = v2._search_match_sql(
        "kava", 20, None, fuzzy, scoped=True, basket_patterns=None, ranked=False
    )
    store_bind = f"${len(args) + 1}"
    assert f"WHERE id = ANY({store_bind}::int[])" in sql
    assert f"p.store_id = ANY({store_bind}::int[])" in sql
    assert CHAIN_SCOPE not in " ".join(sql.split())

    batch_args = ["town", AS_OF, 15, 30, 200]
    batch = v2._staple_candidate_sql(1, "kava", batch_args)
    assert "unnest(scope.store_ids)" in batch
    assert CHAIN_SCOPE not in " ".join(batch.split())
    assert {6, len(batch_args)} <= {int(n) for n in re.findall(r"\$(\d+)", batch)}


# The false cross-chain row is intentional: public.prices identifies a
# listing and store independently, so the query must enforce chain membership.
CI_SEED = """
INSERT INTO public.chains(id, code) VALUES (31, 'fixture-a'), (32, 'fixture-b');
INSERT INTO public.stores(id, chain_id, code)
VALUES (11, 31, 'local-a'), (12, 31, 'outside-a'),
       (21, 32, 'local-b'), (22, 32, 'empty-b');
INSERT INTO public.products(id, ean, name)
SELECT id, '13190000' || id, 'Kava mljevena'
FROM generate_series(701, 706) AS ids(id);
INSERT INTO public.chain_products(id, chain_id, product_id, code, name)
SELECT id + 100, CASE WHEN id = 706 THEN 32 ELSE 31 END,
       id, 'fixture-' || id, name
FROM public.products WHERE id BETWEEN 701 AND 706;
INSERT INTO public.prices
    (chain_product_id, store_id, price_date, regular_price, available)
VALUES
    (801, 11, DATE '2026-12-10', 2.01, TRUE),
    (801, 11, DATE '2026-12-11', 2.02, FALSE),
    (801, 11, DATE '2026-12-12', 2.03, TRUE),
    (802, 11, DATE '2026-12-10', 3.01, TRUE),
    (802, 11, DATE '2026-12-11', 3.02, FALSE),
    (803, 21, DATE '2026-12-10', 0.01, TRUE),
    (804, 12, DATE '2026-12-10', 0.02, TRUE),
    (805, 11, DATE '2026-12-10', 0.03, TRUE),
    (806, 21, DATE '2026-12-10', 4.01, NULL);
-- Even a historical quote must not resurrect a missing projection pair.
DELETE FROM cjena.current_store_prices WHERE chain_product_id = 805;
"""


def test_typed_candidate_history_and_store_intersection_on_ci(monkeypatch):
    if not os.environ.get("CJENA_CI_DSN"):
        pytest.skip("requires the isolated CI PostgreSQL service")
    from tests._db_provision import (
        _pg,
        deprovision,
        provision_scratch,
        reload_cjena_schema,
    )

    provision = provision_scratch(with_schema=True)
    try:
        reload_cjena_schema(provision)
        _pg(
            CI_SEED
            + f"GRANT SELECT ON ALL TABLES IN SCHEMA public, cjena TO {provision.role};",
            database=provision.database,
        )
        reader = ReadOnlyDatabase(provision.dsn, min_size=1, max_size=1)
        monkeypatch.setattr(v2, "_v2db", lambda: reader)

        async def lookup():
            await reader.connect()
            try:
                for day, expected in (
                    (dt.date(2026, 12, 9), set()),
                    (AS_OF - dt.timedelta(days=1), {701, 702, 706}),
                    (AS_OF, {706}),
                    (AS_OF + dt.timedelta(days=1), {701, 706}),
                ):
                    result = await v2._search_matched_product_ids(
                        "kava",
                        20,
                        None,
                        False,
                        store_ids=[11, 21, 11, 22],
                        price_date=day,
                        basket_patterns=("kava", "kava"),
                    )
                    assert {product for product, _ in result} == expected, day
                result = await v2._search_matched_product_ids(
                    "kava",
                    20,
                    None,
                    False,
                    store_ids=[11, 21, 22],
                    price_date=AS_OF,
                    include_unavailable=True,
                    basket_patterns=("kava", "kava"),
                )
                assert {product for product, _ in result} == {701, 702, 706}
                result = await v2._search_matched_product_ids(
                    "kava",
                    20,
                    [32],
                    False,
                    store_ids=[11, 22],
                    price_date=AS_OF,
                    basket_patterns=("kava", "kava"),
                )
                assert result == []
            finally:
                await reader.close()

        asyncio.run(lookup())
    finally:
        deprovision(provision)
