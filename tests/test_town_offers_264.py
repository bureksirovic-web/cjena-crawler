"""RC1 route regressions using real spatial and latest-price SQL."""

from contextlib import asynccontextmanager
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from service.config import settings
from service.db.ro import ReadOnlyDatabase
from service.ratelimit import SlidingWindowRateLimiter
from service.routers import v2
from tests._db_provision import (
    _pg,
    deprovision,
    provision_scratch,
    require_local_postgres,
)

PAPRIKA = "3859890104117"
OIL = "3858882210010"
LOCAL_OIL = "3859890104131"
FAR_ONLY = "3859890104148"

# cjena-crawler#272 (RC1-T1) fixtures. Branchtown mirrors the 9 km OIL case:
# four Boso branches at 6/7/8/9 km carrying BRANCH_OIL only at the 9 km one,
# so a "nearest N per chain" cap would drop the only stocked branch. Crowdtown
# carries 300 stores inside 20 km so the 200-store candidate ceiling is the
# binding constraint, not the radius.
BRANCH_OIL = "3859890104155"
FALLBACK_OIL = "3859890104162"
ABSENT_OIL = "3859890104179"
CEIL_OIL = "3859890104186"


@pytest.fixture(scope="module")
def offers_db():
    require_local_postgres()
    provision = provision_scratch(with_schema=True)
    try:
        _pg(
            Path("service/db/cjena_schema.sql").read_text(), database=provision.database
        )
        _pg(
            f"""
            INSERT INTO cjena.towns (slug, name, municipality, county, lat, lon) VALUES
              ('valpovo', 'Valpovo', 'Grad Valpovo', 'OBŽ', 45.66, 18.42),
              ('ladimirevci', 'Ladimirevci', 'Grad Valpovo', 'OBŽ', 45.615, 18.42),
              ('drenje', 'Drenje', 'Općina Drenje', 'OBŽ', 45.50, 18.42),
              ('punitovci', 'Punitovci', 'Općina Punitovci', 'OBŽ', 45.54, 18.42),
              ('gorjani', 'Gorjani', 'Općina Gorjani', 'OBŽ', 45.56, 18.42),
              ('distant', 'Distant', 'Grad Valpovo', 'Other county', 46.00, 18.42),
              ('storeless', 'Storeless', 'Grad Valpovo', 'OBŽ', 45.695, 18.42);
            INSERT INTO public.chains (code) VALUES ('boso'), ('spar');
            INSERT INTO public.stores (chain_id, code, city, lat, lon)
            SELECT c.id, r.code, r.city, r.lat, r.lon
            FROM (VALUES
                ('spar', 'valpovo', 'Valpovo', 45.66, 18.42),
                ('boso', 'ladimirevci', 'Ladimirevci', NULL, NULL),
                ('spar', 'drenje', 'Drenje', 45.50, 18.42),
                ('boso', 'punitovci', 'Punitovci', NULL, NULL),
                ('boso', 'gorjani', 'Gorjani', 45.56, 18.42),
                ('boso', 'distant', 'Distant', 46.00, 18.42)
            ) r(chain, code, city, lat, lon)
            JOIN public.chains c ON c.code = r.chain;
            INSERT INTO cjena.store_town
              (store_key, chain_code, store_code, town_slug, method, confidence)
            SELECT c.code || ':' || s.code, c.code, s.code, s.code, 'manual', 1
            FROM public.stores s JOIN public.chains c ON c.id = s.chain_id;
            INSERT INTO public.products (ean, name) VALUES
              ('{PAPRIKA}', 'Paprika rajčica'), ('{OIL}', 'Zvijezda suncokretovo ulje 1 L'),
              ('{LOCAL_OIL}', 'Ulje Spar'), ('{FAR_ONLY}', 'Daleki proizvod');
            INSERT INTO public.chain_products (chain_id, product_id, code, name)
            SELECT c.id, p.id, p.ean, p.name
            FROM public.products p CROSS JOIN public.chains c;
            INSERT INTO public.prices
              (chain_product_id, store_id, price_date, regular_price, available)
            SELECT cp.id, s.id, today, r.price, r.available
            FROM (VALUES
                ('{PAPRIKA}', 'ladimirevci', current_date, 7.99, true),
                ('{PAPRIKA}', 'distant', current_date, 0.01, true),
                ('{OIL}', 'punitovci', current_date, 1.99, true),
                ('{OIL}', 'gorjani', current_date, 1.29, true),
                ('{FAR_ONLY}', 'distant', current_date, 1, true),
                ('{OIL}', 'drenje', current_date - 1, 0.99, true),
                ('{OIL}', 'drenje', current_date, 0.99, false),
                ('{LOCAL_OIL}', 'drenje', current_date, 2.49, true),
                ('{LOCAL_OIL}', 'punitovci', current_date, 0.49, true)
            ) r(ean, store, today, price, available)
            JOIN public.stores s ON s.code = r.store
            JOIN public.chain_products cp ON cp.code = r.ean AND cp.chain_id = s.chain_id;
            GRANT USAGE ON SCHEMA public, cjena TO {provision.role};
            GRANT SELECT ON ALL TABLES IN SCHEMA public, cjena TO {provision.role};
            """,
            database=provision.database,
        )
        yield provision.dsn
    finally:
        deprovision(provision)


@pytest.fixture
def offers_api(offers_db, monkeypatch):
    db = ReadOnlyDatabase(offers_db, min_size=1, max_size=2)

    @asynccontextmanager
    async def lifespan(_app):
        await db.connect()
        try:
            yield
        finally:
            await db.close()

    monkeypatch.setattr(settings, "get_v2_db", lambda: db)
    monkeypatch.setattr(v2, "_limiter", SlidingWindowRateLimiter(10_000))
    app = FastAPI(lifespan=lifespan)
    app.include_router(v2.router, prefix="/v2")
    with TestClient(app) as client:
        yield client


def get(client, path, **params):
    response = client.get(f"/v2/{path}/", params=params)
    assert response.status_code == 200, response.text
    return response.json()


def test_valpovo_lists_and_prices_ladimirevci(offers_api):
    stores = get(offers_api, "towns/valpovo/stores")["stores"]
    assert {s["store_code"] for s in stores} == {"valpovo", "ladimirevci"}
    detail = get(offers_api, f"products/{PAPRIKA}", town="valpovo")
    (offer,) = detail["chains"]
    assert (offer["chain"], offer["min_price"]) == ("boso", 7.99)
    assert detail["has_town_offer"] is False
    assert offer["offer_scope"] == "nearby"
    assert offer["town_name"] == "Ladimirevci"
    assert offer["distance_km"] == pytest.approx(5, abs=0.15)


def test_drenje_fallback_is_per_ean_and_prefers_local_prices(offers_api):
    detail = get(offers_api, f"products/{OIL}", town="drenje")
    (nearby,) = detail["chains"]
    assert (nearby["min_price"], nearby["offer_scope"], nearby["town_name"]) == (
        1.99,
        "nearby",
        "Punitovci",
    )
    assert nearby["distance_km"] == pytest.approx(4.45, abs=0.15)
    (local,) = get(offers_api, f"products/{LOCAL_OIL}", town="drenje")["chains"]
    assert (local["min_price"], local["offer_scope"], local["distance_km"]) == (
        2.49,
        "town",
        None,
    )
    assert (
        get(offers_api, f"products/{OIL}", town="drenje", chains="spar")["chains"] == []
    )
    (historical,) = get(
        offers_api, f"products/{OIL}", town="drenje", include_unavailable=True
    )["chains"]
    assert (historical["min_price"], historical["offer_scope"]) == (0.99, "town")


def test_search_and_basket_preserve_offer_provenance(offers_api):
    products = get(offers_api, "search", town="drenje", q="ulje")["products"]
    assert [p["ean"] for p in products] == [LOCAL_OIL, OIL]
    assert [p["chains"][0]["offer_scope"] for p in products] == ["town", "nearby"]
    basket = get(offers_api, "basket", town="drenje", eans=f"{OIL},{LOCAL_OIL}")
    by_store = {store["store_code"]: store for store in basket["stores"]}
    oil = by_store["punitovci"]["items"][0]
    assert (oil["price"], oil["offer_scope"], oil["town_name"]) == (
        1.99,
        "nearby",
        "Punitovci",
    )
    # cjena-crawler#273 (RC1-T1b): a nearby store that joined stores[] is
    # priced for EVERY requested EAN, not only the globally missing ones.
    # Punitovci carries both oils (OIL 1.99 + LOCAL_OIL 0.49), so it is
    # complete, totals 2.48 and wins the ranking.
    local = by_store["punitovci"]["items"][1]
    assert local["price"] == pytest.approx(0.49)
    assert (local["offer_scope"], local["town_name"]) == ("nearby", "Punitovci")
    assert by_store["punitovci"]["complete"] is True
    assert by_store["punitovci"]["total"] == pytest.approx(2.48)
    assert [row["store_code"] for row in basket["ranking"]] == ["punitovci"]
    assert basket["cheapest"]["store_code"] == "punitovci"


def test_legacy_storeless_ring_remains(offers_api):
    result = get(offers_api, f"products/{OIL}", town="storeless")
    assert result["store_source"] == "town_radius"
    assert result["radius_km"] == 15
    # The first ring contains Valpovo, which has no available oil offer.
    # The new per-EAN widening leaves legacy storeless scope intact.
    assert result["chains"] == []


def test_only_offers_within_twenty_km_can_fill_the_gap(offers_api):
    assert get(offers_api, f"products/{FAR_ONLY}", town="drenje")["chains"] == []


def test_local_offer_does_not_run_nearby_query(offers_api, monkeypatch):
    async def unexpected_nearby(*args):
        pytest.fail("Looked up nearby stores for an item with a town offer")

    monkeypatch.setattr(v2, "_nearby_offer_stores", unexpected_nearby)
    detail = get(offers_api, f"products/{LOCAL_OIL}", town="drenje")
    assert detail["chains"][0]["min_price"] == 2.49
    assert detail["has_town_offer"] is True


def test_valpovo_shopping_list_uses_same_scope(offers_api):
    response = offers_api.post(
        "/v2/basket/lines", json={"town": "valpovo", "lines": [{"ean": PAPRIKA}]}
    )
    assert response.status_code == 200, response.text
    rows = {store["store_code"]: store for store in response.json()["stores"]}
    assert rows["ladimirevci"]["total"] == 7.99
    assert rows["valpovo"]["total"] is None
    assert "distant" not in rows


def test_openapi_documents_offer_locations(offers_api):
    paths = offers_api.get("/openapi.json").json()["paths"]

    def response_properties(path):
        return paths[path]["get"]["responses"]["200"]["content"]["application/json"][
            "schema"
        ]["properties"]

    chain = response_properties("/v2/products/{ean}/")["chains"]["items"]["properties"]
    search_chain = response_properties("/v2/search/")["products"]["items"][
        "properties"
    ]["chains"]["items"]["properties"]
    basket_item = response_properties("/v2/basket/")["stores"]["items"]["properties"][
        "items"
    ]["items"]["properties"]
    assert chain == search_chain == basket_item
    assert chain["offer_scope"]["enum"] == ["town", "nearby"]
    assert {"distance_km", "town_name"} <= chain.keys()


# --- cjena-crawler#272 (RC1-T1): batched, ceiling-bounded nearby scope -------


@pytest.fixture(scope="module")
def rc1272_db():
    require_local_postgres()
    provision = provision_scratch(with_schema=True)
    try:
        _pg(
            Path("service/db/cjena_schema.sql").read_text(), database=provision.database
        )
        _pg(
            f"""
            INSERT INTO cjena.towns (slug, name, municipality, county, lat, lon) VALUES
              ('branchtown', 'Branchtown', 'Općina Branchtown', 'OBŽ', 45.00, 17.50),
              ('crowdtown', 'Crowdtown', 'Općina Crowdtown', 'OBŽ', 46.50, 17.50);
            INSERT INTO public.chains (code) VALUES ('boso'), ('spar');
            -- Four Boso branches at ~6/7/8/9 km north of Branchtown plus a Spar
            -- branch at ~10 km. A far Boso dummy gives Branchtown a store_town
            -- mapping (town_has_mapping) without joining the nearby candidate set.
            INSERT INTO public.stores (chain_id, code, city, lat, lon)
            SELECT c.id, r.code, r.city, r.lat, r.lon
            FROM (VALUES
                ('boso', 'boso-6km', 'Boso Six',    45.054, 17.50),
                ('boso', 'boso-7km', 'Boso Seven',  45.063, 17.50),
                ('boso', 'boso-8km', 'Boso Eight',  45.072, 17.50),
                ('boso', 'boso-9km', 'Boso Nine',   45.081, 17.50),
                ('spar', 'spar-10km', 'Spar Ten',   45.090, 17.50),
                ('boso', 'branch-dummy', 'Branch Dummy', 47.00, 17.50)
            ) r(chain, code, city, lat, lon)
            JOIN public.chains c ON c.code = r.chain;
            -- 300 Boso stores inside 20 km of Crowdtown, ordered by latitude so
            -- distance is monotonic with the index (store i ~ i * 55 m north).
            INSERT INTO public.stores (chain_id, code, city, lat, lon)
            SELECT c.id, 'crowd-' || g.i, 'Crowd Row', 46.50 + g.i * 0.0005, 17.50
            FROM generate_series(0, 299) AS g(i)
            JOIN public.chains c ON c.code = 'boso';
            INSERT INTO public.stores (chain_id, code, city, lat, lon)
            SELECT c.id, 'crowd-dummy', 'Crowd Dummy', 47.50, 17.50
            FROM public.chains c WHERE c.code = 'boso';
            INSERT INTO cjena.store_town
              (store_key, chain_code, store_code, town_slug, method, confidence)
            VALUES
              ('boso:branch-dummy', 'boso', 'branch-dummy', 'branchtown', 'manual', 1),
              ('boso:crowd-dummy', 'boso', 'crowd-dummy', 'crowdtown', 'manual', 1);
            INSERT INTO public.products (ean, name) VALUES
              ('{BRANCH_OIL}', 'Ulje Grančevito'),
              ('{FALLBACK_OIL}', 'Ulje Rezervno'),
              ('{ABSENT_OIL}', 'Ulje odsutan'),
              ('{CEIL_OIL}', 'Ulje Strop');
            INSERT INTO public.chain_products (chain_id, product_id, code, name)
            SELECT c.id, p.id, p.ean, p.name
            FROM public.products p CROSS JOIN public.chains c;
            INSERT INTO public.prices
              (chain_product_id, store_id, price_date, regular_price, available)
            SELECT cp.id, s.id, current_date, r.price, true
            FROM (VALUES
                ('{BRANCH_OIL}', 'boso-9km', 2.99),
                ('{FALLBACK_OIL}', 'spar-10km', 4.49),
                ('{CEIL_OIL}', 'crowd-250', 3.33)
            ) r(ean, store, price)
            JOIN public.stores s ON s.code = r.store
            JOIN public.chain_products cp ON cp.code = r.ean AND cp.chain_id = s.chain_id;
            GRANT USAGE ON SCHEMA public, cjena TO {provision.role};
            GRANT SELECT ON ALL TABLES IN SCHEMA public, cjena TO {provision.role};
            """,
            database=provision.database,
        )
        yield provision.dsn
    finally:
        deprovision(provision)


@pytest.fixture
def rc1272_api(rc1272_db, monkeypatch):
    db = ReadOnlyDatabase(rc1272_db, min_size=1, max_size=2)

    @asynccontextmanager
    async def lifespan(_app):
        await db.connect()
        try:
            yield
        finally:
            await db.close()

    monkeypatch.setattr(settings, "get_v2_db", lambda: db)
    monkeypatch.setattr(v2, "_limiter", SlidingWindowRateLimiter(10_000))
    app = FastAPI(lifespan=lifespan)
    app.include_router(v2.router, prefix="/v2")
    with TestClient(app) as client:
        yield client


def test_fourth_branch_stock_is_recovered(rc1272_api):
    # BRANCH_OIL is stocked only at the 9 km Boso branch. A "nearest N per
    # chain" cap would keep the three closer branches and drop it; the
    # distance-ordered batch scan must recover the fourth branch.
    chains = get(rc1272_api, f"products/{BRANCH_OIL}", town="branchtown")["chains"]
    (offer,) = chains
    assert offer["chain"] == "boso"
    assert offer["offer_scope"] == "nearby"
    assert offer["town_name"] == "Boso Nine"
    assert offer["distance_km"] == pytest.approx(9, abs=0.3)


def test_nearby_candidates_stop_at_two_hundred_ceiling(rc1272_api):
    # Crowdtown has 300 stores inside 20 km. CEIL_OIL is stocked only at the
    # 251st-nearest store, past the 200-store hard ceiling, so it must not be
    # resolved. Without the ceiling the far store would be scanned and found.
    assert get(rc1272_api, f"products/{CEIL_OIL}", town="crowdtown")["chains"] == []


def test_missing_ean_falls_to_other_chain_or_empty(rc1272_api):
    # FALLBACK_OIL is stocked only at the Spar branch (the nearby Boso branches
    # do not carry it): the scan must not stop at the first chain.
    (fallback,) = get(rc1272_api, f"products/{FALLBACK_OIL}", town="branchtown")[
        "chains"
    ]
    assert fallback["chain"] == "spar"
    assert fallback["distance_km"] == pytest.approx(10, abs=0.3)
    # ABSENT_OIL has no price anywhere within 20 km: empty, not an error.
    assert get(rc1272_api, f"products/{ABSENT_OIL}", town="branchtown")["chains"] == []
    # A chain filter still applies to the nearby candidate set.
    assert (
        get(rc1272_api, f"products/{FALLBACK_OIL}", town="branchtown", chains="boso")[
            "chains"
        ]
        == []
    )


# --- cjena-crawler#274 (RC1-T1c): 'nearest' semantics, unknown distance,
# --- parity over imported, deduplicated stores (Astra B4 + D) ---------------
#
# Nearest-test fixture: two Boso branches of the SAME chain price one EAN at
# different distances — the 6 km branch is DEARER (9.99) and the 10 km branch
# is CHEAPER (1.00). The chain representative must be the NEAREST priced
# branch (6 km), not the cheapest (10 km): the 'nearest' label has to point
# at the branch the label claims. min_price stays the chain minimum (1.00).
# Tie-test fixtures — both dimensions of the tie-break chain are exercised:
# - PRICE tie (store_code dimension): tie-zzz/tie-aaa at the IDENTICAL
#   coordinates 5 km from the seat, priced identically — store_code decides.
# - EQUAL distance with DIFFERENT prices (price dimension): aa-dear/zz-cheap
#   at the same coordinates — the cheaper branch must win even though its
#   store_code sorts LAST and its serial id is larger, so only the price
#   dimension can pick it (a store_code- or store_id-only tie-break would
#   answer the dearer branch).
# Unknown-distance fixture: a store without coordinates in a town without
# coordinates — its distance is unknowable and must publish distance_km: null
# (never 0). A DEARER known-distance branch must still win the representative
# over the unknown-distance cheap branch (unknown sorts LAST, never as 0 km).
# Parity fixture (Astra D): a listed-but-unimported store (store_town row with
# no public.stores counterpart) plus a DUPLICATE mapping row for an imported
# store. Parity is defined over imported, deduplicated stores: the unimported
# store is excluded from both list parity and prices.

NEAR_EAN = "3859890104901"
TIE_EAN = "3859890104918"
UNK_BOTH_EAN = "3859890104925"
UNK_ONLY_EAN = "3859890104932"
PAR_P1 = "3859890104949"
PAR_P2 = "3859890104956"
TIE_PRICE_EAN = "3859890104963"


@pytest.fixture(scope="module")
def rc1274_db():
    require_local_postgres()
    provision = provision_scratch(with_schema=True)
    try:
        _pg(
            Path("service/db/cjena_schema.sql").read_text(), database=provision.database
        )
        _pg(
            f"""
            INSERT INTO cjena.towns (slug, name, municipality, county, lat, lon) VALUES
              ('nearseat', 'Nearseat', 'Općina Nearseat', 'OBŽ', 45.00, 17.50),
              ('near-a', 'Near A', 'Općina Nearseat', 'OBŽ', 45.054, 17.50),
              ('near-b', 'Near B', 'Općina Nearseat', 'OBŽ', 45.090, 17.50),
              ('tiewseat', 'Tiewseat', 'Općina Tiewseat', 'OBŽ', 45.00, 16.50),
              ('tie-east', 'Tie East', 'Općina Tiewseat', 'OBŽ', 45.045, 16.50),
              ('tie-west', 'Tie West', 'Općina Tiewseat', 'OBŽ', 45.045, 16.50),
              ('tie-dear', 'Tie Dear', 'Općina Tiewseat', 'OBŽ', 45.045, 16.50),
              ('tie-cheap', 'Tie Cheap', 'Općina Tiewseat', 'OBŽ', 45.045, 16.50),
              ('hollowseat', 'Hollowseat', 'Općina Hollowseat', 'OBŽ', 46.00, 17.50),
              ('nulltown', 'Nulltown', 'Općina Hollowseat', 'OBŽ', NULL, NULL),
              ('knownville', 'Knownville', 'Općina Hollowseat', 'OBŽ', 46.045, 17.50),
              ('paritytown', 'Paritytown', 'Općina Paritytown', 'OBŽ', 47.00, 17.50);
            INSERT INTO public.chains (code) VALUES ('boso'), ('spar');
            -- The tie stores are inserted as SEQUENTIAL single rows so
            -- their serial ids are pinned deterministically. tie-zzz gets
            -- the SMALLER id, tie-aaa the LARGER one — the OPPOSITE of
            -- their store_code order ('tie-aaa' < 'tie-zzz'). A bulk
            -- INSERT...SELECT with a JOIN does not preserve VALUES order
            -- (measured: the join reordered the rows), so the single-row
            -- inserts are deliberate. With equal price and equal distance,
            -- a store_id tie-break would answer Tie East while the
            -- store_code tie-break answers Tie West.
            -- The price-tie pair mirrors the trick: aa-dear (DEARER, 8.88)
            -- is inserted FIRST, so it holds the SMALLER serial id AND the
            -- SMALLER store_code ('aa-dear' < 'zz-cheap'). zz-cheap (1.11)
            -- can only win via the price dimension — any store_code- or
            -- store_id-only tie-break answers Tie Dear.
            INSERT INTO public.stores (chain_id, code, city, lat, lon)
            SELECT c.id, 'tie-zzz', 'Tie East', 45.045, 16.50
            FROM public.chains c WHERE c.code = 'boso';
            INSERT INTO public.stores (chain_id, code, city, lat, lon)
            SELECT c.id, 'tie-aaa', 'Tie West', 45.045, 16.50
            FROM public.chains c WHERE c.code = 'boso';
            INSERT INTO public.stores (chain_id, code, city, lat, lon)
            SELECT c.id, 'aa-dear', 'Tie Dear', 45.045, 16.50
            FROM public.chains c WHERE c.code = 'boso';
            INSERT INTO public.stores (chain_id, code, city, lat, lon)
            SELECT c.id, 'zz-cheap', 'Tie Cheap', 45.045, 16.50
            FROM public.chains c WHERE c.code = 'boso';
            INSERT INTO public.stores (chain_id, code, city, lat, lon)
            SELECT c.id, r.code, r.city, r.lat, r.lon
            FROM (VALUES
                ('boso', 'near-dear',        'Near A',      45.054, 17.50),
                ('boso', 'near-cheap',       'Near B',      45.090, 17.50),
                ('boso', 'no-coords-store',  'Nulltown',    NULL,   NULL),
                ('boso', 'known-store',      'Knownville',  46.045, 17.50),
                ('boso', 'real-one',         'Paritytown',  47.00,  17.50),
                ('spar', 'real-two',         'Paritytown',  47.005, 17.50)
            ) r(chain, code, city, lat, lon)
            JOIN public.chains c ON c.code = r.chain;
            INSERT INTO cjena.store_town
              (store_key, chain_code, store_code, town_slug, method, confidence)
            VALUES
              ('boso:near-dear',       'boso', 'near-dear',       'near-a',     'manual', 1),
              ('boso:near-cheap',      'boso', 'near-cheap',      'near-b',     'manual', 1),
              ('boso:tie-zzz',         'boso', 'tie-zzz',         'tie-east',   'manual', 1),
              ('boso:tie-aaa',         'boso', 'tie-aaa',         'tie-west',   'manual', 1),
              ('boso:aa-dear',         'boso', 'aa-dear',         'tie-dear',   'manual', 1),
              ('boso:zz-cheap',        'boso', 'zz-cheap',        'tie-cheap',  'manual', 1),
              ('boso:no-coords-store', 'boso', 'no-coords-store', 'nulltown',   'manual', 1),
              ('boso:known-store',     'boso', 'known-store',     'knownville', 'manual', 1),
              ('boso:real-one',        'boso', 'real-one',        'paritytown', 'manual', 1),
              ('spar:real-two',        'spar', 'real-two',        'paritytown', 'manual', 1),
              -- Astra D fixtures: an UNIMPORTED store (store_town row with no
              -- public.stores counterpart) and a DUPLICATE mapping row for the
              -- already-imported real-two (the #113 store_key "#2" shape).
              ('boso:ghost-store',     'boso', 'ghost-store',     'paritytown', 'manual', 1),
              ('spar:real-two#2',      'spar', 'real-two',        'paritytown', 'manual', 1);
            INSERT INTO public.products (ean, name) VALUES
              ('{NEAR_EAN}', 'Blisko near test'),
              ('{TIE_EAN}', 'Blisko tie test'),
              ('{UNK_BOTH_EAN}', 'Blisko both test'),
              ('{UNK_ONLY_EAN}', 'Blisko only test'),
              ('{PAR_P1}', 'Pariteta first'),
              ('{PAR_P2}', 'Pariteta second'),
              ('{TIE_PRICE_EAN}', 'Blisko tie price test');
            INSERT INTO public.chain_products (chain_id, product_id, code, name)
            SELECT c.id, p.id, p.ean, p.name
            FROM public.products p CROSS JOIN public.chains c;
            INSERT INTO public.prices
              (chain_product_id, store_id, price_date, regular_price, available)
            SELECT cp.id, s.id, current_date, r.price, true
            FROM (VALUES
                ('{NEAR_EAN}',    'near-dear',       9.99),
                ('{NEAR_EAN}',    'near-cheap',      1.00),
                ('{TIE_EAN}',     'tie-zzz',         3.33),
                ('{TIE_EAN}',     'tie-aaa',         3.33),
                ('{TIE_PRICE_EAN}','aa-dear',        8.88),
                ('{TIE_PRICE_EAN}','zz-cheap',       1.11),
                ('{UNK_BOTH_EAN}','no-coords-store', 1.00),
                ('{UNK_BOTH_EAN}','known-store',     9.00),
                ('{UNK_ONLY_EAN}','no-coords-store', 2.00),
                ('{PAR_P1}',      'real-one',        5.00),
                ('{PAR_P1}',      'real-two',        6.00),
                ('{PAR_P2}',      'real-one',        7.00),
                ('{PAR_P2}',      'real-two',        8.00)
            ) r(ean, store, price)
            JOIN public.stores s ON s.code = r.store
            JOIN public.chain_products cp ON cp.code = r.ean AND cp.chain_id = s.chain_id;
            GRANT USAGE ON SCHEMA public, cjena TO {provision.role};
            GRANT SELECT ON ALL TABLES IN SCHEMA public, cjena TO {provision.role};
            """,
            database=provision.database,
        )
        yield provision.dsn
    finally:
        deprovision(provision)


@pytest.fixture
def rc1274_api(rc1274_db, monkeypatch):
    db = ReadOnlyDatabase(rc1274_db, min_size=1, max_size=2)

    @asynccontextmanager
    async def lifespan(_app):
        await db.connect()
        try:
            yield
        finally:
            await db.close()

    monkeypatch.setattr(settings, "get_v2_db", lambda: db)
    monkeypatch.setattr(v2, "_limiter", SlidingWindowRateLimiter(10_000))
    app = FastAPI(lifespan=lifespan)
    app.include_router(v2.router, prefix="/v2")
    with TestClient(app) as client:
        yield client


def test_nearest_priced_branch_represents_nearby_offer(rc1274_api):
    # cjena-crawler#274 (Astra B4): the chain representative for a 'nearby'
    # offer is the NEAREST priced branch, not the cheapest one. near-dear is
    # the 6 km branch at 9.99; near-cheap is the 10 km branch at 1.00. The
    # representative must be near-dear: offer_scope 'nearby', town_name
    # 'Near A', distance ~6 km. min_price stays the chain minimum (1.00).
    (offer,) = get(rc1274_api, f"products/{NEAR_EAN}", town="nearseat")["chains"]
    assert offer["chain"] == "boso"
    assert offer["min_price"] == pytest.approx(1.00)
    assert offer["n_stores"] == 2
    assert offer["offer_scope"] == "nearby"
    assert offer["town_name"] == "Near A"
    assert offer["distance_km"] == pytest.approx(6.0, abs=0.3)


def test_nearest_price_tie_breaks_by_store_code(rc1274_api):
    # Tie-break chain, store_code dimension: equal distance AND equal price →
    # the smaller store_code wins. tie-zzz (Tie East) and tie-aaa (Tie West)
    # sit at IDENTICAL coordinates 5 km from Tiewseat and price TIE_EAN
    # identically (3.33), so the distance and price tie-breaks are exact ties
    # and store_code decides: 'tie-aaa' < 'tie-zzz' → the representative is
    # Tie West. (The serial ids run the OTHER way — tie-zzz was inserted
    # first — so a store_id tie-break would answer Tie East.) The cheaper-
    # price dimension is covered by test_nearest_equal_distance_cheaper_wins.
    (offer,) = get(rc1274_api, f"products/{TIE_EAN}", town="tiewseat")["chains"]
    assert offer["min_price"] == pytest.approx(3.33)
    assert offer["n_stores"] == 2
    assert offer["offer_scope"] == "nearby"
    assert offer["town_name"] == "Tie West"
    assert offer["distance_km"] == pytest.approx(5.0, abs=0.3)


def test_nearest_equal_distance_cheaper_wins(rc1274_api):
    # Tie-break chain, price dimension (cjena-crawler#274, Luna BLOCK on
    # PR #363): equal distance, DIFFERENT prices → the cheaper branch wins,
    # even though its store_code sorts LAST. aa-dear (Tie Dear, 8.88) and
    # zz-cheap (Tie Cheap, 1.11) sit at the IDENTICAL coordinates 5 km from
    # Tiewseat. A store_code-only tie-break would answer Tie Dear
    # ('aa-dear' < 'zz-cheap'), and a store_id-only tie-break would too
    # (aa-dear was inserted first, so it holds the smaller serial id) — only
    # the price dimension picks the representative: Tie Cheap.
    (offer,) = get(rc1274_api, f"products/{TIE_PRICE_EAN}", town="tiewseat")["chains"]
    assert offer["chain"] == "boso"
    assert offer["min_price"] == pytest.approx(1.11)
    assert offer["n_stores"] == 2
    assert offer["offer_scope"] == "nearby"
    assert offer["town_name"] == "Tie Cheap"
    assert offer["distance_km"] == pytest.approx(5.0, abs=0.3)


def test_unknown_distance_is_null_never_zero(rc1274_api):
    # cjena-crawler#274: a store without coordinates in a town without
    # coordinates has an unknowable distance — distance_km must be null,
    # never 0. Two assertions:
    # 1) UNK_ONLY_EAN is priced ONLY at the coordinate-less store: the
    #    representative is that store and its distance_km is null (not 0).
    (only,) = get(rc1274_api, f"products/{UNK_ONLY_EAN}", town="hollowseat")["chains"]
    assert only["offer_scope"] == "nearby"
    assert only["town_name"] == "Nulltown"
    assert only["distance_km"] is None
    # 2) UNK_BOTH_EAN is priced at the coordinate-less store (1.00) AND at a
    #    known-distance store 5 km away (9.00). The unknown distance sorts
    #    LAST (never as 0 km), so the KNOWN-distance branch represents the
    #    row — even though it is dearer.
    (both,) = get(rc1274_api, f"products/{UNK_BOTH_EAN}", town="hollowseat")["chains"]
    assert both["min_price"] == pytest.approx(1.00)
    assert both["offer_scope"] == "nearby"
    assert both["town_name"] == "Knownville"
    assert both["distance_km"] == pytest.approx(5.0, abs=0.3)


def test_unimported_store_excluded_from_parity_and_prices(rc1274_api):
    # cjena-crawler#274 (Astra D): parity is defined over IMPORTED,
    # DEDUPLICATED stores. The list endpoint keeps the unimported row
    # (imported=false, the cjena-hr#808 contract) and the duplicate mapping
    # row; BOTH are excluded from parity and from prices.
    stores = get(rc1274_api, "towns/paritytown/stores")["stores"]
    ghost = next(s for s in stores if s["store_code"] == "ghost-store")
    assert ghost["imported"] is False
    # The parity set: imported list rows only. The duplicate mapping row for
    # real-two collapses (same chain_code + store_code).
    parity_set = {(s["chain_code"], s["store_code"]) for s in stores if s["imported"]}
    assert parity_set == {("boso", "real-one"), ("spar", "real-two")}
    # Prices: the basket store set equals the parity set — the unimported
    # ghost-store never appears, and the duplicate mapping never doubles a
    # store row.
    basket = get(rc1274_api, "basket", town="paritytown", eans=f"{PAR_P1},{PAR_P2}")
    basket_set = {(s["chain"], s["store_code"]) for s in basket["stores"]}
    assert basket_set == parity_set
    assert len(basket["stores"]) == 2
    # Prices: the product endpoint counts ONLY imported stores — ghost-store
    # is a boso mapping row with no public.stores counterpart, so the boso
    # chain row has exactly one store.
    detail = get(rc1274_api, f"products/{PAR_P1}", town="paritytown")
    counts = {(c["chain"], c["n_stores"]) for c in detail["chains"]}
    assert counts == {("boso", 1), ("spar", 1)}
