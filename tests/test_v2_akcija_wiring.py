"""Router-level wiring tests for the fake-discount check — cjena-hr #104.

These tests prove the WIRING of service.price_flags into GET /v2/products/{ean}/
(the verdict reaches the HTTP response with every number shown), NOT the
classification logic itself — that is covered purely in tests/test_price_flags.py.

No database, no network, no clock: a fake DB layer answers the router's
parameterised queries with canned rows, and a minimal FastAPI app serves the
real v2 router through fastapi.testclient. Every fixture value is SYNTHETIC
(labelled as such); the live DB held a single price_date when these were
written, so multi-day scenarios cannot be quoted from it (see
price-flags-report.md for the measured state).

Falsification note (issue #104 AC2 pattern): test_not_genuine_against_chain_best
and test_insufficient_without_reference fail if the wiring is stubbed to
always answer "genuine"; test_search_shape_unchanged fails if the flag leaks
into the search response.
"""

from __future__ import annotations

import datetime as dt
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient

CLAIM_DATE = dt.date(2026, 12, 6)  # synthetic "checked day"


def _latest_row(
    *,
    chain_product_id: int = 100,
    store_id: int = 10,
    price_date: dt.date = CLAIM_DATE,
    regular: Decimal | None,
    special: Decimal | None,
    best30: Decimal | None = None,
    unit_price: Decimal | None = None,
):
    """One canned `prices` row shaped like _LATEST_PRICES_SQL output."""
    eff: Decimal | None = None
    if regular is not None and special is not None:
        eff = regular if regular < special else special
    elif regular is not None:
        eff = regular
    elif special is not None:
        eff = special
    return {
        "chain_product_id": chain_product_id,
        "store_id": store_id,
        "price_date": price_date,
        "eff_price": eff,
        "regular_price": regular,
        "special_price": special,
        "unit_price": unit_price,
        "anchor_price": None,
        "anchor_price_date": None,
        "special_sale_type": "Akcija" if special is not None else None,
        "best_price_30": best30,
    }


class FakeDB:
    """Answers the v2 router's parameterised queries by SQL marker."""

    def __init__(self, *, product, cp_rows, latest_rows, history_rows, chain_rows):
        self.product = product
        self.cp_rows = cp_rows
        self.latest_rows = latest_rows
        self.history_rows = history_rows
        self.chain_rows = chain_rows
        self.seen_sql: list[str] = []

    async def fetch(self, sql, *args, set_config=()):
        # cjena-hr#619: the router passes set_config= for queries that raise
        # the pg_trgm threshold (short AND multi-word). This fake predates that
        # plumbing and returns canned rows, so it accepts and ignores the
        # override rather than modeling it.
        self.seen_sql.append(sql)
        if "FROM public.prices" in sql and "anchor_price_date" in sql:
            return self.latest_rows
        if "p.price_date >= $2::date" in sql:
            # history window query: args are (cp_ids, from_date, to_date, ...)
            assert args[1] == args[2] - dt.timedelta(days=60), (
                "history window must be 2x HISTORY_WINDOW_DAYS wide"
            )
            return self.history_rows
        if "GROUP BY cp.product_id" in sql:  # search trigram query
            return [{"product_id": self.product["id"], "score": 0.9}]
        if "FROM public.chain_products" in sql:
            return self.cp_rows
        if "SELECT id, code FROM public.chains" in sql:
            return self.chain_rows
        if "WHERE id = ANY" in sql:
            return [self.product]
        raise AssertionError(f"FakeDB got unexpected SQL: {sql}")

    async def fetchrow(self, sql, *args):
        self.seen_sql.append(sql)
        if "WHERE ean = $1" in sql:
            return self.product
        return None

    async def fetchval(self, sql, *args):
        self.seen_sql.append(sql)
        return None


PRODUCT = {
    "id": 7,
    "ean": "1234567890123",
    "brand": "TEST",
    "name": None,  # products.name is NULL on imported rows; name comes from cp
    "quantity": "1",
    "unit": "l",
}
CP_ROWS = [
    {
        "id": 100,
        "chain_id": 1,
        "product_id": 7,
        "code": "SKU-100",
        "name": "TEST PROIZVOD 1 l",
        "brand": "TEST",
        "category": None,
        "unit": "l",
        "quantity": "1",
    }
]
CHAIN_ROWS = [{"id": 1, "code": "lidl"}]


def _history_row(days_before_claim: int, price: str):
    return {
        "chain_product_id": 100,
        "price_date": CLAIM_DATE - dt.timedelta(days=days_before_claim),
        "eff_price": Decimal(price),
    }


@pytest.fixture()
def client_factory(monkeypatch):
    """Build a TestClient around the REAL v2 router with a swapped-in FakeDB."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    import service.routers.v2 as v2

    def _make(db: FakeDB) -> TestClient:
        monkeypatch.setattr(v2, "_v2db", lambda: db)
        app = FastAPI()
        # same prefix as service.main's include (routes are defined bare)
        app.include_router(v2.router, prefix="/v2")
        return TestClient(app)

    return _make


def _detail(client: TestClient):
    # date pinned so the test never depends on the real clock
    r = client.get(
        "/v2/products/1234567890123/", params={"date": CLAIM_DATE.isoformat()}
    )
    assert r.status_code == 200, r.text
    return r.json()


# --------------------------------------------------------------------------
# The three verdicts reach the response, with the numbers shown
# --------------------------------------------------------------------------


def test_genuine_verdict_shows_all_numbers(client_factory):
    # Synthetic: akcija 2.99 below the chain-published 30-day lowest 3.99.
    # Own history has 2 distinct earlier days (4.99) — the same-day row
    # (1.99, cheaper!) must be EXCLUDED: it is the same observation.
    db = FakeDB(
        product=PRODUCT,
        cp_rows=CP_ROWS,
        latest_rows=[
            _latest_row(
                regular=Decimal("4.99"), special=Decimal("2.99"), best30=Decimal("3.99")
            )
        ],
        history_rows=[
            _history_row(16, "4.99"),
            _history_row(11, "4.99"),
            _history_row(0, "1.99"),  # same day as the claim — excluded
        ],
        chain_rows=CHAIN_ROWS,
    )
    chains = _detail(client_factory(db))["chains"]
    akcija = chains[0]["akcija"]
    assert akcija["verdict"] == "genuine"
    assert akcija["current_price"] == 2.99
    assert akcija["best_price_30"] == 3.99
    assert akcija["regular_price"] == 4.99
    assert akcija["history_min"] == 4.99  # the same-day 1.99 did NOT count
    assert akcija["history_days"] == 2
    assert akcija["reference"] == "best_price_30"
    assert akcija["reference_min"] == 3.99
    # The reason names the deciding numbers (numbers-shown requirement).
    assert "2.99" in akcija["reason"] and "3.99" in akcija["reason"]


def test_not_genuine_against_chain_best(client_factory):
    # Synthetic: the "akcija" 4.99 equals nothing lower — the chain's own
    # published 30-day lowest is 2.49, so the label adds no discount.
    db = FakeDB(
        product=PRODUCT,
        cp_rows=CP_ROWS,
        latest_rows=[
            _latest_row(
                regular=Decimal("5.49"), special=Decimal("4.99"), best30=Decimal("2.49")
            )
        ],
        history_rows=[],
        chain_rows=CHAIN_ROWS,
    )
    akcija = _detail(client_factory(db))["chains"][0]["akcija"]
    assert akcija["verdict"] == "not-genuine"
    assert akcija["reference"] == "best_price_30"
    assert akcija["reference_min"] == 2.49
    assert akcija["current_price"] == 4.99


def test_not_genuine_in_row_fact_needs_no_history(client_factory):
    # Synthetic: special price at/above the row's own regular price — an
    # in-row fact; no history and no best_price_30 needed.
    db = FakeDB(
        product=PRODUCT,
        cp_rows=CP_ROWS,
        latest_rows=[_latest_row(regular=Decimal("3.99"), special=Decimal("4.99"))],
        history_rows=[],
        chain_rows=CHAIN_ROWS,
    )
    akcija = _detail(client_factory(db))["chains"][0]["akcija"]
    assert akcija["verdict"] == "not-genuine"
    assert akcija["reference"] == "regular_price"
    assert akcija["reference_min"] == 3.99
    assert akcija["best_price_30"] is None


def test_insufficient_without_reference(client_factory):
    # Synthetic: a special price, no chain 30-day lowest, and only ONE
    # distinct earlier day of own history — nothing to compare against.
    db = FakeDB(
        product=PRODUCT,
        cp_rows=CP_ROWS,
        latest_rows=[_latest_row(regular=Decimal("4.99"), special=Decimal("3.99"))],
        history_rows=[_history_row(5, "4.99")],
        chain_rows=CHAIN_ROWS,
    )
    akcija = _detail(client_factory(db))["chains"][0]["akcija"]
    assert akcija["verdict"] == "insufficient-history"
    assert akcija["history_days"] == 1
    assert akcija["reference"] is None
    assert akcija["reference_min"] is None


# --------------------------------------------------------------------------
# Wiring semantics: which row carries the claim, window, scope, shape
# --------------------------------------------------------------------------


def test_no_claim_row_yields_null_akcija(client_factory):
    # A chain with only regular prices carries no akcija claim: the key is
    # present (detail shape is stable) but null — nothing to judge.
    db = FakeDB(
        product=PRODUCT,
        cp_rows=CP_ROWS,
        latest_rows=[_latest_row(regular=Decimal("4.99"), special=None)],
        history_rows=[],
        chain_rows=CHAIN_ROWS,
    )
    chains = _detail(client_factory(db))["chains"]
    assert "akcija" in chains[0]
    assert chains[0]["akcija"] is None


def test_chain_best_spans_all_stores(client_factory):
    # Synthetic: the claim row itself has no best_price_30, but ANOTHER
    # store of the same chain published 2.49. The chain-wide published
    # figure is the reference, not just the claim row's own snapshot.
    db = FakeDB(
        product=PRODUCT,
        cp_rows=CP_ROWS,
        latest_rows=[
            _latest_row(store_id=10, regular=Decimal("4.99"), special=Decimal("2.99")),
            _latest_row(
                store_id=11,
                regular=Decimal("5.49"),
                special=None,
                best30=Decimal("2.49"),
            ),
        ],
        history_rows=[],
        chain_rows=CHAIN_ROWS,
    )
    akcija = _detail(client_factory(db))["chains"][0]["akcija"]
    assert akcija["verdict"] == "not-genuine"
    assert akcija["reference"] == "best_price_30"
    assert akcija["reference_min"] == 2.49


def test_claim_is_the_cheapest_special_row(client_factory):
    # Synthetic: two stores carry specials; the chain's displayed price is
    # the cheaper one (2.99), so THAT row's claim is what gets judged.
    db = FakeDB(
        product=PRODUCT,
        cp_rows=CP_ROWS,
        latest_rows=[
            _latest_row(
                store_id=10,
                regular=Decimal("4.99"),
                special=Decimal("3.99"),
                best30=Decimal("3.49"),
            ),
            _latest_row(store_id=11, regular=Decimal("5.49"), special=Decimal("2.99")),
        ],
        history_rows=[],
        chain_rows=CHAIN_ROWS,
    )
    akcija = _detail(client_factory(db))["chains"][0]["akcija"]
    # The claim judged is store 11's 2.99 (the chain's displayed minimum),
    # checked against the only published 30-day figure, store 10's 3.49.
    assert akcija["current_price"] == 2.99  # the cheaper special, not 3.99
    assert akcija["reference"] == "best_price_30"
    assert akcija["reference_min"] == 3.49
    assert akcija["verdict"] == "genuine"  # 2.99 < 3.49


def test_history_window_excludes_old_rows(client_factory):
    # Synthetic: two distinct earlier days exist, but one is 45 days before
    # the claim — outside the 30-day window, so only 1 usable day remains
    # and the verdict is insufficient without best_price_30.
    db = FakeDB(
        product=PRODUCT,
        cp_rows=CP_ROWS,
        latest_rows=[_latest_row(regular=Decimal("4.99"), special=Decimal("3.99"))],
        history_rows=[
            _history_row(5, "4.99"),
            _history_row(45, "1.99"),  # outside the 30-day window
        ],
        chain_rows=CHAIN_ROWS,
    )
    akcija = _detail(client_factory(db))["chains"][0]["akcija"]
    assert akcija["verdict"] == "insufficient-history"
    assert akcija["history_days"] == 1
    assert akcija["history_min"] == 4.99  # the 1.99 day did not count


def test_search_shape_unchanged(client_factory):
    # The akcija key must NOT leak into /v2/search/ (additive change only).
    db = FakeDB(
        product=PRODUCT,
        cp_rows=CP_ROWS,
        latest_rows=[
            _latest_row(
                regular=Decimal("4.99"), special=Decimal("2.99"), best30=Decimal("3.99")
            )
        ],
        history_rows=[],
        chain_rows=CHAIN_ROWS,
    )
    client = client_factory(db)
    r = client.get("/v2/search/", params={"q": "TEST PROIZVOD"})
    assert r.status_code == 200, r.text
    products = r.json()["products"]
    assert products, "search fixture broken"
    for chain in products[0]["chains"]:
        assert "akcija" not in chain
    # and the history query was never issued for search
    assert not any("p.price_date >= $2::date" in s for s in db.seen_sql)


def test_detail_404_for_unknown_ean(client_factory):
    db = FakeDB(
        product=None,
        cp_rows=[],
        latest_rows=[],
        history_rows=[],
        chain_rows=CHAIN_ROWS,
    )
    # product=None makes fetchrow return None -> 404 before any other query
    r = client_factory(db).get("/v2/products/0000000000000/")
    assert r.status_code == 404
