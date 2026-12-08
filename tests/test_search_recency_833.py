"""cjena-hr #833 (S3): town-scoped search must rank fresh prices above stale.

Issue: within a name-match tier the town-scoped ranking ordered results by
price ascending with no freshness factor, so a 2026-10-31 price outranked a
2026-12-06 price of the same product. Measured live 2026-12-08 on the demo
(Pag, q=mlijeko&town=pag): #1 SNIŽENO MLIJEKO 0,13 € (2026-10-31) and
#2 MLIJEKO 0,2 ZB 0,66 € (2026-10-31) sat above #3 MEGA 0,71 € (2026-12-06)
— while the page banner claimed "Podaci od 06.12.2026.".

Fix (service/routers/v2.py): a recency factor inside the #128 tier key.
Within the priced-in-town tier, a row whose freshest priced price_date is
more than _RECENCY_FRESH_WINDOW_DAYS (14) days older than the newest priced
price_date observed in the result set demotes below the fresher same-tier
rows; the price order is preserved inside each freshness group. The change
is a POST-SORT addition only: no SQL change, no DB round-trips (the #128
criterion-4 property), LIMIT membership unchanged, town-absent searches
byte-identical, tier and accessory demotion still win over recency.

Test layers:
1. Unit: the tier key over dated payloads — no DB.
2. E2E on a private scratch database (per-run role via
   tests/_db_provision.py, CJENA_REQUIRE_DB=1 fails closed when postgres is
   unreachable): the issue shape seeded — a town with mixed-date prices
   where the stale-cheapest row must not outrank fresh rows. The live cjena
   DB is never touched (scratch DSN only; the national probe below runs on
   the same scratch database).

Run:
    CJENA_REQUIRE_DB=1 uv run --frozen pytest tests/test_search_recency_833.py -v
"""

from __future__ import annotations

import asyncio
import datetime as dt
import subprocess
from contextlib import asynccontextmanager
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from service.db.ro import ReadOnlyDatabase
from tests._db_provision import deprovision, provision_scratch, require_local_postgres

# --------------------------------------------------------------------------
# 1. Unit: the recency factor inside the tier key (pure functions, no DB)
# --------------------------------------------------------------------------

FRESH_DATE = dt.date(2026, 12, 6)  # the issue's "current data" date
STALE_DATE = dt.date(2026, 10, 31)  # the issue's 5-week-old clearance date


def _payload(name: str, price: float | None, price_date: dt.date | None = None) -> dict:
    """A product payload shaped like _build_products_response output: one
    chain row when priced (min_price set), optionally carrying price_date."""
    chains: list[dict[str, Any]] = []
    if price is not None:
        row: dict[str, Any] = {"n_stores": 1, "min_price": price}
        if price_date is not None:
            row["price_date"] = price_date.isoformat()
        chains = [row]
    return {"name": name, "chains": chains}


def test_fresh_row_outranks_stale_row_same_tier():
    """The issue's acceptance shape (unit level): for a town with mixed-date
    prices, the 2026-12-06 row outranks the 2026-10-31 row of the same tier
    — even though the stale row is CHEAPER. Falsifiable: without the recency
    factor the price-ascending order puts the stale row first."""
    from service.routers.v2 import _apply_town_relevance_tiering

    rows = [
        _payload("SNIŽENO MLIJEKO", 0.13, STALE_DATE),  # stale, cheapest
        _payload("MLIJEKO 0,2 ZB", 0.71, FRESH_DATE),  # fresh, pricier
    ]
    out = _apply_town_relevance_tiering(rows)
    assert [p["name"] for p in out] == ["MLIJEKO 0,2 ZB", "SNIŽENO MLIJEKO"]


def test_price_order_preserved_within_freshness_groups():
    """Recency groups first; the #218 price order is preserved INSIDE each
    group (cheapest fresh above priciest fresh, cheapest stale above
    priciest stale)."""
    from service.routers.v2 import _apply_town_relevance_tiering

    rows = [
        _payload("FRESH EXPENSIVE", 0.90, FRESH_DATE),
        _payload("FRESH CHEAP", 0.50, dt.date(2026, 12, 5)),
        _payload("STALE EXPENSIVE", 2.00, dt.date(2026, 10, 15)),
        _payload("STALE CHEAP", 0.13, STALE_DATE),
    ]
    out = _apply_town_relevance_tiering(rows)
    assert [p["name"] for p in out] == [
        "FRESH CHEAP",
        "FRESH EXPENSIVE",
        "STALE CHEAP",
        "STALE EXPENSIVE",
    ]


def test_window_boundary_exactly_14_days_fresh_15_days_stale():
    """The window boundary: age == _RECENCY_FRESH_WINDOW_DAYS is fresh
    ("within N days"), age == N+1 demotes. A 15-day-old row ranks below a
    same-tier fresh row however cheaper it is."""
    from service.routers.v2 import (
        _RECENCY_FRESH_WINDOW_DAYS,
        _apply_town_relevance_tiering,
        _payload_recency_stale,
    )

    assert _RECENCY_FRESH_WINDOW_DAYS == 14
    # Boundary on the helper: 14 days old = fresh, 15 = stale, same day = fresh.
    assert not _payload_recency_stale(
        _payload("X", 1.0, dt.date(2026, 11, 22)), FRESH_DATE
    )  # exactly 14 days
    assert _payload_recency_stale(
        _payload("X", 1.0, dt.date(2026, 11, 21)), FRESH_DATE
    )  # 15 days
    assert not _payload_recency_stale(_payload("X", 1.0, FRESH_DATE), FRESH_DATE)
    # And at the ranking level: the boundary-stale row sinks below the fresh
    # reference row despite being 90x cheaper.
    rows = [
        _payload("STALE CHEAP 15D", 0.10, dt.date(2026, 11, 21)),
        _payload("FRESH PRICEY", 9.00, FRESH_DATE),
    ]
    out = _apply_town_relevance_tiering(rows)
    assert [p["name"] for p in out] == ["FRESH PRICEY", "STALE CHEAP 15D"]


def test_undated_priced_rows_not_demoted():
    """A priced row without a price_date (impossible in the production
    schema — prices.price_date is NOT NULL — but possible in synthetic
    payloads) is NOT demoted: the issue demotes rows with a provable age
    over the window, and an unprovable age is not stale. This also keeps the
    pre-#833 undated-payload behaviour of the #128 unit tests intact."""
    from service.routers.v2 import _apply_town_relevance_tiering

    # All undated -> pure price order (pre-#833 behaviour).
    rows = [_payload("CHEAP", 0.44), _payload("PRICEY", 9.99)]
    out = _apply_town_relevance_tiering(rows)
    assert [p["name"] for p in out] == ["CHEAP", "PRICEY"]

    # Mixed: the undated row stays in the fresh group (price order inside),
    # the dated stale row sinks below both.
    rows = [
        _payload("UNDATED CHEAP", 0.50),
        _payload("DATED PRICEY", 9.00, FRESH_DATE),
        _payload("DATED STALE", 1.00, dt.date(2026, 10, 1)),
    ]
    out = _apply_town_relevance_tiering(rows)
    assert [p["name"] for p in out] == [
        "UNDATED CHEAP",
        "DATED PRICEY",
        "DATED STALE",
    ]


def test_uniform_dates_keep_pre833_order():
    """A town whose prices are uniformly old keeps its pre-#833 ordering:
    every row is fresh relative to the newest observed date, so nothing
    demotes and the price order stands (no false demotion wave)."""
    from service.routers.v2 import _apply_town_relevance_tiering

    same = dt.date(2026, 10, 31)
    rows = [
        _payload("A", 2.00, same),
        _payload("B", 0.13, same),
        _payload("C", 1.00, same),
    ]
    out = _apply_town_relevance_tiering(rows)
    assert [p["name"] for p in out] == ["B", "C", "A"]  # price order intact


def test_tier_and_demotion_still_win_over_recency():
    """Key order: accessory demotion (#128/#218, #803) and the price tier
    (#128) still win over recency — a demoted fresh row (a milk JUG for
    q=mlijeko) sinks below BOTH a stale non-demoted priced row AND an
    unpriced non-demoted one; recency only groups within a demotion group.
    (#803 key order: demotion first, then priced-above-unpriced, then
    freshness — measured 2026-12-08, :3210 demo, q=jaja&town=pazin.)"""
    from service.routers.v2 import _apply_town_relevance_tiering

    rows = [
        _payload("VRČ ZA MLIJEKO", 3.50, FRESH_DATE),  # fresh but demoted
        _payload("MLIJEKO", 1.68, dt.date(2026, 10, 1)),  # stale, not demoted
        _payload("MLIJEKO UNPRICED", None),  # unpriced, not demoted
    ]
    out = _apply_town_relevance_tiering(rows, "mlijeko")
    assert [p["name"] for p in out] == [
        "MLIJEKO",  # non-demoted priced (stale, but demotion wins over recency)
        "MLIJEKO UNPRICED",  # non-demoted unpriced
        "VRČ ZA MLIJEKO",  # demoted sinks below every non-demoted row
    ]


def test_recency_sort_is_a_pure_permutation_and_deterministic():
    """The post-sort reorders, never adds or drops (LIMIT membership is
    byte-identical to the untiered query), and repeated calls on the same
    input produce the same order (no clock or dict-order dependence)."""
    from service.routers.v2 import _apply_town_relevance_tiering

    rows = [
        _payload("A", 5.0, STALE_DATE),
        _payload("B", None),
        _payload("C", 0.44, FRESH_DATE),
        _payload("D", None),
        _payload("E", 1.0, dt.date(2026, 11, 20)),
    ]
    out1 = _apply_town_relevance_tiering(rows, "q")
    out2 = _apply_town_relevance_tiering(rows, "q")
    assert [id(p) for p in out1] == [id(p) for p in out2]
    assert sorted(id(p) for p in out1) == sorted(id(p) for p in rows)
    assert len(out1) == len(rows)


# --------------------------------------------------------------------------
# 2. E2E on a private scratch database: the issue shape, end to end
# --------------------------------------------------------------------------

TOWN_SLUG = "pag"  # the issue's town; synthetic seed, scratch DB only
TOWN_NAME = "Pag"
QUERY_DATE = dt.date(2026, 12, 8)  # the issue's audit date; pinned, no clock

# The seeded scenario (synthetic public-shaped data; the live cjena DB is
# never touched). Each item: EAN, chain, store, chain-product name, price,
# price_date. A is the issue's stale-cheapest #1; B the fresh 2026-12-06
# row that must outrank it; C fresh and cheaper than B (price order inside
# the fresh group); D stale and pricier (price order inside the stale
# group); E unpriced (tier 1 — the #128 tier signal must still hold).
ITEMS = [
    ("0000000008331", "lidl", "s833-lidl", "SNIŽENO MLIJEKO", "0.13", "2026-10-31"),
    ("0000000008332", "spar", "s833-spar", "MLIJEKO 0,2 ZB", "0.71", "2026-12-06"),
    ("0000000008333", "lidl", "s833-lidl", "MLIJEKO C 1L", "0.50", "2026-12-05"),
    ("0000000008334", "spar", "s833-spar", "MLIJEKO D 2L", "2.00", "2026-10-15"),
    ("0000000008335", "lidl", "s833-lidl", "MLIJEKO E", None, None),
]

# Expected town-scoped order after the fix: fresh group by price (C 0.50,
# B 0.71), then stale group by price (A 0.13, D 2.00), then unpriced (E).
# Pre-fix the order was price-ascending over ALL priced rows: A, C, B, D —
# so every assertion below is falsifiable by dropping the recency factor.
EXPECTED_TOWN_ORDER = [
    "MLIJEKO C 1L",
    "MLIJEKO 0,2 ZB",
    "SNIŽENO MLIJEKO",
    "MLIJEKO D 2L",
    "MLIJEKO E",
]


def _pg_superuser(sql: str, database: str) -> None:
    """Run SQL as the postgres superuser via sudo; fail loudly on error."""
    cmd = [
        "sudo",
        "-n",
        "-u",
        "postgres",
        "psql",
        "-d",
        database,
        "-v",
        "ON_ERROR_STOP=1",
        "-tAc",
        sql,
    ]
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
    assert r.returncode == 0, f"seed SQL failed: {r.stderr}"


def _seed_scratch_db(provision: Any) -> None:
    """Seed the #833 scenario into the scratch DB.

    public.chains/stores/products/chain_products/prices come from the real
    psql.sql schema (applied by provision_scratch). cjena.towns /
    cjena.store_town / cjena.v_store_town are minimal stand-ins carrying
    only the columns the router queries (same approach as
    tests/test_compare618_basket.py); v_store_town is the view
    _town_store_ids reads, created here over the seeded mapping.
    """
    role = provision.role
    chain_rows = ", ".join(f"('{c}')" for c in ("lidl", "spar"))
    store_rows = ", ".join(
        f"((SELECT id FROM public.chains WHERE code = '{c}'), 's833-{tag}', "
        f"'Seed store {tag}', 'Pag')"
        for c, tag in (("lidl", "lidl"), ("spar", "spar"))
    )
    product_rows = ", ".join(f"('{ean}', NULL, NULL, 1.0, 'kom')" for ean, *_ in ITEMS)
    cp_rows = ", ".join(
        f"((SELECT id FROM public.chains WHERE code = '{chain}'), "
        f"(SELECT id FROM public.products WHERE ean = '{ean}'), "
        f"'CP833-{ean[-1]}', '{name}', 'L', '1')"
        for ean, chain, _store, name, _price, _date in ITEMS
    )
    price_rows = ", ".join(
        f"((SELECT id FROM public.chain_products WHERE code = 'CP833-{ean[-1]}'), "
        f"(SELECT id FROM public.stores WHERE code = '{store}'), "
        f"'{date}', {price}, TRUE)"
        for ean, _chain, store, _name, price, date in ITEMS
        if price is not None
    )
    mapping_rows = ", ".join(
        f"('{chain}:s833-{tag}', '{TOWN_SLUG}', '{chain}', 's833-{tag}')"
        for chain, tag in (("lidl", "lidl"), ("spar", "spar"))
    )
    sql = f"""
CREATE SCHEMA IF NOT EXISTS cjena;
CREATE TABLE IF NOT EXISTS cjena.towns (
    id SERIAL PRIMARY KEY,
    slug VARCHAR(100) UNIQUE NOT NULL,
    name VARCHAR(255),
    municipality VARCHAR(255),
    county VARCHAR(255),
    lat DOUBLE PRECISION,
    lon DOUBLE PRECISION
);
CREATE TABLE IF NOT EXISTS cjena.store_town (
    store_key VARCHAR(255) PRIMARY KEY,
    town_slug VARCHAR(100) NOT NULL,
    chain_code VARCHAR(50),
    store_code VARCHAR(100),
    address VARCHAR(255),
    city VARCHAR(100),
    zipcode VARCHAR(20),
    lat DOUBLE PRECISION,
    lon DOUBLE PRECISION
);
CREATE VIEW cjena.v_store_town AS
    SELECT s.id AS store_id, t.id AS town_id
    FROM cjena.store_town st
    JOIN cjena.towns t ON t.slug = st.town_slug
    LEFT JOIN public.chains ch ON ch.code::text = st.chain_code
    LEFT JOIN public.stores s
      ON s.chain_id = ch.id AND s.code::text = st.store_code;
INSERT INTO public.chains (code) VALUES {chain_rows}
    ON CONFLICT (code) DO NOTHING;
INSERT INTO public.stores (chain_id, code, address, city) VALUES {store_rows};
INSERT INTO public.products (ean, brand, name, quantity, unit) VALUES {product_rows};
INSERT INTO public.chain_products (chain_id, product_id, code, name, unit, quantity)
    VALUES {cp_rows};
INSERT INTO public.prices (chain_product_id, store_id, price_date, regular_price, available)
    VALUES {price_rows};
INSERT INTO cjena.towns (slug, name, lat, lon)
    VALUES ('{TOWN_SLUG}', '{TOWN_NAME}', 44.49, 15.10);
INSERT INTO cjena.store_town (store_key, town_slug, chain_code, store_code)
    VALUES {mapping_rows};
GRANT USAGE ON SCHEMA cjena TO {role};
GRANT USAGE ON SCHEMA public TO {role};
GRANT SELECT ON ALL TABLES IN SCHEMA cjena TO {role};
GRANT SELECT ON ALL TABLES IN SCHEMA public TO {role};
"""
    _pg_superuser(sql, provision.database)


@pytest.fixture(scope="module")
def seeded_pg():
    """Scratch DB with the real schema + the #833 scenario seeded."""
    require_local_postgres()
    provision = provision_scratch(with_schema=True)
    try:
        _seed_scratch_db(provision)
        yield provision
    finally:
        deprovision(provision)


@pytest.fixture
def seeded_client(seeded_pg, monkeypatch):
    """TestClient whose v2 pool is a real ReadOnlyDatabase on the scratch
    DB (same wiring as tests/test_compare618_basket.py)."""
    import service.routers.v2 as v2mod
    from service.config import settings
    from service.ratelimit import SlidingWindowRateLimiter

    db = ReadOnlyDatabase(seeded_pg.dsn, min_size=1, max_size=2)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        await db.connect()
        try:
            yield
        finally:
            await db.close()

    monkeypatch.setattr(v2mod, "_limiter", SlidingWindowRateLimiter(1_000_000))
    monkeypatch.setattr(settings, "get_v2_db", lambda: db)
    app = FastAPI(lifespan=lifespan)
    app.include_router(v2mod.router, prefix="/v2")
    with TestClient(app) as client:
        yield client


def _search(client: TestClient, **params) -> dict:
    r = client.get(
        "/v2/search/",
        params={"q": "mlijeko", "date": QUERY_DATE.isoformat(), **params},
    )
    assert r.status_code == 200, r.text
    return r.json()


def test_fresh_outranks_stale_in_town_search(seeded_client):
    """The issue reproduction, end to end: for a town with mixed-date
    prices, the fresh (2026-12-06) row outranks the stale (2026-10-31) row
    of the same tier — even though the stale row is cheaper. Falsifiable:
    pre-fix the stale-cheapest row led the page."""
    body = _search(seeded_client, town=TOWN_SLUG)
    products = body["products"]
    names = [p["name"] for p in products]
    assert names == EXPECTED_TOWN_ORDER, names

    # The issue's exact acceptance shape: the 2026-12-06 row outranks the
    # 2026-10-31 row, both in the priced tier.
    by_name = {p["name"]: p for p in products}
    fresh = by_name["MLIJEKO 0,2 ZB"]
    stale = by_name["SNIŽENO MLIJEKO"]
    assert names.index("MLIJEKO 0,2 ZB") < names.index("SNIŽENO MLIJEKO")
    # Both are tier 0 (priced in town) — same tier, the demotion is pure
    # recency, not the #128 priced/unpriced tier.
    assert any(ch["min_price"] is not None for ch in fresh["chains"])
    assert any(ch["min_price"] is not None for ch in stale["chains"])
    # The dates the ranking keys off are the seeded ones (payload honesty).
    assert any(ch["price_date"] == "2026-12-06" for ch in fresh["chains"])
    assert any(ch["price_date"] == "2026-10-31" for ch in stale["chains"])
    # The stale row is still returned with its honest price — demoted, not
    # dropped (LIMIT membership is untouched by the post-sort).
    assert any(ch["min_price"] == 0.13 for ch in stale["chains"])


def test_town_membership_equals_national_membership(seeded_client):
    """The recency post-sort never changes WHICH rows the SQL LIMIT
    selected: the town-scoped page carries exactly the same EANs as the
    national page at the same limit (the #128/#218 LIMIT-membership
    property, re-pinned on the real-DB path)."""
    town_eans = sorted(
        p["ean"] for p in _search(seeded_client, town=TOWN_SLUG)["products"]
    )
    nat_eans = sorted(p["ean"] for p in _search(seeded_client)["products"])
    assert town_eans == nat_eans
    assert len(town_eans) == len(ITEMS)


def test_national_search_not_recency_tiered(seeded_client, seeded_pg):
    """Scope guard: the GLOBAL ranking is unchanged. The national response
    (no town) keeps the SQL order — score DESC, product_id — verified
    against an independent SQL probe on the same scratch database with the
    same trigram GUC the pool applies. If recency (or tiering) leaked into
    the national path, the orders would diverge."""
    from service.db.ro import DEFAULT_TRGM_SIMILARITY_THRESHOLD
    import asyncpg

    body = _search(seeded_client)  # no town -> national path
    got_eans = [p["ean"] for p in body["products"]]

    async def probe() -> list[str]:
        conn = await asyncpg.connect(seeded_pg.dsn)
        try:
            # The endpoint's pool applies this GUC per connection
            # (service/db/ro.py); "mlijeko" is longer than the 5-char
            # short-query bound, so the router leaves the pool default in
            # place — the probe must run at the same threshold.
            await conn.execute(
                "SELECT set_config('pg_trgm.similarity_threshold', $1, false)",
                DEFAULT_TRGM_SIMILARITY_THRESHOLD,
            )
            # Independent replica of _search_matched_product_ids' fuzzy
            # SQL (trigram % OR escaped LIKE), same ORDER BY/LIMIT.
            rows = await conn.fetch(
                """
                SELECT pr.ean
                FROM public.chain_products cp
                JOIN public.products pr ON pr.id = cp.product_id
                WHERE cp.product_id IS NOT NULL
                  AND ((lower(immutable_unaccent(cp.name || ' ' || COALESCE(cp.brand, '')))
                        % immutable_unaccent($1))
                       OR (lower(immutable_unaccent(cp.name || ' ' || COALESCE(cp.brand, '')))
                           LIKE '%' || lower(immutable_unaccent($2)) || '%' ESCAPE '\\'))
                GROUP BY cp.product_id, pr.ean
                ORDER BY MAX(1 - (lower(immutable_unaccent(cp.name || ' ' || COALESCE(cp.brand, '')))
                             <-> immutable_unaccent($1))) DESC, cp.product_id
                LIMIT $3
                """,
                "mlijeko",
                "mlijeko",
                20,
            )
            return [r["ean"] for r in rows]
        finally:
            await conn.close()

    expected_eans = asyncio.run(probe())
    assert got_eans == expected_eans, (
        f"national order diverged from the SQL probe: {got_eans} != {expected_eans}"
    )
