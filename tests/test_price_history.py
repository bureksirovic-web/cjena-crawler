"""tests/test_price_history.py — unit tests for service/price_history.py.

Issue bureksirovic-web/cjena-hr#19, PHASE 1 (lane history-module). These
tests are PURE: no database, no network, no FastAPI app. The only injected
object is a fake ``db`` exposing fetch/fetchrow (the HistoryDb protocol).

Falsification standard: every rule in the module (range resolution, the
effective-price and availability rules, ISO week bucketing, weighted
averages, the national merge arithmetic, the 90-day chart split, the
product/town error paths) is asserted here against synthetic rows, so the
tests fail when the module's logic is stubbed out and pass with it.
"""

from __future__ import annotations

import asyncio
import datetime as dt
from decimal import Decimal

import pytest

from service.price_history import (
    DAILY_WINDOW_DAYS,
    MAX_HISTORY_DAYS,
    HistoryDb,
    ProductNotFoundError,
    RangeError,
    TownNotFoundError,
    aggregate_daily,
    aggregate_weekly,
    chart_split,
    compute_history,
    effective_price,
    is_available,
    merge_national_daily,
    resolve_range,
    week_start_of,
)

# --------------------------------------------------------------------------
# Fixtures — synthetic rows only
# --------------------------------------------------------------------------

TODAY = dt.date(2026, 12, 7)  # a Monday? no: 2026-12-07 is a Monday.


def _obs(day, chain_id, store_id, regular=None, special=None, available=True):
    return {
        "day": day,
        "chain_id": chain_id,
        "store_id": store_id,
        "regular_price": regular,
        "special_price": special,
        "available": available,
    }


# --------------------------------------------------------------------------
# Pure helpers
# --------------------------------------------------------------------------


def test_resolve_range_all_names():
    assert resolve_range("30d", TODAY) == (TODAY - dt.timedelta(days=30), TODAY)
    assert resolve_range("90d", TODAY) == (TODAY - dt.timedelta(days=90), TODAY)
    assert resolve_range("1y", TODAY) == (TODAY - dt.timedelta(days=365), TODAY)
    assert resolve_range("all", TODAY) == (
        TODAY - dt.timedelta(days=MAX_HISTORY_DAYS),
        TODAY,
    )


def test_resolve_range_unknown_raises():
    with pytest.raises(RangeError):
        resolve_range("60d", TODAY)
    with pytest.raises(RangeError):
        resolve_range("", TODAY)


def test_effective_price_is_least_with_fallbacks():
    # Both present: the lesser wins.
    assert effective_price(Decimal("2.99"), Decimal("1.99")) == Decimal("1.99")
    assert effective_price(Decimal("1.99"), Decimal("2.99")) == Decimal("1.99")
    # Equal: stable.
    assert effective_price(Decimal("2.50"), Decimal("2.50")) == Decimal("2.50")
    # One NULL: falls back to the other.
    assert effective_price(None, Decimal("1.99")) == Decimal("1.99")
    assert effective_price(Decimal("1.99"), None) == Decimal("1.99")
    # Both NULL: no price.
    assert effective_price(None, None) is None


def test_is_available_distinct_from_false():
    assert is_available(True) is True
    assert is_available(None) is True  # unknown is payable
    assert is_available(False) is False


def test_week_start_of_is_iso_monday():
    # 2026-12-06 is a Sunday; the ISO week started 2026-11-30 (Monday).
    assert week_start_of(dt.date(2026, 12, 6)) == dt.date(2026, 11, 30)
    # A Monday maps to itself.
    assert week_start_of(dt.date(2026, 11, 30)) == dt.date(2026, 11, 30)
    # 2026-12-07 is a Monday.
    assert week_start_of(TODAY) == dt.date(2026, 12, 7)


# --------------------------------------------------------------------------
# Pure aggregation
# --------------------------------------------------------------------------


def test_aggregate_daily_empty():
    assert aggregate_daily([]) == []


def test_aggregate_daily_excludes_unavailable_and_priceless():
    rows = [
        _obs(dt.date(2026, 12, 1), 1, 10, regular=Decimal("2.00")),
        # Explicitly unavailable: not payable, not charted.
        _obs(dt.date(2026, 12, 1), 1, 11, regular=Decimal("9.99"), available=False),
        # NULL available: payable, charted.
        _obs(dt.date(2026, 12, 1), 1, 12, regular=Decimal("3.00"), available=None),
        # Both prices NULL: no price to chart.
        _obs(dt.date(2026, 12, 1), 1, 13, regular=None, special=None),
    ]
    out = aggregate_daily(rows)
    assert len(out) == 1
    p = out[0]
    assert p["date"] == "2026-12-01"
    assert p["chain_id"] == 1
    assert p["min_price"] == 2.0
    assert p["max_price"] == 3.0
    assert p["avg_price"] == 2.5
    assert p["n_stores"] == 2  # stores 10 and 12
    assert p["n_observations"] == 2


def test_aggregate_daily_special_falls_back_and_uses_min():
    rows = [
        _obs(dt.date(2026, 12, 1), 1, 10, regular=None, special=Decimal("1.50")),
        _obs(dt.date(2026, 12, 1), 1, 11, regular=Decimal("2.00"), special=None),
    ]
    out = aggregate_daily(rows)
    assert out[0]["min_price"] == 1.5
    assert out[0]["max_price"] == 2.0


def test_aggregate_weekly_buckets_by_iso_week_weighted():
    # Week of 2026-11-30 (Mon) .. 2026-12-06 (Sun).
    rows = [
        _obs(dt.date(2026, 11, 30), 1, 10, regular=Decimal("1.00")),
        _obs(dt.date(2026, 12, 1), 1, 10, regular=Decimal("3.00")),
        # Same ISO week from a different store, and the following week.
        _obs(dt.date(2026, 12, 2), 1, 11, regular=Decimal("5.00")),
        _obs(dt.date(2026, 12, 7), 1, 10, regular=Decimal("9.00")),
    ]
    out = aggregate_weekly(rows)
    assert len(out) == 2
    w1, w2 = out
    assert w1["week_start"] == "2026-11-30"
    assert w1["min_price"] == 1.0
    assert w1["max_price"] == 5.0
    # Weighted average over ALL observations, not the average of daily means:
    # (1+3+5)/3 = 3.0 (daily-mean average would be (2+5)/2 = 3.5 — differ here).
    assert w1["avg_price"] == 3.0
    assert w1["n_stores"] == 2
    assert w1["n_days"] == 3  # 11-30, 12-01, 12-02
    assert w1["n_observations"] == 3
    assert w2["week_start"] == "2026-12-07"
    assert w2["avg_price"] == 9.0


def test_aggregate_weekly_avg_rounds_half_up_like_sql():
    # avg = (1.00 + 1.01)/2 = 1.005 -> SQL round(x,2) = 1.01 (halves away
    # from zero). Decimal quantise ROUND_HALF_UP must agree.
    rows = [
        _obs(dt.date(2026, 12, 1), 1, 10, regular=Decimal("1.00")),
        _obs(dt.date(2026, 12, 1), 1, 11, regular=Decimal("1.01")),
    ]
    assert aggregate_weekly(rows)[0]["avg_price"] == 1.01


def test_merge_national_daily_single_rows_pass_through():
    rows = [
        {
            "chain_id": 1,
            "price_date": dt.date(2026, 12, 1),
            "min_price": Decimal("1.00"),
            "max_price": Decimal("3.00"),
            "avg_price": Decimal("2.00"),
        }
    ]
    out = merge_national_daily(rows)
    assert out == [
        {
            "date": "2026-12-01",
            "chain_id": 1,
            "min_price": 1.0,
            "avg_price": 2.0,
            "max_price": 3.0,
        }
    ]


def test_merge_national_daily_merges_and_reweights():
    rows = [
        {
            "chain_id": 1,
            "price_date": dt.date(2026, 12, 1),
            "min_price": Decimal("1.00"),
            "max_price": Decimal("3.00"),
            "avg_price": Decimal("2.00"),
        },
        {
            "chain_id": 1,
            "price_date": dt.date(2026, 12, 1),
            "min_price": Decimal("0.50"),
            "max_price": Decimal("4.00"),
            "avg_price": Decimal("2.30"),
        },
        # Different chain: NOT merged.
        {
            "chain_id": 2,
            "price_date": dt.date(2026, 12, 1),
            "min_price": Decimal("9.00"),
            "max_price": Decimal("9.00"),
            "avg_price": Decimal("9.00"),
        },
    ]
    out = merge_national_daily(rows)
    assert len(out) == 2
    a, b = out
    assert a["chain_id"] == 1
    assert a["min_price"] == 0.5  # min of mins
    assert a["max_price"] == 4.0  # max of maxes
    # Endpoint arithmetic: (2.00*1 + 2.30)/2 = 2.15
    assert a["avg_price"] == 2.15
    assert b["chain_id"] == 2
    # sorted by (date, chain_id)
    assert out == sorted(out, key=lambda p: (p["date"], p["chain_id"]))


def test_chart_split_at_90_day_boundary():
    to_date = dt.date(2026, 12, 7)
    cutoff = to_date - dt.timedelta(days=DAILY_WINDOW_DAYS)  # 2026-09-08
    history = {
        "to": to_date.isoformat(),
        "points": [
            {"date": (cutoff - dt.timedelta(days=1)).isoformat()},  # before cutoff
            {"date": cutoff.isoformat()},  # exactly cutoff -> NOT in daily
            {"date": (cutoff + dt.timedelta(days=1)).isoformat()},  # in daily
        ],
        "weekly": [
            {"week_start": "2026-08-31"},  # before the cutoff week
            {"week_start": "2026-09-07"},  # week_start_of(cutoff) -> included
            {"week_start": "2026-09-14"},  # after the cutoff week
        ],
    }
    out = chart_split(history)
    assert out["cutoff"] == cutoff.isoformat()
    assert [p["date"] for p in out["daily"]] == [
        (cutoff + dt.timedelta(days=1)).isoformat()
    ]
    assert [w["week_start"] for w in out["weekly"]] == ["2026-08-31", "2026-09-07"]


# --------------------------------------------------------------------------
# compute_history — injected fake db, no database anywhere
# --------------------------------------------------------------------------


class FakeDbArgumentError(RuntimeError):
    """Emulates asyncpg's error when an int parameter exceeds the PostgreSQL
    integer (int32) range — the P2 review finding (Codex, PR #6)."""


class FakeDb:
    """Routes queries by substring; records every call for assertions."""

    def __init__(
        self,
        products=None,
        chains=None,
        towns=None,
        stores=None,
        chain_products=None,
        obs=None,
        chain_prices=None,
        weekly=None,
    ):
        self.products = products or {}  # keyed by ('ean'|'id', value) -> row
        self.chains = chains or []
        self.towns = towns or {}
        self.stores = stores or []
        self.chain_products = chain_products or []
        self.obs = obs or []
        self.chain_prices = chain_prices or []
        self.weekly = weekly or []
        self.calls: list[tuple[str, tuple]] = []

    async def fetch(self, query, *args):
        self.calls.append((query, args))
        q = " ".join(query.split())
        if "FROM public.chains" in q and "WHERE" not in q:
            return self.chains
        if "FROM public.chains WHERE code = ANY" in q:
            codes = {c["code"]: c["id"] for c in self.chains}
            return [{"id": codes[a]} for a in args[0] if a in codes]
        if "FROM public.chain_products" in q:
            pid, chain_ids = args
            return [
                r
                for r in self.chain_products
                if r["product_id"] == pid
                and (chain_ids is None or r["chain_id"] in chain_ids)
            ]
        if "v_store_town" in q:
            return [{"store_id": s} for s in self.stores]
        if "spans_to_days" in q:
            # Emulate the real SQL's filters: chain_product ids and store ids.
            cp_ids, store_ids = args[2], args[3]
            allowed_chains = {
                cp["chain_id"] for cp in self.chain_products if cp["id"] in cp_ids
            }
            return [
                r
                for r in self.obs
                if r["chain_id"] in allowed_chains and r["store_id"] in store_ids
            ]
        if "FROM public.chain_prices" in q:
            pid = args[0]
            return [r for r in self.chain_prices if r["product_id"] == pid]
        if "cjena.chain_weekly" in q:
            pid = args[0]
            return [r for r in self.weekly if r["product_id"] == pid]
        raise AssertionError(f"unexpected query: {q}")

    async def fetchrow(self, query, *args):
        self.calls.append((query, args))
        q = " ".join(query.split())
        if "FROM public.products WHERE ean" in q:
            return self.products.get(("ean", args[0]))
        if "FROM public.products WHERE id" in q:
            val = args[0]
            # Emulate PostgreSQL: integer parameters outside int32 raise a
            # DB argument error, not an empty result.
            if not (-(2**31) <= val <= 2**31 - 1):
                raise FakeDbArgumentError(f"value {val} is out range for type integer")
            return self.products.get(("id", val))
        if "FROM cjena.towns" in q:
            return self.towns.get(args[0])
        raise AssertionError(f"unexpected query: {q}")


PRODUCT = {
    "id": 7,
    "ean": "3856013110512",
    "brand": "TEST",
    "name": "Test product",
    "quantity": Decimal("1.0"),
    "unit": "l",
}
CHAINS = [
    {"id": 1, "code": "lidl"},
    {"id": 2, "code": "konzum"},
]


def test_history_db_protocol_is_structural():
    # The fake satisfies the protocol without inheriting from anything;
    # service.db.ro.ReadOnlyDatabase exposes fetch/fetchrow too.
    assert isinstance(FakeDb(), HistoryDb)


def test_compute_history_unknown_range_raises_before_touching_db():
    db = FakeDb()
    with pytest.raises(RangeError):
        asyncio.run(compute_history(db, "3856013110512", range_name="2w", today=TODAY))
    assert db.calls == []  # no query issued at all


def test_compute_history_product_not_found():
    db = FakeDb()
    with pytest.raises(ProductNotFoundError):
        asyncio.run(compute_history(db, "0000000000000", today=TODAY))
    # EAN lookup AND the numeric-id fallback were both tried. normalize_barcode
    # leaves an all-zeros 13-digit code untouched (degenerate), and the id
    # fallback casts the digits to int.
    keys = [a[0] for q, a in db.calls if "FROM public.products" in q]
    assert keys == ["0000000000000", 0]


def test_compute_history_unknown_13digit_ean_raises_not_found():
    # P2 review finding (Codex, PR #6): a real 13-digit EAN exceeds the
    # PostgreSQL integer range, so the product-id fallback must be guarded.
    # Without the guard the DB argument error propagates instead of the
    # promised ProductNotFoundError; the fake db emulates that error, so
    # this test fails on an unguarded module and passes on the guarded one.
    db = FakeDb()
    with pytest.raises(ProductNotFoundError):
        asyncio.run(compute_history(db, "3850334000781", today=TODAY))
    # The guarded fallback never sent the out-of-range value to the DB.
    assert not any("WHERE id = $1" in q for q, _ in db.calls)


def test_compute_history_product_id_fallback():
    # A bare numeric identifier that is not an EAN is retried as product id.
    db = FakeDb(products={("id", 42): PRODUCT})
    out = asyncio.run(compute_history(db, "42", today=TODAY))
    assert out["product"]["ean"] == "3856013110512"


def test_compute_history_ean_normalised_before_lookup():
    db = FakeDb(products={("ean", "3856013110512"): PRODUCT})
    # Leading zeros stripped by normalize_barcode before the query.
    out = asyncio.run(compute_history(db, "03856013110512", today=TODAY))
    assert out["product"]["brand"] == "TEST"
    assert out["from"] == (TODAY - dt.timedelta(days=90)).isoformat()
    assert out["to"] == TODAY.isoformat()
    assert out["scope"] == "national"
    assert out["label"] == "cijene u Hrvatskoj"


def test_compute_history_national_scope_shape():
    db = FakeDb(
        products={("ean", "3856013110512"): PRODUCT},
        chains=CHAINS,
        chain_prices=[
            {
                "product_id": 7,
                "chain_id": 1,
                "price_date": dt.date(2026, 12, 1),
                "min_price": Decimal("1.00"),
                "max_price": Decimal("2.00"),
                "avg_price": Decimal("1.50"),
            }
        ],
        weekly=[
            {
                "product_id": 7,
                "chain_id": 1,
                "week_start": dt.date(2026, 11, 30),
                "min_price": Decimal("1.00"),
                "max_price": Decimal("2.00"),
                "avg_price": Decimal("1.50"),
                "n_stores": 3,
                "n_days": 2,
            }
        ],
    )
    out = asyncio.run(compute_history(db, "3856013110512", today=TODAY))
    assert out["points"] == [
        {
            "date": "2026-12-01",
            "chain": "lidl",
            "chain_name": out["points"][0]["chain_name"],  # display name lookup
            "min_price": 1.0,
            "avg_price": 1.5,
            "max_price": 2.0,
        }
    ]
    assert out["weekly"][0]["week_start"] == "2026-11-30"
    assert out["weekly"][0]["n_days"] == 2
    assert out["weekly"][0]["chain"] == "lidl"
    # quantity Decimal -> float for JSON
    assert out["product"]["quantity"] == 1.0


def test_compute_history_town_scope_applies_rules_and_chain_filter():
    obs = [
        _obs(dt.date(2026, 12, 1), 1, 10, regular=Decimal("2.00")),
        _obs(dt.date(2026, 12, 1), 1, 11, regular=Decimal("9.99"), available=False),
        _obs(dt.date(2026, 12, 1), 2, 20, regular=Decimal("3.00")),  # excluded chain
    ]
    db = FakeDb(
        products={("ean", "3856013110512"): PRODUCT},
        chains=CHAINS,
        towns={"zagreb": {"id": 5, "slug": "zagreb", "name": "Zagreb"}},
        stores=[10, 11],
        chain_products=[
            {"id": 101, "product_id": 7, "chain_id": 1},
            {"id": 102, "product_id": 7, "chain_id": 2},
        ],
        obs=obs,
    )
    out = asyncio.run(
        compute_history(db, "3856013110512", town="zagreb", chains="lidl", today=TODAY)
    )
    assert out["scope"] == "town"
    assert out["town"] == "zagreb"
    assert out["label"] is None
    # Only chain 1 rows survive the chain filter; unavailable row excluded.
    assert [p["chain"] for p in out["points"]] == ["lidl"]
    p = out["points"][0]
    assert p["min_price"] == 2.0 and p["n_stores"] == 1
    assert p["n_observations"] == 1
    # The chain filter was applied at the chain_products query.
    cp_call = [a for q, a in db.calls if "FROM public.chain_products" in q][0]
    assert cp_call[1] == [1]


def test_compute_history_list_chain_codes_normalised_like_string_form():
    # P2 review finding (Codex, PR #6): the list form was forwarded
    # un-normalised, so chains=[" lidl "] matched no chain and returned no
    # history. Both forms must normalise identically (strip + lowercase).
    obs = [
        _obs(dt.date(2026, 12, 1), 1, 10, regular=Decimal("2.00")),
        _obs(dt.date(2026, 12, 1), 2, 20, regular=Decimal("3.00")),
    ]

    def make_db():
        return FakeDb(
            products={("ean", "3856013110512"): PRODUCT},
            chains=CHAINS,
            towns={"zagreb": {"id": 5, "slug": "zagreb", "name": "Zagreb"}},
            stores=[10, 20],
            chain_products=[
                {"id": 101, "product_id": 7, "chain_id": 1},
                {"id": 102, "product_id": 7, "chain_id": 2},
            ],
            obs=obs,
        )

    via_list = asyncio.run(
        compute_history(
            make_db(), "3856013110512", town="zagreb", chains=[" lidl "], today=TODAY
        )
    )
    via_string = asyncio.run(
        compute_history(
            make_db(), "3856013110512", town="zagreb", chains="LIDL", today=TODAY
        )
    )
    # Same history either way — and non-empty (the un-fixed module returned
    # an empty points list for the list form).
    assert via_list == via_string
    assert len(via_list["points"]) == 1
    assert via_list["points"][0]["chain"] == "lidl"


def test_compute_history_town_not_found():
    db = FakeDb(products={("ean", "3856013110512"): PRODUCT}, chains=CHAINS)
    with pytest.raises(TownNotFoundError):
        asyncio.run(compute_history(db, "3856013110512", town="atlantis", today=TODAY))


def test_compute_history_unknown_chain_id_renders_unknown():
    obs = [_obs(dt.date(2026, 12, 1), 99, 10, regular=Decimal("2.00"))]
    db = FakeDb(
        products={("ean", "3856013110512"): PRODUCT},
        chains=CHAINS,
        towns={"zagreb": {"id": 5, "slug": "zagreb", "name": "Zagreb"}},
        stores=[10],
        chain_products=[{"id": 101, "product_id": 7, "chain_id": 99}],
        obs=obs,
    )
    out = asyncio.run(compute_history(db, "3856013110512", town="zagreb", today=TODAY))
    assert out["points"][0]["chain"] == "unknown"
