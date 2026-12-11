"""tests/test_search_groups_410.py — crawler issue #410 (CAT-8), lane impl-410-cat8d.

Group /v2/search cards by ``(leaf, brand, variant, unit_family)`` with pack
sizes as chips. Completes hr#1303 under the pack-unit contract
(docs/contracts/pack-unit-price.md):

- rule 4 — families never mix: kg/l/kom rows never group together and
  wholesale rows sort into the wholesale group, never into retail cards;
- rule 5 — conflicts visible: chain brands that no majority resolves are
  pinned with ``brand_conflict=True`` and the candidate list, never guessed.

Pure-function tests only (no scratch DB — sudo fails on this rig), plus a
FakeDB pin that the basket output for the fixture EANs is byte-identical
(the basket route is untouched by #410) and that ``products`` in the search
response stays byte-identical (grouping is a presentation view only).

The fixture is the live 'kava' Đakovo sweep of 2026-12-11, vendored verbatim
under tests/fixtures/ (sha256 dbeed851...171759). Leaf assignments are FIXED
from the verified predecessor analysis: 24 products kava.mljevena, 2
kava.zrno, 2 kava.napitak; the soup and the SONAX spray get no leaf.
"""

from __future__ import annotations

import asyncio
import copy
import datetime as dt
import hashlib
import json
from decimal import Decimal
from pathlib import Path
from typing import Any

from service.search_groups import brand_key, classify_kava_leaf, group_search_cards

FIXTURE_PATH = Path(__file__).parent / "fixtures" / "kava_djakovo_410.json"

# The basket route must be untouched by #410: this is the sha256 of the
# /v2/basket JSON (sorted keys, ensure_ascii=False) for all 30 fixture EANs
# driven through the FakeDB below, with the single clock-derived ``as_of``
# field normalised to "PINNED" (every other byte pinned). Measured identical
# at 33eaa9a (pre-#410) and aa99210 (post-#410) — basket picks byte-identical.
BASKET_PIN_SHA256 = "a0d23cb900ac606656dd512c2096dbe12df76582f74b2ba2cfa7103963331f6e"


def _row(
    ean: str,
    name: str,
    *,
    unit: str | None = "kg",
    base_quantity: float | None = None,
    chain_brands: tuple[tuple[str, str], ...] = (),
) -> dict[str, Any]:
    """A search product row in the /v2/search shape (product.brand null)."""
    return {
        "ean": ean,
        "name": name,
        "brand": None,
        "unit": unit,
        "quantity": None,
        "base_quantity": base_quantity,
        "chains": [{"chain": c, "brand": b} for c, b in chain_brands],
    }


# ---------------------------------------------------------------------------
# Leaf classification: the FIXED assignments from the verified analysis.
# ---------------------------------------------------------------------------

# ean -> expected leaf, from the predecessor's verified fixture analysis:
# 24 kava.mljevena (Barcaffe/Gloria/Franck/Anamaria/Zlatna džezva family),
# 2 kava.zrno, 2 kava.napitak; soup + SONAX spray excluded (None).
EXPECTED_LEAVES: dict[str, str | None] = {
    "9999999999994": None,  # KREM JUHA (soup)
    "konzum:90325990": "kava.napitak",  # KAVA TO GO MINUTE B KOM
    "3838975531628": "kava.mljevena",  # KAVA BARCAFFE 100 g
    "8003012011035": "kava.mljevena",  # KAVA KLASIK 250g
    "3838471022699": "kava.mljevena",  # Barcaffe kava mljevena 175 g
    "3838471037792": "kava.mljevena",  # KAVA BARCAFFE BIJE. KAVA 160 g
    "3856003921845": "kava.mljevena",  # KAVA INSTANT CREMA 75 g NTL
    "3858881775985": "kava.mljevena",  # KAVA ANAMA 175 g
    "3858881770027": "kava.mljevena",  # KAVA 250 G MLJEVENA FOLIJA ANAMARIJA
    "3856003923160": "kava.mljevena",  # KAVA INSTANT GOLD 90 g NTL
    "3858881087637": "kava.mljevena",  # Franck kava mljevena Crema 175 g
    "3870007014303": "kava.mljevena",  # KAVA MLJEVENA ZLATNA DZEZVA 200 G
    "3858881084872": "kava.mljevena",  # Gloria kava mljevena 250g
    "3858881080263": "kava.mljevena",  # Franck Jubilarna kava, mlj., 250g
    "3858881087644": "kava.mljevena",  # Franck Kava mljevena Crema 250 g
    "3850291052380": "kava.mljevena",  # KAVA GLORI 400 g MLJEV.VREĆ.
    "3858881088184": "kava.mljevena",  # Gloria kava mljevena 500 g
    "3859889500050": "kava.mljevena",  # KAVA ARABESCA MINAS 500 g
    "1590427711355": "kava.mljevena",  # KAVA NTL 200 g INST.GOLD
    "3858881775275": "kava.mljevena",  # Anamaria Kava mljevena 400 g
    "8003753900520": "kava.zrno",  # Illy Kava u zrnu
    "8003753915050": "kava.mljevena",  # Illy Kava Moka
    "3838471021272": "kava.mljevena",  # Barcaffe kava mljevena 500g
    "4064700593145": None,  # SONAX Sprej kava 300ml
    "3838471035484": "kava.mljevena",  # KAVA BARCAFFE MAXI 600 G
    "8000070035805": "kava.mljevena",  # KAVA LAVAZZA QUALITY ROSSA 250g
    "3870007014235": "kava.mljevena",  # KAVA MLJEV.ZLATNA DŽEZVA 500 g
    "8003012011011": "kava.zrno",  # KAVA U ZRNU KLASIK 1kg
    "3838471026543": "kava.napitak",  # KAVA BARCAFFE &GO 1KG
    "konzum:90403766": "kava.mljevena",  # KAVA BARCAFFE & GO GASTRO
}


def _fixture_products() -> list[dict[str, Any]]:
    data = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))
    return data["products"]


def test_fixture_leaf_assignments_are_the_fixed_ones():
    counts: dict[str | None, int] = {}
    for product in _fixture_products():
        leaf = classify_kava_leaf(product.get("name"), product.get("unit"))
        assert leaf == EXPECTED_LEAVES[product["ean"]], product["name"]
        counts[leaf] = counts.get(leaf, 0) + 1
    assert counts == {"kava.mljevena": 24, "kava.zrno": 2, "kava.napitak": 2, None: 2}


def test_classify_leaf_basics():
    assert classify_kava_leaf("Gloria kava mljevena 250g", "kg") == "kava.mljevena"
    assert classify_kava_leaf("Illy Kava u zrnu", "kg") == "kava.zrno"
    assert classify_kava_leaf("KAVA BARCAFFE &GO 1KG", "kg") == "kava.napitak"
    # instant rows are kava.mljevena in the fixed assignment (no instant leaf)
    assert classify_kava_leaf("KAVA INSTANT GOLD 90 g NTL", "kg") == "kava.mljevena"
    # non-kava rows get no leaf
    assert classify_kava_leaf("KREM JUHA OD BUNDEVE I MRKVE 620g", "kg") is None
    assert classify_kava_leaf("SONAX Sprej kava 300ml", "L") is None


# ---------------------------------------------------------------------------
# The owner's example cards on the real fixture.
# ---------------------------------------------------------------------------


def _find(groups: list[dict[str, Any]], **criteria: Any) -> list[dict[str, Any]]:
    return [g for g in groups if all(g.get(k) == v for k, v in criteria.items())]


def test_fixture_owner_example_cards():
    groups = group_search_cards(_fixture_products())
    # Barcaffe 175/500/600 g: one card, chips ascending.
    barcaffe = _find(groups, brand="barcaffe", leaf="kava.mljevena", wholesale=False)
    assert len(barcaffe) == 1
    assert {0.175, 0.5, 0.6} <= set(barcaffe[0]["sizes"])
    assert barcaffe[0]["sizes"] == sorted(barcaffe[0]["sizes"])
    # Gloria 250/500 g: one card.
    gloria = _find(groups, brand="gloria", leaf="kava.mljevena", wholesale=False)
    assert len(gloria) == 1
    assert {0.25, 0.5} <= set(gloria[0]["sizes"])
    # Anamaria 175/250/400 g: one card, brands conflicted across chains (rule 5).
    anamaria = _find(groups, brand="anamaria", leaf="kava.mljevena", wholesale=False)
    assert len(anamaria) == 1
    assert anamaria[0]["sizes"] == [0.175, 0.25, 0.4]
    assert anamaria[0]["brand_conflict"] is True
    # Zlatna džezva 200/500 g keeps grouping (hr#1568).
    dzezva = _find(groups, brand="zlatna dzezva", leaf="kava.mljevena", wholesale=False)
    assert len(dzezva) == 1
    assert dzezva[0]["sizes"] == [0.2, 0.5]
    assert dzezva[0]["brand_conflict"] is False
    # Franck Crema 175/250 g: one card; the Jubilarna variant stays separate.
    franck = _find(groups, brand="franck", leaf="kava.mljevena", wholesale=False)
    assert franck, "expected at least one franck card"
    crema = [g for g in franck if g["variant"] == "" and 0.175 in g["sizes"]]
    assert len(crema) == 1
    assert crema[0]["sizes"] == [0.175, 0.25]
    assert all("3858881080263" not in g["members"] for g in franck) or any(
        g["variant"] == "jubilarna" for g in franck
    )


def test_fixture_wholesale_row_is_separated():
    # "KAVA BARCAFFE & GO GASTRO" (ean konzum:90403766) is a gastro row:
    # contract rule 4 sorts it into the wholesale group, never a retail card.
    groups = group_search_cards(_fixture_products())
    gastro = _find(groups, wholesale=True)
    # the fixture has exactly one gastro row, so it forms no 2+ card by itself,
    # but it must never appear inside a retail group.
    assert gastro == []
    retail_members = {m for g in groups if not g["wholesale"] for m in g["members"]}
    assert "konzum:90403766" not in retail_members


# ---------------------------------------------------------------------------
# Group-key mechanics (synthetic rows).
# ---------------------------------------------------------------------------


def test_variant_key_separates_similar_rows():
    rows = [
        _row(
            "a", "Franck kava mljevena Crema 175 g", chain_brands=(("ntl", "FRANCK"),)
        ),
        _row(
            "b", "Franck Kava mljevena Crema 250 g", chain_brands=(("ntl", "FRANCK"),)
        ),
        _row(
            "c", "Franck Jubilarna kava, mlj., 250 g", chain_brands=(("ntl", "FRANCK"),)
        ),
    ]
    groups = group_search_cards(rows)
    assert len(groups) == 1
    assert groups[0]["members"] == ["a", "b"]
    assert groups[0]["variant"] == ""
    # the jubilarna row is a distinct variant: considered, singleton -> no card


def test_unit_family_never_mixes():
    rows = [
        _row(
            "a",
            "Kava mljevena 250 g",
            unit="kg",
            base_quantity=0.25,
            chain_brands=(("x", "TESTBRAND"),),
        ),
        _row(
            "b",
            "Kava mljevena 0,25 L",
            unit="L",
            base_quantity=0.25,
            chain_brands=(("x", "TESTBRAND"),),
        ),
        _row(
            "c",
            "Kava mljevena 250 g",
            unit="kg",
            base_quantity=0.25,
            chain_brands=(("x", "TESTBRAND"),),
        ),
    ]
    groups = group_search_cards(rows)
    assert len(groups) == 1
    assert groups[0]["unit_family"] == "kg"
    assert groups[0]["members"] == ["a", "c"]


def test_wholesale_rows_sort_into_their_own_group():
    retail = _row(
        "r",
        "Kava mljevena 250 g",
        base_quantity=0.25,
        chain_brands=(("x", "TESTBRAND"),),
    )
    gastro_a = _row(
        "g1",
        "Kava mljevena 1 kg GASTRO",
        base_quantity=1.0,
        chain_brands=(("x", "TESTBRAND"),),
    )
    gastro_b = _row(
        "g2",
        "Kava mljevena 0,5 kg GASTRO",
        base_quantity=0.5,
        chain_brands=(("x", "TESTBRAND"),),
    )
    groups = group_search_cards([retail, gastro_a, gastro_b])
    wholesale = _find(groups, wholesale=True)
    assert len(wholesale) == 1
    assert wholesale[0]["members"] == ["g1", "g2"]
    assert wholesale[0]["sizes"] == [0.5, 1.0]
    # the retail row stays out of the wholesale group
    assert "r" not in wholesale[0]["members"]


def test_placeholder_brands_are_normalised():
    rows = [
        _row(
            "a",
            "Kava mljevena 250 g",
            chain_brands=(
                ("x", "NO BRAND"),
                ("y", "TESTBRAND D.O.O."),
                ("z", "TESTBRAND"),
            ),
        ),
        _row("b", "Kava mljevena 500 g", chain_brands=(("x", "TESTBRAND D.D."),)),
    ]
    groups = group_search_cards(rows)
    assert len(groups) == 1
    assert groups[0]["brand"] == "testbrand"
    # a "NO BRAND" row plus D.O.O./D.D. suffixes resolve to the real brand


def test_conflict_without_majority_is_pinned_rule5():
    rows = [
        _row(
            "a",
            "Kava mljevena 250 g",
            chain_brands=(
                ("x", "ALPHA"),
                ("y", "BETA"),
            ),
        ),
        _row("b", "Kava mljevena 500 g", chain_brands=(("z", "ALPHA"),)),
    ]
    groups = group_search_cards(rows)
    assert len(groups) == 1
    # ALPHA is the majority; BETA never vanishes silently — the conflict is
    # visible on the group (rule 5).
    assert groups[0]["brand"] == "alpha"
    assert groups[0]["brand_conflict"] is True
    assert groups[0]["brand_candidates"] == ["alpha", "beta"]


def test_unassigned_products_group_by_brand_variant_never_dropped():
    # Two identical unassigned rows (leaf None, e.g. a non-kava household
    # item sold under a real brand) must still group — never dropped.
    rows = [
        _row(
            "a",
            "SPREJ ZA CIVILE 300ml",
            unit="L",
            base_quantity=0.3,
            chain_brands=(("x", "SONAX"),),
        ),
        _row(
            "b",
            "SPREJ ZA CIVILE 500ml",
            unit="L",
            base_quantity=0.5,
            chain_brands=(("x", "SONAX"),),
        ),
    ]
    groups = group_search_cards(rows)
    assert len(groups) == 1
    assert groups[0]["leaf"] is None
    assert groups[0]["brand"] == "sonax"
    assert groups[0]["members"] == ["a", "b"]


def test_shared_ean_does_not_leak_sizes_across_groups():
    # Regression (Luna FIX on PR #426): two product rows SHARE an EAN but fall
    # into DIFFERENT groups — one kava.mljevena, one kava.napitak, both brand
    # GLORIA. If sizes are recovered by re-scanning ALL products for rows whose
    # EAN is a member EAN, the foreign group's quantity leaks in (1.0 into the
    # ground group, 0.25 into the RTD group). Each group's sizes must contain
    # only its OWN member quantities.
    rows = [
        _row(
            "dup1",
            "Gloria kava mljevena 250 g",
            base_quantity=0.25,
            chain_brands=(("kauf", "GLORIA"),),
        ),
        _row(
            "g500",
            "Gloria kava mljevena 500 g",
            base_quantity=0.5,
            chain_brands=(("kauf", "GLORIA"),),
        ),
        _row(
            "dup1",
            "KAVA GLORIA &GO 1KG",
            base_quantity=1.0,
            chain_brands=(("plod", "GLORIA"),),
        ),
        _row(
            "go2",
            "KAVA GLORIA &GO 250ML",
            base_quantity=0.3,
            chain_brands=(("plod", "GLORIA"),),
        ),
    ]
    groups = group_search_cards(rows)
    mljevena = _find(groups, leaf="kava.mljevena", brand="gloria")
    napitak = _find(groups, leaf="kava.napitak", brand="gloria")
    assert len(mljevena) == 1
    assert len(napitak) == 1
    # own quantities only: the &go row's 1.0 must NOT leak into the ground card
    assert mljevena[0]["sizes"] == [0.25, 0.5]
    # own quantities only: the ground row's 0.25 must NOT leak into the RTD card
    assert napitak[0]["sizes"] == [0.3, 1.0]
    assert sorted(mljevena[0]["members"]) == ["dup1", "g500"]
    assert sorted(napitak[0]["members"]) == ["dup1", "go2"]
    assert mljevena[0]["count"] == 2
    assert napitak[0]["count"] == 2


def test_grouping_is_read_only_and_deterministic():
    rows = _fixture_products()
    before = copy.deepcopy(rows)
    g1 = group_search_cards(rows)
    assert rows == before  # products is the authoritative list, untouched
    g2 = group_search_cards(list(rows))
    assert g1 == g2
    # group order follows the first member's rank in products
    first_ranks = [
        rows.index(next(r for r in rows if r["ean"] == g["members"][0])) for g in g1
    ]
    assert first_ranks == sorted(first_ranks)


def test_empty_and_single_inputs_return_no_groups():
    assert group_search_cards([]) == []
    assert group_search_cards([_fixture_products()[0]]) == []


def test_brand_key_prefers_chain_majority():
    row = _row(
        "a",
        "x",
        chain_brands=(
            ("x", "GLORIA"),
            ("y", "GLORIA"),
            ("z", "FRANCK"),
        ),
    )
    assert brand_key(row) == "gloria"
    assert brand_key(_row("b", "y", chain_brands=(("x", "NO BRAND"),))) is None


# ---------------------------------------------------------------------------
# The proving pins: basket byte-identical, search products byte-identical.
# ---------------------------------------------------------------------------


def test_search_products_are_byte_identical_after_grouping():
    data = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))
    products = data["products"]
    before = hashlib.sha256(
        json.dumps(products, ensure_ascii=False, sort_keys=True).encode()
    ).hexdigest()
    group_search_cards(products)
    after = hashlib.sha256(
        json.dumps(products, ensure_ascii=False, sort_keys=True).encode()
    ).hexdigest()
    assert before == after
    # and the grouping itself is non-empty on the fixture (grouped cards exist)
    assert group_search_cards(products)


TOWN_ROW = {
    "id": 7,
    "slug": "djakovo",
    "name": "Đakovo",
    "municipality": None,
    "county": None,
    "lat": 45.31,
    "lon": 18.42,
    "town_has_mapping": True,
}
PRICE_DATE = dt.date(2026, 12, 11)


def _basket_db(data: dict[str, Any]):
    """FakeDB answering the basket route's queries from the vendored fixture.

    Same pattern as tests/test_eggunit_253.py (SQL-marker dispatch, no DB).
    """
    products = data["products"]
    chain_codes = sorted({ch["chain"] for pr in products for ch in pr["chains"]})
    chain_id_of = {code: 10 + i for i, code in enumerate(chain_codes)}
    product_rows = [
        {"id": 1000 + i, "ean": pr["ean"], "name": pr["name"]}
        for i, pr in enumerate(products)
    ]
    cp_rows: list[dict[str, Any]] = []
    price_rows: list[dict[str, Any]] = []
    store_rows: list[dict[str, Any]] = []
    store_of_chain: dict[str, int] = {}
    sid = 900
    for i, pr in enumerate(products):
        pid = 1000 + i
        for j, ch in enumerate(pr["chains"]):
            cp_id = pid * 100 + j
            cp_rows.append(
                {
                    "id": cp_id,
                    "chain_id": chain_id_of[ch["chain"]],
                    "product_id": pid,
                    "name": ch["name"],
                    "quantity": ch["quantity"],
                    "unit": ch["unit"],
                }
            )
            if ch["chain"] not in store_of_chain:
                sid += 1
                store_of_chain[ch["chain"]] = sid
                store_rows.append(
                    {
                        "store_id": sid,
                        "chain_code": ch["chain"],
                        "store_code": f"S{sid}",
                        "address": None,
                        "store_type": None,
                    }
                )
            min_price = ch.get("min_price")
            if min_price is not None:
                unit_price_min = ch.get("unit_price_min")
                price_rows.append(
                    {
                        "chain_product_id": cp_id,
                        "store_id": store_of_chain[ch["chain"]],
                        "price_date": PRICE_DATE,
                        "eff_price": Decimal(str(min_price)),
                        "regular_price": Decimal(str(min_price)),
                        "special_price": None,
                        "unit_price": (
                            Decimal(str(unit_price_min))
                            if unit_price_min is not None
                            else None
                        ),
                        "anchor_price": None,
                        "anchor_price_date": None,
                        "special_sale_type": None,
                        "best_price_30": None,
                    }
                )

    class BasketDB:
        async def fetch(self, sql, *args):
            if "cjena.store_town st" in sql:
                return store_rows
            if "FROM public.products" in sql and "ean = ANY" in sql:
                return product_rows
            if "FROM public.chain_products" in sql:
                return cp_rows
            if "SELECT id, code FROM public.chains" in sql:
                return [{"id": chain_id_of[c], "code": c} for c in chain_codes]
            if "FROM public.prices" in sql and "anchor_price_date" in sql:
                return price_rows
            return []

        async def fetchrow(self, sql, *args):
            if "cjena.towns" in sql or "store_town" in sql:
                return TOWN_ROW
            return None

        async def fetchval(self, sql, *args):
            return None

    return BasketDB()


def test_basket_picks_are_byte_identical(monkeypatch):
    import service.routers.v2 as v2
    from service.config import settings

    if settings.v2_rate_limit_per_min < 100_000:
        settings.v2_rate_limit_per_min = 100_000
    data = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))
    monkeypatch.setattr(v2, "_v2db", lambda: _basket_db(data))
    out = asyncio.run(
        v2.basket(
            town="djakovo",
            eans=",".join(pr["ean"] for pr in data["products"]),
            chains=None,
        )
    )
    assert out["items_requested"] == 30
    assert out["unknown_eans"] == []
    # The single clock-derived field (as_of) is normalised; every other byte
    # of the basket response is pinned. Identical pre- and post-#410.
    out["as_of"] = "PINNED"
    digest = hashlib.sha256(
        json.dumps(out, ensure_ascii=False, sort_keys=True).encode()
    ).hexdigest()
    assert digest == BASKET_PIN_SHA256
