"""DB-free tests for per-branch discount-reference scope — issue #38 (F07, S2).

Claim under test (audit-frontier 2026-12-07, W1 CONFIRMED): "Discount
checks compare ONE branch's sale against the minimum published 30-day low
across ALL store rows (the history query omits store_id), so a valid
reduction at one branch can be marked 'not genuine' because another branch
previously charged less."

Fix under test (the issue's proposed fix, per the audit): evaluate the
claim against THAT branch's published reference and history window; the
chain-wide published figure stays as the fallback only when the claimed
branch publishes none of its own (#104 semantics, pinned by
tests/test_v2_akcija_wiring.py::test_chain_best_spans_all_stores and
::test_claim_is_the_cheapest_special_row, which this lane does not own).

Falsification standard: test_branch_own_30d_low_beats_another_branch_low,
test_history_is_the_claimed_branch_own and
test_history_query_selects_store_id FAIL against the pre-#38 router
(chain-wide minimum reference; history without store attribution) and
PASS with the fix. The remaining tests are guards/control: they pass on
BOTH sides and prove the fix does not over-correct (the #104 fallback
still fires, the claimed branch's OWN cheap history still accuses, the
response shape is unchanged).

No database, no network, no clock: a FakePool dispatched on SQL text is
monkeypatched over v2._v2db (same pattern as
tests/test_v2_akcija_wiring.py::FakeDB and tests/test_basket_qty_40.py),
and a minimal FastAPI app serves the real v2 router through
fastapi.testclient. Every fixture value is SYNTHETIC. service.routers.v2
is imported lazily inside the fixture (a collection-time import would
freeze the default rate limiter before conftest can patch settings — see
tests/test_v2_search_39.py); the limiter is reset to the same test-friendly
100_000/min the conftest client fixture uses.
"""

from __future__ import annotations

import datetime as dt
from decimal import Decimal
from typing import Any

import pytest
from fastapi.testclient import TestClient

CLAIM_DATE = dt.date(2026, 12, 6)  # synthetic "checked day" — pinned, no clock

# The akcija payload keys (#104 wiring) — the shape must not change.
AKCIJA_KEYS = {
    "verdict",
    "current_price",
    "best_price_30",
    "regular_price",
    "history_min",
    "history_days",
    "reference_min",
    "reference",
    "reason",
}


def _latest_row(
    *,
    store_id: int,
    regular: Decimal | None,
    special: Decimal | None,
    best30: Decimal | None = None,
    chain_product_id: int = 100,
) -> dict[str, Any]:
    """One canned `prices` row shaped like _LATEST_PRICES_SQL output.

    eff_price mirrors _EFF: LEAST of the two published prices (coalescing
    whichever is missing) — the same effective price the router computes.
    """
    published = [p for p in (regular, special) if p is not None]
    eff = min(published) if published else None
    return {
        "chain_product_id": chain_product_id,
        "store_id": store_id,
        "price_date": CLAIM_DATE,
        "eff_price": eff,
        "regular_price": regular,
        "special_price": special,
        "unit_price": None,
        "anchor_price": None,
        "anchor_price_date": None,
        "special_sale_type": "Akcija" if special is not None else None,
        "best_price_30": best30,
    }


def _history_row(
    *, store_id: int | None, days_before_claim: int, price: str
) -> dict[str, Any]:
    """One canned history row shaped like _HISTORY_PRICES_SQL output.

    store_id=None mimics a row without store attribution (impossible in
    production: prices.store_id is NOT NULL — it only occurs in synthetic
    fixtures and must be KEPT, not dropped).
    """
    return {
        "chain_product_id": 100,
        "store_id": store_id,
        "price_date": CLAIM_DATE - dt.timedelta(days=days_before_claim),
        "eff_price": Decimal(price),
    }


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


class FakePool:
    """In-memory stand-in for the read-only v2 pool (dispatch on SQL text)."""

    def __init__(
        self,
        *,
        latest_rows: list[dict[str, Any]],
        history_rows: list[dict[str, Any]],
    ) -> None:
        self.latest_rows = latest_rows
        self.history_rows = history_rows
        self.seen_sql: list[str] = []

    async def fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]:
        self.seen_sql.append(sql)
        if "FROM public.prices" in sql and "anchor_price_date" in sql:
            return self.latest_rows
        if "p.price_date >= $2::date" in sql:
            # history window query: args are (cp_ids, from_date, to_date, ...)
            assert args[1] == args[2] - dt.timedelta(days=60), (
                "history window must be 2x HISTORY_WINDOW_DAYS wide"
            )
            return self.history_rows
        if "FROM public.chain_products" in sql:
            return CP_ROWS
        if "SELECT id, code FROM public.chains" in sql:
            return CHAIN_ROWS
        if "WHERE id = ANY" in sql:
            return [PRODUCT]
        raise AssertionError(f"FakePool got unexpected SQL: {sql}")

    async def fetchrow(self, sql: str, *args: Any) -> dict[str, Any] | None:
        self.seen_sql.append(sql)
        if "WHERE ean = $1" in sql:
            return PRODUCT
        return None

    async def fetchval(self, sql: str, *args: Any) -> None:
        self.seen_sql.append(sql)
        return None


@pytest.fixture()
def client_factory(monkeypatch):
    """Build a TestClient around the REAL v2 router with a swapped-in FakePool."""
    from fastapi import FastAPI

    # Lazy import + limiter reset (see module docstring; tests/test_v2_search_39.py).
    import service.routers.v2 as v2
    from service.ratelimit import SlidingWindowRateLimiter

    v2._limiter = SlidingWindowRateLimiter(100_000)

    def _make(pool: FakePool) -> TestClient:
        monkeypatch.setattr(v2, "_v2db", lambda: pool)
        app = FastAPI()
        app.include_router(v2.router, prefix="/v2")
        return TestClient(app)

    return _make


def _akcija(client_factory, pool: FakePool) -> dict[str, Any]:
    # date pinned so the test never depends on the real clock
    client = client_factory(pool)
    r = client.get(
        "/v2/products/1234567890123/", params={"date": CLAIM_DATE.isoformat()}
    )
    assert r.status_code == 200, r.text
    chains = r.json()["chains"]
    assert len(chains) == 1
    assert chains[0]["akcija"] is not None
    return chains[0]["akcija"]


# --------------------------------------------------------------------------
# Falsifiers: these FAIL against the pre-#38 router and PASS with the fix
# --------------------------------------------------------------------------


def test_branch_own_30d_low_beats_another_branch_low(client_factory):
    # The F07 claim itself. Synthetic: branch 10 sells at 9.99 (akcija),
    # and branch 10's OWN published 30-day low is 12.99 — 9.99 is a genuine
    # reduction AT THAT BRANCH. Branch 11 published 7.99 (it charged less
    # before). Pre-fix, the chain-wide minimum 7.99 accused the claim:
    # 9.99 >= 7.99 -> not-genuine. Post-fix the claim is judged against
    # branch 10's own figure: 9.99 < 12.99 -> genuine.
    pool = FakePool(
        latest_rows=[
            _latest_row(
                store_id=10,
                regular=Decimal("12.99"),
                special=Decimal("9.99"),
                best30=Decimal("12.99"),
            ),
            _latest_row(
                store_id=11,
                regular=Decimal("10.99"),
                special=None,
                best30=Decimal("7.99"),
            ),
        ],
        history_rows=[],
    )
    akcija = _akcija(client_factory, pool)
    assert akcija["verdict"] == "genuine"  # pre-fix: "not-genuine"
    assert akcija["current_price"] == 9.99
    assert akcija["reference"] == "best_price_30"
    assert akcija["reference_min"] == 12.99  # pre-fix: 7.99 (another branch)
    assert akcija["best_price_30"] == 12.99  # the shown reference is the branch's own


def test_history_is_the_claimed_branch_own(client_factory):
    # The claim's parenthetical: the history query omitted store_id, so
    # another branch's cheap history set the reference. Synthetic: branch 10
    # sells at 9.99 (akcija) and its OWN history floor is 12.99 (two
    # distinct earlier days); branch 11's history shows 7.99. Pre-fix,
    # history_min was 7.99 across ALL stores -> 9.99 >= 7.99 -> not-genuine.
    # Post-fix the history is filtered to the claimed branch: history_min
    # 12.99 -> 9.99 < 12.99 -> genuine.
    pool = FakePool(
        latest_rows=[
            _latest_row(
                store_id=10,
                regular=Decimal("12.99"),
                special=Decimal("9.99"),
                best30=None,
            ),
            _latest_row(
                store_id=11, regular=Decimal("12.99"), special=None, best30=None
            ),
        ],
        history_rows=[
            _history_row(store_id=10, days_before_claim=5, price="12.99"),
            _history_row(store_id=10, days_before_claim=10, price="12.99"),
            _history_row(store_id=11, days_before_claim=5, price="7.99"),
            _history_row(store_id=11, days_before_claim=10, price="7.99"),
        ],
    )
    akcija = _akcija(client_factory, pool)
    assert akcija["verdict"] == "genuine"  # pre-fix: "not-genuine"
    assert akcija["reference"] == "history_min"
    assert akcija["history_min"] == 12.99  # pre-fix: 7.99 (another branch)
    assert akcija["reference_min"] == 12.99
    assert akcija["history_days"] == 2  # the branch's own two distinct days


def test_history_query_selects_store_id(client_factory):
    # The claim names the mechanism: "the history query omits store_id".
    # The history SQL must now carry branch attribution so the router can
    # scope history to the claimed branch (production rows: store_id NOT NULL).
    pool = FakePool(
        latest_rows=[
            _latest_row(
                store_id=10,
                regular=Decimal("12.99"),
                special=Decimal("9.99"),
                best30=None,
            )
        ],
        history_rows=[],
    )
    _akcija(client_factory, pool)
    history_sqls = [s for s in pool.seen_sql if "p.price_date >= $2::date" in s]
    assert len(history_sqls) == 1
    select_clause = history_sqls[0].split("FROM", 1)[0]
    assert "store_id" in select_clause  # pre-fix: absent from the SELECT


# --------------------------------------------------------------------------
# Guards / control: these pass on BOTH the pre-fix and the fixed router
# --------------------------------------------------------------------------


def test_fallback_chain_wide_when_branch_publishes_nothing(client_factory):
    # #104 semantics kept: when the claimed branch publishes no 30-day
    # figure of its own, the chain-wide published minimum is the only
    # evidence available and still decides (pinned by
    # test_v2_akcija_wiring.py::test_chain_best_spans_all_stores).
    pool = FakePool(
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
    )
    akcija = _akcija(client_factory, pool)
    assert akcija["verdict"] == "not-genuine"
    assert akcija["reference"] == "best_price_30"
    assert akcija["reference_min"] == 2.49  # the chain-wide fallback


def test_branch_own_history_still_accuses(client_factory):
    # Control: the fix must not blanket-acquit. The claimed branch's OWN
    # history floor (8.99) is below the sale price (9.99): the "akcija"
    # adds no discount AT THAT BRANCH -> not-genuine, reference history_min.
    pool = FakePool(
        latest_rows=[
            _latest_row(
                store_id=10,
                regular=Decimal("12.99"),
                special=Decimal("9.99"),
                best30=None,
            ),
            _latest_row(
                store_id=11, regular=Decimal("12.99"), special=None, best30=None
            ),
        ],
        history_rows=[
            _history_row(store_id=10, days_before_claim=5, price="8.99"),
            _history_row(store_id=10, days_before_claim=10, price="8.99"),
            _history_row(store_id=11, days_before_claim=5, price="12.99"),
            _history_row(store_id=11, days_before_claim=10, price="12.99"),
        ],
    )
    akcija = _akcija(client_factory, pool)
    assert akcija["verdict"] == "not-genuine"
    assert akcija["reference"] == "history_min"
    assert akcija["reference_min"] == 8.99  # the branch's OWN floor


def test_unattributed_history_rows_are_kept(client_factory):
    # Rows without store attribution (synthetic only — prices.store_id is
    # NOT NULL in production) are kept rather than silently dropped:
    # exclusion requires positive attribution to ANOTHER store.
    pool = FakePool(
        latest_rows=[
            _latest_row(
                store_id=10,
                regular=Decimal("12.99"),
                special=Decimal("9.99"),
                best30=None,
            )
        ],
        history_rows=[
            _history_row(store_id=None, days_before_claim=5, price="11.99"),
            _history_row(store_id=None, days_before_claim=10, price="11.99"),
        ],
    )
    akcija = _akcija(client_factory, pool)
    assert akcija["history_days"] == 2  # both unattributed days counted
    assert akcija["reference"] == "history_min"
    assert akcija["reference_min"] == 11.99
    assert akcija["verdict"] == "genuine"  # 9.99 < 11.99


def test_payload_shape_unchanged(client_factory):
    # The #104 response shape: the akcija payload keys are unchanged by #38.
    pool = FakePool(
        latest_rows=[
            _latest_row(
                store_id=10,
                regular=Decimal("12.99"),
                special=Decimal("9.99"),
                best30=Decimal("12.99"),
            )
        ],
        history_rows=[],
    )
    akcija = _akcija(client_factory, pool)
    assert set(akcija) == AKCIJA_KEYS
