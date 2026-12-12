"""One typed line can share evaluation work without sharing store identity."""

import asyncio
from datetime import date
from decimal import Decimal

from service import basket_lines as bl
from service.routers import v2

DAY = date(2026, 12, 11)
D = Decimal


def listing(cp_id, product_id, name, unit, quantity):
    return {
        "id": cp_id,
        "product_id": product_id,
        "code": str(cp_id),
        "name": name,
        "category": "",
        "unit": unit,
        "quantity": quantity,
    }


def quote(cp_id, store, price, *, regular=None, special=None, unit_price=None):
    return {
        "chain_product_id": cp_id,
        "store_id": store,
        "eff_price": price,
        "regular_price": price if regular is None else regular,
        "special_price": special,
        "unit_price": unit_price,
    }


class CheckedQuote(dict):
    fields = {
        "chain_product_id",
        "store_id",
        "eff_price",
        "regular_price",
        "special_price",
        "unit_price",
    }

    def __getitem__(self, key):
        assert key in self.fields, f"evaluator read an unkeyed quote field: {key}"
        return super().__getitem__(key)

    def get(self, key, default=None):
        assert key in self.fields, f"evaluator read an unkeyed quote field: {key}"
        return super().get(key, default)

    def __contains__(self, key):
        assert key in self.fields, f"evaluator checked an unkeyed quote field: {key}"
        return super().__contains__(key)


def stub_line(monkeypatch, listings, quotes, chains, *, scores=None):
    scores = scores or {cp["product_id"]: 0.9 for cp in listings}
    calls = []
    evaluate = bl._evaluate_candidate

    class DB:
        async def fetch(self, sql, *args):
            if "FROM public.products" in sql:
                return [{"id": pid, "ean": str(pid)} for pid in scores]
            assert "FROM public.chain_products" in sql
            return listings

    async def match(*args, **kwargs):
        return list(scores.items())

    async def prices(ids, as_of, stores):
        assert as_of == DAY
        assert stores == list(chains)
        return [row for row in quotes if row["chain_product_id"] in ids]

    def count(row, cp_by_id, product_by_id, family, chain):
        calls.append((row, family, chain))
        return evaluate(CheckedQuote(row), cp_by_id, product_by_id, family, chain)

    monkeypatch.setattr(v2, "_v2db", DB)
    monkeypatch.setattr(v2, "_search_matched_product_ids", match)
    monkeypatch.setattr(v2, "_latest_prices", prices)
    monkeypatch.setattr(bl, "_evaluate_candidate", count)

    def lookup(query="kava", amount=D(1), unit="kg", family=bl.QuantityFamily.MASS):
        line = bl.QueryLine(0, query, amount, unit, family)
        return asyncio.run(
            bl._query_line_candidates(line, list(chains), [1, 2], DAY, chains)
        )

    return lookup, calls


def test_repeated_quotes_share_one_evaluation_per_distinct_price(monkeypatch):
    lookup, calls = stub_line(
        monkeypatch,
        [listing(10, 100, "Kava mljevena 250 g", "kg", "0.25 kg")],
        [
            quote(10, 1, D("2.50")),
            quote(10, 2, D("2.50")),
            quote(10, 3, D("2.70")),
        ],
        {1: "lidl", 2: "lidl", 3: "lidl", 4: "pivac"},
    )

    winners, suggestions = lookup()
    assert {
        store: (cand.store_id, cand.eff_price) for store, cand in winners.items()
    } == {
        1: (1, D("2.50")),
        2: (2, D("2.50")),
        3: (3, D("2.70")),
    }
    assert winners[1] is not winners[2]
    assert suggestions == [
        {
            "ean": "100",
            "name": "Kava mljevena 250 g",
            "pack": "0,25 kg",
            "pack_quantity": 0.25,
            "pack_count": 4,
            "unit": "kg",
        }
    ]
    assert [row["eff_price"] for row, _, _ in calls] == [D("2.50"), D("2.70")]
    again, suggestions = lookup(amount=D("0.5"))
    assert again == winners
    assert suggestions[0]["pack_count"] == 2
    assert [row["eff_price"] for row, _, _ in calls] == [D("2.50"), D("2.70")] * 2


def test_pivac_quote_basis_and_interleaved_ties_keep_distinct_store_order(monkeypatch):
    # The same unit quote is a fallback when it equals the regular or
    # special price. Neither equivalence nor chain can be inferred from eff_price.
    rows = [
        quote(
            10, 1, D("0.18"), regular=D("0.21"), special=D("0.18"), unit_price=D("0.21")
        ),
        quote(
            10, 9, D("0.18"), regular=D("0.20"), special=D("0.18"), unit_price=D("0.21")
        ),
        quote(
            10, 2, D("0.18"), regular=D("0.21"), special=D("0.18"), unit_price=D("0.21")
        ),
        quote(
            10, 3, D("0.18"), regular=D("0.21"), special=D("0.18"), unit_price=D("0.21")
        ),
        quote(10, 5, D("0.18"), special=D("0.21"), unit_price=D("0.21")),
        quote(
            10, 7, D("0.18"), regular=D("0.21"), special=D("0.18"), unit_price=D("0.28")
        ),
        quote(10, 4, D("0.18"), special=D("0.20"), unit_price=D("0.21")),
        quote(10, 6, None),
        quote(10, 8, D(0)),
    ]
    lookup, calls = stub_line(
        monkeypatch,
        [listing(10, 100, "Jaja M 10/1", "kom", "1")],
        rows,
        {store: "lidl" if store == 3 else "pivac" for store in range(1, 10)},
    )

    winners, suggestions = lookup("jaja", D(10), None, None)
    assert list(winners) == [9, 3, 7, 4, 1, 2, 5]
    assert all(cand.store_id == store for store, cand in winners.items())
    assert [cand.pack_base for cand in winners.values()] == [D(10)] * 4 + [D(1)] * 3
    assert [cand.unit_price for cand in winners.values()] == [D("0.018")] * 4 + [
        D("0.18")
    ] * 3
    assert suggestions == [
        {
            "ean": "100",
            "name": "Jaja M 10/1",
            "pack": "1 kom",
            "pack_quantity": 1.0,
            "pack_count": 10,
            "unit": "kom",
        }
    ]
    assert sorted(row["store_id"] for row, _, _ in calls) == [1, 3, 4, 5, 6, 7, 8, 9]


def test_family_uses_distinct_stores_and_keeps_winner_and_suggestion_ties(monkeypatch):
    listings = [
        listing(10, 100, "Sok 250 g", "kg", "0.25 kg"),
        listing(11, 101, "Sok 500 g", "kg", "0.5 kg"),
        listing(12, 102, "Sok 750 g", "kg", "0.75 kg"),
        listing(13, 103, "Sok 1 kg", "kg", "1 kg"),
        listing(20, 200, "Sok 500 ml", "l", "0.5 l"),
        listing(21, 201, "Sok 500 ml", "l", "0.5 l"),
        listing(22, 202, "Sok 1 l", "l", "1 l"),
    ]
    lookup, _ = stub_line(
        monkeypatch,
        listings,
        [quote(cp, 1, D("0.50")) for cp in (10, 11, 12, 13)]
        + [
            quote(21, 4, D("2.00")),
            quote(20, 2, D("2.00")),
            quote(21, 2, D("2.00")),
            quote(22, 3, D("3.00")),
        ],
        {store: "lidl" for store in range(1, 5)},
        scores={100: 0.9, 101: 0.9, 102: 0.9, 103: 0.9, 200: 0.8, 201: 0.9, 202: 0.7},
    )

    winners, suggestions = lookup("sok", D(1), None, None)
    assert [(store, cand.cp_id) for store, cand in winners.items()] == [
        (2, 20),
        (4, 21),
        (3, 22),
    ]
    assert {cand.family for cand in winners.values()} == {bl.QuantityFamily.VOLUME}
    assert [suggestion["ean"] for suggestion in suggestions] == ["201", "200", "202"]
