"""Issue #889 name and product-identity regressions, with no live database."""

import asyncio
import datetime as dt
from decimal import Decimal
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from scripts.product_display_names import (
    abbreviation_candidates,
    build_display_names,
    load_abbreviations,
)
from service.product_names_tables import DEFAULT_DATA_DIR, load_tables
from service.routers import v2


async def _stream(rows):
    for row in rows:
        yield row


@pytest.fixture
def dictionary():
    # Re-pinned for RC7-T1b (#295): the reviewed tables live in
    # service/data/hr/ now (loaded by service.product_names_tables). The
    # content is identical to the old scripts/abbrev_hr.tsv, so every #889
    # expectation below is a behavior pin that the new tables are drop-in.
    return load_abbreviations(
        Path(__file__).resolve().parents[1] / "service/data/hr/abbrev_hr.tsv"
    )


def test_889_dictionary_is_exactly_the_reviewed_service_table(dictionary):
    # Re-pin guard (#295): the fixture dictionary equals the table the
    # service loader reads — any divergence between the old script path and
    # the reviewed service tables fails here, not silently in output.
    assert dictionary == dict(load_tables(DEFAULT_DATA_DIR).abbrev)


def _listing(product_id, name, *, ean=None, brand=None, chain="spar"):
    return dict(product_id=product_id, name=name, ean=ean, brand=brand, chain=chain)


def test_889_extract_ranks_casefolded_dotted_tokens_with_stable_examples():
    rows = [
        "KIKIR.MASL.CREA.350g",
        "kikir.MASL.CRU.350 g",
        "Maslac kiki.hr.280 g",
        "MASLAC OD KIKIRIKI.SPAR 350 g",
    ]
    expected = [
        ("kikir.", 2, rows[0]),
        ("masl.", 2, rows[0]),
        ("crea.", 1, rows[0]),
        ("cru.", 1, rows[1]),
        ("hr.", 1, rows[2]),
    ]
    assert asyncio.run(abbreviation_candidates(_stream(rows), 5)) == expected
    assert "kikiriki." not in dict(
        (token, count)
        for token, count, _ in asyncio.run(abbreviation_candidates(_stream(rows)))
    )
    assert asyncio.run(abbreviation_candidates(_stream(reversed(rows)), 5)) == expected


@pytest.mark.parametrize(
    "raw,brand,chain,expected",
    [
        ("KIKIR.MASL.CREA.350g", None, "spar", "Kikiriki maslac kremasti"),
        ("Maslac kiki.hr.280 g", None, "spar", "Maslac kikiriki hrskavi"),
        (
            "1000G NUTRI KIKIRI MASLAC GLAT",
            "Nutri",
            "spar",
            "Kikiriki maslac glatki – Nutri",
        ),
        ("KIKIRIKI MASLAC.SPAR 350 g _OC *L", "SPAR", "spar", "Kikiriki maslac – SPAR"),
        ("KIKIRIKI MASLAC (2×150 g) SK4", None, "lidl", "Kikiriki maslac"),
        ("PODLOGA SK4 10x20 cm", None, "spar", "Podloga SK4 10x20 cm"),
        ("TABLETE 500 mg 10 kom", "No Brand", "spar", "Tablete 500 mg"),
        ("SPAR 100 g", "SPAR", "spar", None),
    ],
)
def test_889_build_strips_feed_noise_and_keeps_model_codes(
    raw, brand, chain, expected, dictionary
):
    rows = [_listing(1, raw, brand=brand, chain=chain)]
    assert asyncio.run(build_display_names(_stream(rows), dictionary)) == {1: expected}


def test_889_build_uses_one_complete_title_across_barcode_aliases(dictionary):
    rows = [
        _listing(1, "KIKIR.MASL.350 g", ean="0000054490970", brand="K-Plus"),
        _listing(2, "KIKIRIKI MASLAC BEZ ŠEĆERA 350 g", ean="54490970", chain="lidl"),
        _listing(3, None, ean="3856020290245"),
        _listing(4, "Maslac 350 g", ean="spar:42"),
        _listing(5, "Namaz 350 g", ean="lidl:42", chain="lidl"),
    ]
    expected = {
        1: "Kikiriki maslac bez šećera",
        2: "Kikiriki maslac bez šećera",
        3: None,
        4: "Maslac",
        5: "Namaz",
    }
    assert asyncio.run(build_display_names(_stream(rows), dictionary)) == expected
    assert (
        asyncio.run(build_display_names(_stream(reversed(rows)), dictionary))
        == expected
    )


def test_889_build_keeps_short_numeric_codes_separate(dictionary):
    rows = [
        _listing(1, "Maslac 350 g", ean="1234567"),
        _listing(2, "Kikiriki maslac bez šećera 350 g", ean="1234567 ", chain="lidl"),
    ]
    assert asyncio.run(build_display_names(_stream(rows), dictionary)) == {
        1: "Maslac",
        2: "Kikiriki maslac bez šećera",
    }


def test_889_spar_variants_with_same_legal_title_get_distinct_readable_titles(
    dictionary,
):
    raw_name = "MASLAC OD KIKIRIKI.SPAR 350 g"
    rows = [
        _listing(1, raw_name, ean="8710671203939", brand="SPAR"),
        _listing(2, raw_name, ean="8710671203953", brand="SPAR"),
    ]
    assert asyncio.run(build_display_names(_stream(rows), dictionary)) == {
        1: "Maslac od kikirikija, glatki – SPAR",
        2: "Maslac od kikirikija, hrskavi – SPAR",
    }


class _CatalogFixture:
    def __init__(self):
        self.products = [
            dict(id=pid, ean=ean, name=None, brand=None, quantity=None, unit=None)
            for pid, ean in enumerate(
                [
                    "54490970",
                    "0000054490970",
                    "8710671203939",
                    "8710671203953",
                    "spar:88",
                    "lidl:88",
                ],
                1,
            )
        ]
        self.products[0]["display_name"] = "Kikiriki maslac bez šećera"
        self.products[1]["display_name"] = "Kikiriki maslac bez šećera"
        raw_spar = "MASLAC OD KIKIRIKI.SPAR 350 g"
        self.listings = [
            dict(
                id=pid,
                product_id=pid,
                chain_id=chain,
                code=code,
                name=name,
                quantity="0.35",
                unit="kg",
                brand=None,
                category=None,
            )
            for pid, (chain, code, name) in enumerate(
                [
                    (1, "7", "KIKIR.MASL.350g"),
                    (2, "5", "MASLAC KIKIRIKI 350 g"),
                    (1, "210543", raw_spar),
                    (1, "217234", raw_spar),
                    (1, "88", "MASLAC 350 g"),
                    (2, "88", "MASLAC 350 g"),
                ],
                1,
            )
        ]

    async def fetch(self, sql, *args, **kwargs):
        if "GROUP BY cp.product_id" in sql:
            return [
                {"product_id": pid, "score": 1 - pid / 100}
                for pid in (1, 1, 2, 3, 4, 5, 6)
            ]
        if "FROM public.products" in sql:
            assert "to_jsonb(products)->>'display_name'" in sql
            ids = args[0] if isinstance(args[0], list) else range(1, 7)
            return [row for row in self.products if row["id"] in ids]
        if "FROM public.chain_products" in sql:
            return [row for row in self.listings if row["product_id"] in args[0]]
        if "FROM public.prices" in sql and "anchor_price_date" in sql:
            return [
                dict(
                    chain_product_id=pid,
                    store_id=pid,
                    eff_price=Decimal("2.39"),
                    unit_price=None,
                    price_date=dt.date(2026, 12, 8),
                )
                for pid in args[0]
            ]
        if "SELECT id, code FROM public.chains" in sql:
            return [{"id": 1, "code": "spar"}, {"id": 2, "code": "lidl"}]
        if "p.price_date >= $2::date" in sql:
            return []
        raise AssertionError(sql)

    async def fetchrow(self, sql, *args):
        assert "WHERE ean = $1" in sql
        return next((row for row in self.products if row["ean"] == args[0]), None)


@pytest.fixture
def catalog():
    return _CatalogFixture()


@pytest.fixture
def fixture_client(monkeypatch, catalog):
    monkeypatch.setattr(v2, "_v2db", lambda: catalog)
    app = FastAPI()
    app.include_router(v2.router, prefix="/v2")
    return TestClient(app)


def test_889_search_merges_aliases_and_keeps_variants_and_retailer_codes(
    fixture_client,
):
    response = fixture_client.get("/v2/search/", params={"q": "kikiriki maslac"})
    assert response.status_code == 200, response.text
    products = response.json()["products"]
    assert [row["ean"] for row in products] == [
        "54490970",
        "8710671203939",
        "8710671203953",
        "spar:88",
        "lidl:88",
    ]
    product = products[0]
    assert product["name"] == product["display_name"] == "Kikiriki maslac bez šećera"
    assert product["raw_name"] == "KIKIR.MASL.350g"
    assert product["base_quantity"] == 0.35
    assert [(row["chain"], row["name"]) for row in product["chains"]] == [
        ("lidl", "MASLAC KIKIRIKI 350 g"),
        ("spar", "KIKIR.MASL.350g"),
    ]
    assert products[1]["name"] == products[1]["display_name"] == products[1]["raw_name"]


def test_889_search_keeps_short_numeric_codes_separate(fixture_client, catalog):
    # Whitespace keeps the stored EANs distinct under products.ean's UNIQUE constraint.
    catalog.products[-2]["ean"] = "1234567"
    catalog.products[-1]["ean"] = "1234567 "
    for listing in catalog.listings[-2:]:
        listing["code"] = "1234567"
    catalog.listings[-1]["name"] = "MASLAC BEZ ŠEĆERA 350 g"

    response = fixture_client.get("/v2/search/", params={"q": "maslac"})
    assert response.status_code == 200, response.text
    products = [p for p in response.json()["products"] if p["ean"].strip() == "1234567"]
    offers = [
        [(r["chain"], r["code"], r["name"]) for r in p["chains"]] for p in products
    ]
    assert offers == [
        [("spar", "1234567", "MASLAC 350 g")],
        [("lidl", "1234567", "MASLAC BEZ ŠEĆERA 350 g")],
    ]


def test_889_detail_and_list_use_canonical_title(fixture_client):
    detail = fixture_client.get("/v2/products/54490970/")
    assert detail.status_code == 200, detail.text
    assert detail.json()["display_name"] == "Kikiriki maslac bez šećera"
    assert detail.json()["raw_name"] == "KIKIR.MASL.350g"
    listing = fixture_client.get("/v2/products/list/")
    assert listing.status_code == 200, listing.text
    assert (
        listing.json()["products"][0]["display_name"] == detail.json()["display_name"]
    )


def test_889_accessory_tier_still_uses_retailer_name():
    assert v2._payload_accessory_demoted(
        {"name": "Naljepnice", "raw_name": "DEKOR. JAJA"}, "jaja"
    )
