"""Issue cjena-hr#845 (S2, data): chain test/sample articles must not enter
the catalog and occupy search top slots.

The fix is a DATA-QUALITY filter at ingest, not a search-ranking change.
#162 added three crawler-side layers; this PR (#845 follow-up) adds the
matching importer-chokepoint layers so RE-IMPORTS and archives crawled
before #162 existed are cleaned too (measured 2026-12-09: the demo still
ranked bipa:447185 "VVA TEST DETERDŽENT" at #2 of q=deterdžent because the
adapter filters only clean fresh crawls).

Crawler layers (#162):

1. bipa ``keep_row`` drops Bipa's internal POS test articles — anchored name
   families (VVA/VJVA TEST, TEST ARTIKL, TEST <digit>, SKUP TEST) AND the row
   explicitly unavailable. Real products with test-sounding names that Bipa
   marks dostupno survive ("TEST BOSON RAPID SARS COV-2 SAMOTEST.1/1",
   "TEST FLUORECARE ...", "TEST TRAKE ONE TOUCH" — measured in the live DB,
   all available).
2. trgocentar/djelo_vodice drop rows whose published barcode is all-zero
   (chain sample slots: "BOCA ŽABA 0,20" 3201830, "KNJIGA RAZNA" 016258,
   both carrying 0000000000000). lesnina_xxxl is deliberately NOT touched —
   it publishes all-zeros for REAL products (pinned by its own tests).

Importer-chokepoint layers (``service.db.import.process_products``, the
single point every chain's archive passes through):

3. drops rows whose barcode is a known sample-slot EAN
   (``common.barcodes.KNOWN_SAMPLE_EANS``, currently 8999999999971 = the
   cellophane SAMPLE "PAPIR CELOFAN-UZORAK", ntl 087324 / studenac 129660
   "PAPIR"). The blocklist covers all chains at once.
4. drops bipa rows whose name matches the anchored test-article families
   (``common.test_articles.is_bipa_test_article``), scoped to chain "bipa" so
   other chains' real TEST-named products are untouched. The shared regex is
   the single source of truth for the crawler and the importer.
5. drops all-zero-barcode rows for the chains measured to use them as sample
   slots (``importer.ALL_ZERO_SAMPLE_CHAINS`` = trgocentar, djelo_vodice).
   Chain-scoped because lesnina_xxxl/bure/plodine publish all-zeros for REAL
   products.

``scripts/purge_sample_articles.py`` is the one-time cleanup for rows already
in an existing catalog (the importer never deletes stale rows); the DB-backed
test at the bottom of this file exercises its SQL end to end.

Non-vacuity: every layer's test fails without the filter — e.g. the importer
tests assert the dropped rows are absent from the returned product map and
from ``db.eans``; pre-fix they would be written.
"""

from __future__ import annotations

import argparse
import asyncio
import importlib
import importlib.util
from pathlib import Path

import pytest
from openpyxl import Workbook
from io import BytesIO

from common.barcodes import (
    KNOWN_SAMPLE_EANS,
    is_all_zero_barcode,
    is_known_sample_ean,
)
from common.test_articles import BIPA_TEST_ARTICLE_RE, is_bipa_test_article
from crawler.store.bipa import BipaCrawler
from crawler.store.djelo_vodice import DjeloVodiceCrawler
from crawler.store.trgocentar import TrgocentarCrawler
from tests.service.db.test_import import _FakeDatabase

# "import" is a keyword, so the module can't be imported with a statement
# (same pattern as tests/service/db/test_import.py).
importer = importlib.import_module("service.db.import")

# The purge script is loaded with importlib because ``scripts/`` is not a
# package (same pattern as tests/test_fill_kiosk_store_fields.py).
_PURGE_SCRIPT = (
    Path(__file__).resolve().parents[1] / "scripts" / "purge_sample_articles.py"
)
_spec = importlib.util.spec_from_file_location("purge_sample_articles", _PURGE_SCRIPT)
assert _spec is not None and _spec.loader is not None
purge = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(purge)


# ---------------------------------------------------------------------------
# Layer predicates (common/barcodes.py)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "barcode, expected",
    [
        # The codes #845 measured in the live catalog (2026-12-08).
        ("0000000000000", True),  # trgocentar 3201830 / djelo_vodice 016258
        ("000000000000", True),  # bure MASKA TROPIKA (observed, not filtered)
        ("00000000", True),  # plodine KVISKOTEKA / trgocentar VREČE NATRON
        # Real EANs never match.
        ("5900951311321", False),
        ("3871234567890", False),
        ("0000000000010", False),  # one non-zero digit: a real GTIN shape
        # Synthetic / non-numeric / empty never match.
        ("bipa:12345", False),
        ("ABC12345", False),
        ("", False),
        (None, False),
        # Whitespace is stripped before the check.
        ("  0000000000000  ", True),
    ],
)
def test_is_all_zero_barcode(barcode, expected):
    assert is_all_zero_barcode(barcode) is expected


@pytest.mark.parametrize(
    "barcode, expected",
    [
        ("8999999999971", True),  # the cellophane sample slot (#845)
        ("0" + "8999999999971", True),  # zero-padded variant of the same code
        # Real EANs never match.
        ("5900951311321", False),
        ("0000000000000", False),  # all-zero is the adapters' job, not this
        # Synthetic / empty never match.
        ("bipa:8999999999971", False),
        ("", False),
        (None, False),
    ],
)
def test_is_known_sample_ean(barcode, expected):
    assert is_known_sample_ean(barcode) is expected


def test_known_sample_eans_is_narrow():
    # The blocklist is deliberately one code wide until chain evidence adds
    # more: a wider list would leave gaps while covering nothing new (#845
    # audit comment: name-based filters are unsafe, so EAN-level evidence
    # gates the list).
    assert KNOWN_SAMPLE_EANS == frozenset({"8999999999971"})


# ---------------------------------------------------------------------------
# Shared test-article pattern (common/test_articles.py) — single source of
# truth for the bipa name filter used by BOTH the crawler keep_row and the
# importer chokepoint.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "name",
    [
        # The #845 evidence rows / offender families (measured 2026-12-08/09).
        "VVA TEST 1/1",
        "VVA TEST 10/1",
        "VVA TEST DETERDŽENT",  # bipa:447185, the q=deterdzent top-3 hit
        "VJVA TEST ART",
        "TEST ARTIKL 1",
        "TEST ARTIKL 4",
        "TEST 59 PROMO_",
        "SKUP TEST 3 PROMO_",
        "vva test 2/2",  # case-insensitive
    ],
)
def test_is_bipa_test_article_matches(name):
    assert is_bipa_test_article(name) is True


@pytest.mark.parametrize(
    "name",
    [
        # Real products whose names CONTAIN test-sounding words but do not
        # start with an anchored family. A substring filter would drop these;
        # the anchored pattern keeps them (measured available in the live DB).
        "TEST BOSON RAPID SARS COV-2 SAMOTEST.1/1",
        "TEST FLUORECARE COV-2,INF A/B,RSV 1/1",
        "TEST TRAKE ONE TOUCH",
        "*FIRST SIGN TEST ZA TRUDNOĆU",
        "DONACIJA 2 TIVA TEST",
        "LOL TESTOVI I NALJEP.",
        # Real products from OTHER chains that contain "test" (dm/mueller/
        # petcentar/zoocity antigen, ovulation and aquarium tests).
        "JusChek CoV-2 antigenski test 1 kom.",
        "Tetra Test 7u1 10 trakica",
        "SERA PO4 Test 15ml",
        # Empty / None never match.
        "",
        None,
    ],
)
def test_is_bipa_test_article_keeps_real_names(name):
    assert is_bipa_test_article(name) is False


def test_bipa_test_article_regex_is_shared_with_crawler():
    # The crawler keep_row and the importer must use the SAME pattern, so the
    # crawler attribute IS the shared compiled regex (no drift).
    assert BipaCrawler.TEST_ARTICLE_RE is BIPA_TEST_ARTICLE_RE


# ---------------------------------------------------------------------------
# Layer 1: bipa keep_row
# ---------------------------------------------------------------------------


def _bipa_row(name: str, availability: str = "nedostupno", price: str = "1.99"):
    return {
        "article_name": name,
        "availability": availability,
        "retail_price": price,
        "brand": "",
    }


@pytest.mark.parametrize(
    "name",
    [
        # The offender families measured in the live catalog (2026-12-08):
        # 122 "VVA/VJVA TEST" names, 4 "TEST ARTIKL", 64 "TEST <n> PROMO_",
        # 62 "SKUP TEST" — all available=nedostupno.
        "VVA TEST 1/1",
        "VJVA TEST ART",
        "VVA TEST DETERDŽENT",  # bipa:447185, the q=deterdzent top-3 hit
        "TEST ARTIKL 1",
        "TEST 59 PROMO_",
        "SKUP TEST 3 PROMO_",
        "vva test 2/2",  # case-insensitive
    ],
)
def test_bipa_drops_internal_test_articles(name):
    assert BipaCrawler().keep_row(_bipa_row(name)) is False


@pytest.mark.parametrize(
    "name",
    [
        # Real products whose names contain TEST (measured available=t in the
        # live DB). A substring filter would drop these; the anchored families
        # + the availability condition keep them.
        "TEST BOSON RAPID SARS COV-2 SAMOTEST.1/1",
        "TEST FLUORECARE COV-2,INF A/B,RSV 1/1",
        "TEST TRAKE ONE TOUCH",
        "LOL TESTOVI I NALJEP.",
        "*FIRST SIGN TEST ZA TRUDNOĆU",
        "DONACIJA 2 TIVA TEST",
    ],
)
def test_bipa_keeps_real_test_named_products(name):
    assert BipaCrawler().keep_row(_bipa_row(name, availability="dostupno")) is True


def test_bipa_keeps_test_named_article_when_available():
    # Double safety: even a row whose name MATCHES an anchored family survives
    # when Bipa marks it dostupno (the availability condition is independent).
    assert BipaCrawler().keep_row(_bipa_row("VVA TEST 9/9", availability="dostupno"))


def test_bipa_still_drops_zero_price_and_beeline():
    crawler = BipaCrawler()
    # Zero price (testers/coupons/free items) — pre-existing rule.
    assert crawler.keep_row(_bipa_row("SOME PRODUCT", price="0")) is False
    assert crawler._skipped_zero_price == 1
    # Beeline — pre-existing rule.
    assert (
        crawler.keep_row(
            {
                "article_name": "Nakit",
                "availability": "nedostupno",
                "retail_price": "99.00",
                "brand": "BEELINE",
            }
        )
        is False
    )


# ---------------------------------------------------------------------------
# Layer 2: trgocentar / djelo_vodice all-zero sample slots
# ---------------------------------------------------------------------------


def _djelo_xlsx(barkod: str) -> bytes:
    header = [
        "Šifra prodajnog mjesta",
        "Naziv prodajnog mjesta",
        "Šifra artikla",
        "Naziv artikla",
        "Sidrena cijena",
        "Barkod",
        "Jedinica mjere",
        "Kategorija",
        "MP cijena",
        "Cijena za jedinicu mj.",
        "Obr. jedinica mjere",
        "Neto količina",
        "Raspoloživo",
    ]
    row = [
        "02010",
        "DUĆAN 10 VODICE",
        "016258",
        "KNJIGA RAZNA",
        2.64,
        barkod,
        "KOMAD",
        "",
        2.64,
        2.64,
        "KOMAD",
        0.0,
        "Da",
    ]
    workbook = Workbook()
    workbook.active.append(header)
    workbook.active.append(row)
    buf = BytesIO()
    workbook.save(buf)
    return buf.getvalue()


def test_djelo_vodice_drops_all_zero_barcode_slot():
    # The #845 row: djelo_vodice 016258 "KNJIGA RAZNA" carries Barkod
    # 0000000000000 and resolves as a real product page.
    store, products = DjeloVodiceCrawler().parse_excel(
        _djelo_xlsx("0000000000000"), {"store_id": "02010"}
    )
    assert store.store_id == "02010"
    assert products == []


def test_djelo_vodice_keeps_real_barcode():
    _, products = DjeloVodiceCrawler().parse_excel(
        _djelo_xlsx("5900951311321"), {"store_id": "02010"}
    )
    assert len(products) == 1
    assert products[0].product_id == "016258"


def _trgocentar_xml(*rows: tuple[str, str, str]) -> bytes:
    """rows = (naziv_art, sif_art, ean_kod)."""
    items = "".join(
        "<cjenik>"
        "<mpc>1.32</mpc>"
        "<cijena_jmj>1.32</cijena_jmj>"
        "<bazna_cijena>1.32</bazna_cijena>"
        f"<naziv_art>{name}</naziv_art>"
        f"<sif_art>{sif}</sif_art>"
        "<marka></marka>"
        "<jmj></jmj>"
        f"<ean_kod>{ean}</ean_kod>"
        "</cjenik>"
        for name, sif, ean in rows
    )
    return f"<cjenik_listi>{items}</cjenik_listi>".encode("utf-8")


def test_trgocentar_drops_all_zero_barcode_slot():
    # The #845 row: trgocentar 3201830 "BOCA ŽABA 0,20" carries ean_kod
    # 0000000000000; a real row in the same file must survive.
    products = TrgocentarCrawler().parse_xml(
        _trgocentar_xml(
            ("BOCA ŽABA 0,20", "3201830", "0000000000000"),
            ("BOCA MARASCA 250 ML", "3294072", "3858868457927"),
        )
    )
    assert [p.product_id for p in products] == ["3294072"]


# ---------------------------------------------------------------------------
# Layer 3: importer blocklist (non-vacuous)
# ---------------------------------------------------------------------------


@pytest.fixture
def db(monkeypatch):
    fake = _FakeDatabase()
    monkeypatch.setattr(importer, "db", fake)
    return fake


def test_sample_ean_rows_are_skipped_at_import(db, tmp_path):
    # Non-vacuity: pre-fix both sample-EAN rows would land in the product map
    # and db.add_ean would register "8999999999971" as a global product; the
    # assertions below fail without the blocklist.
    path = tmp_path / "products.csv"
    path.write_text(
        "product_id,barcode,name,brand,category,unit,quantity\n"
        "087324,8999999999971,PAPIR CELOFAN-UZORAK,,,,\n"
        "129660,8999999999971,PAPIR,,,,\n"
        "555,5900951311321,ČOKOLADA MARS 51G,,,,\n",
        encoding="utf-8",
    )

    product_map = asyncio.run(importer.process_products(path, 1, "ntl", {}))

    assert list(product_map) == ["555"]
    assert db.eans == ["5900951311321"]


def test_importer_drops_bipa_internal_test_articles(db, tmp_path):
    # Non-vacuity: the importer had no name filter before this fix, so the
    # VVA/TEST ARTIKL rows would land in the product map and db.add_ean would
    # register their EANs as real products. The crawler keep_row (#162) only
    # cleans FRESH crawls; an archive crawled before it existed still carries
    # them, and the re-import path re-reads it. Real TEST-named bipa products
    # (marked available by Bipa) survive — the anchored pattern does not match
    # them.
    path = tmp_path / "products.csv"
    path.write_text(
        "product_id,barcode,name,brand,category,unit,quantity\n"
        "447185,3871234567890,VVA TEST DETERDŽENT,,,,\n"  # issue evidence row
        "437751,3856023100299,TEST ARTIKL 1,,,,\n"
        "900001,3856023100305,VVA TEST 1/1,,,,\n"
        "900010,3871234567895,TEST BOSON RAPID SARS COV-2 SAMOTEST.1/1,,,,\n"
        "555,5900951311322,ČOKOLADA MARS 51G,,,,\n",
        encoding="utf-8",
    )

    product_map = asyncio.run(importer.process_products(path, 1, "bipa", {}))

    # Only the real antigen test and the normal product survive.
    assert list(product_map) == ["900010", "555"]
    # The dropped rows' EANs are never registered as global products.
    assert db.eans == ["3871234567895", "5900951311322"]


def test_importer_test_article_filter_is_bipa_scoped(db, tmp_path):
    # The anchored families are Bipa-internal POS markers. A test-named row at
    # ANOTHER chain is that chain's real product and must not be dropped (the
    # filter is scoped to chain "bipa").
    path = tmp_path / "products.csv"
    path.write_text(
        "product_id,barcode,name,brand,category,unit,quantity\n"
        "Z1,3851234567895,TEST TRAKE ONE TOUCH,,,,\n",
        encoding="utf-8",
    )

    product_map = asyncio.run(importer.process_products(path, 1, "zoocity", {}))

    assert list(product_map) == ["Z1"]
    assert "3851234567895" in db.eans


def test_importer_drops_all_zero_sample_slots(db, tmp_path):
    # Non-vacuity: the #845 evidence rows — trgocentar 3201830 "BOCA ŽABA
    # 0,20" and djelo_vodice 016258 "KNJIGA RAZNA" carry all-zero barcodes as
    # chain sample slots, and the bare EAN 0000000000000 resolved to a real
    # product page. Before this importer filter the rows were written; now they
    # are dropped at the chokepoint (the crawler adapters already drop them on
    # fresh crawls; this also cleans archives crawled before that).
    path = tmp_path / "products.csv"
    path.write_text(
        "product_id,barcode,name,brand,category,unit,quantity\n"
        '3201830,0000000000000,"BOCA ŽABA 0,20",,,,\n'
        "3294072,3858868457927,BOCA MARASCA 250 ML,,,,\n",
        encoding="utf-8",
    )

    product_map = asyncio.run(importer.process_products(path, 1, "trgocentar", {}))

    assert list(product_map) == ["3294072"]
    assert "0000000000000" not in db.eans


def test_importer_keeps_all_zero_for_real_product_chains(db, tmp_path):
    # Scope pin: lesnina_xxxl, bure and plodine publish all-zero barcodes for
    # REAL products (lesnina's own fixture pins "all-zeros kept as published"),
    # so the all-zero drop must NOT apply to them — only to the chains measured
    # to use all-zeros as sample slots.
    path = tmp_path / "products.csv"
    path.write_text(
        "product_id,barcode,name,brand,category,unit,quantity\n"
        "L1,0000000000000,STVAR 1,,,,\n",
        encoding="utf-8",
    )

    product_map = asyncio.run(importer.process_products(path, 1, "lesnina_xxxl", {}))

    assert list(product_map) == ["L1"]
    # Kept, so its all-zero EAN is registered (as a real product would be).
    assert "0000000000000" in db.eans


def test_all_zero_sample_chains_is_measured_set():
    # The all-zero drop is scoped to the chains measured to use all-zeros as
    # sample slots (issue #845). lesnina_xxxl/bure/plodine are excluded because
    # they publish all-zeros for real products.
    assert importer.ALL_ZERO_SAMPLE_CHAINS == frozenset({"trgocentar", "djelo_vodice"})


# ---------------------------------------------------------------------------
# Purge script SQL, end to end on a scratch DB
# ---------------------------------------------------------------------------

_CJENA_MIRROR_DDL = """
CREATE SCHEMA IF NOT EXISTS cjena;
CREATE TABLE IF NOT EXISTS cjena.chain_weekly (
    chain_id integer NOT NULL REFERENCES public.chains(id),
    product_id integer NOT NULL REFERENCES public.products(id),
    week_start date NOT NULL,
    min_price numeric(10,2) NOT NULL,
    max_price numeric(10,2) NOT NULL,
    avg_price numeric(10,2) NOT NULL,
    n_stores integer NOT NULL,
    n_days integer NOT NULL,
    PRIMARY KEY (chain_id, product_id, week_start)
);
CREATE TABLE IF NOT EXISTS cjena.price_spans (
    chain_product_id integer NOT NULL
        REFERENCES public.chain_products(id),
    store_id integer NOT NULL,
    chain_id integer NOT NULL,
    valid_from date NOT NULL,
    valid_to date,
    regular_price numeric(10,2) NOT NULL,
    special_price numeric(10,2),
    unit_price numeric(10,2),
    best_price_30 numeric(10,2),
    anchor_price numeric(10,2),
    available boolean,
    special_sale_type character varying(255),
    anchor_price_date date,
    PRIMARY KEY (chain_product_id, store_id, valid_from)
);
"""


async def _seed_scratch(conn):
    """Insert the offender/keeper fixture into a scratch DB.

    Mirrors the live-catalog topology measured 2026-12-08: the all-zero
    products row is SHARED by trgocentar "BOCA ŽABA 0,20" and djelo_vodice
    "KNJIGA RAZNA" (and a lesnina real product), and the sample EAN row is
    SHARED by ntl "PAPIR CELOFAN-UZORAK" and studenac "PAPIR".
    """
    chains = {
        code: await conn.fetchval(
            "INSERT INTO public.chains (code) VALUES ($1) RETURNING id", code
        )
        for code in (
            "bipa",
            "trgocentar",
            "djelo_vodice",
            "ntl",
            "studenac",
            "lesnina_xxxl",
            "zoocity",
        )
    }
    stores = {}
    for code, chain_id in chains.items():
        stores[code] = await conn.fetchval(
            "INSERT INTO public.stores (chain_id, code) VALUES ($1, $2) RETURNING id",
            chain_id,
            f"S-{code}",
        )

    products = {}
    for ean, name in (
        ("5900951311321", "ČOKOLADA MARS 51G"),
        ("0000000000000", ""),  # shared all-zero slot (BOCA ŽABA / KNJIGA RAZNA)
        ("8999999999971", ""),  # shared cellophane sample (ntl / studenac)
        ("3871234567890", "TEST BOSON RAPID SARS COV-2 SAMOTEST.1/1"),
        ("3851234567895", "TEST TRAKE ONE TOUCH"),
    ):
        products[ean] = await conn.fetchval(
            "INSERT INTO public.products (ean, name) VALUES ($1, $2) RETURNING id",
            ean,
            name,
        )

    # (chain, article code, product ean, chain_products.name, available price?)
    rows = [
        # bipa offenders (anchored families, no available price) — PURGE.
        ("bipa", "447185", "3871234567890", "VVA TEST DETERDŽENT", False),
        ("bipa", "900001", "5900951311321", "VVA TEST 1/1", False),
        ("bipa", "900002", "5900951311321", "TEST ARTIKL 1", False),
        ("bipa", "900003", "5900951311321", "TEST 59 PROMO_", False),
        ("bipa", "900004", "5900951311321", "SKUP TEST 3 PROMO_", False),
        # bipa keepers.
        (
            "bipa",
            "900010",
            "3871234567890",
            "TEST BOSON RAPID SARS COV-2 SAMOTEST.1/1",
            True,
        ),
        ("bipa", "900011", "5900951311321", "LOL TESTOVI I NALJEP.", True),
        # Anchored name BUT available → kept (double condition).
        ("bipa", "900012", "5900951311321", "VVA TEST 9/9", True),
        # All-zero slot rows at the two #845 chains — PURGE.
        ("trgocentar", "3201830", "0000000000000", "BOCA ŽABA 0,20", True),
        ("djelo_vodice", "016258", "0000000000000", "KNJIGA RAZNA", True),
        # Known sample EAN at two chains — PURGE.
        ("ntl", "087324", "8999999999971", "PAPIR CELOFAN-UZORAK", True),
        ("studenac", "129660", "8999999999971", "PAPIR", True),
        # Keepers: lesnina all-zero row is a REAL product (not in the slot
        # chains) and zoocity's TEST-named row is not bipa.
        ("lesnina_xxxl", "L1", "0000000000000", "STVAR 1", True),
        ("zoocity", "Z1", "3851234567895", "TEST TRAKE ONE TOUCH", True),
    ]
    chain_product_ids = {}
    weekly_pairs = set()
    for chain, code, ean, name, available in rows:
        cp_id = await conn.fetchval(
            "INSERT INTO public.chain_products (chain_id, product_id, code, name) "
            "VALUES ($1, $2, $3, $4) RETURNING id",
            chains[chain],
            products[ean],
            code,
            name,
        )
        chain_product_ids[(chain, code)] = cp_id
        await conn.execute(
            "INSERT INTO public.prices (chain_product_id, store_id, price_date, "
            "regular_price, available) VALUES ($1, $2, '2026-12-06', 1.99, $3)",
            cp_id,
            stores[chain],
            available,
        )
        await conn.execute(
            "INSERT INTO public.chain_prices (chain_product_id, price_date, "
            "min_price, max_price, avg_price) VALUES ($1, '2026-12-06', 1.99, 1.99, 1.99)",
            cp_id,
        )
        await conn.execute(
            "INSERT INTO cjena.price_spans (chain_product_id, store_id, chain_id, "
            "valid_from, regular_price) VALUES ($1, $2, $3, '2026-12-01', 1.99)",
            cp_id,
            stores[chain],
            chains[chain],
        )
        weekly_pairs.add((chains[chain], products[ean]))

    # cjena.chain_weekly PK is (chain_id, product_id, week_start): one row per
    # distinct chain/product pair, not per chain_products row.
    for chain_id, product_id in weekly_pairs:
        await conn.execute(
            "INSERT INTO cjena.chain_weekly (chain_id, product_id, week_start, "
            "min_price, max_price, avg_price, n_stores, n_days) "
            "VALUES ($1, $2, '2026-12-01', 1.99, 1.99, 1.99, 1, 7)",
            chain_id,
            product_id,
        )
    return chains, products, chain_product_ids


OFFENDER_KEYS = {
    ("bipa", "447185"),
    ("bipa", "900001"),
    ("bipa", "900002"),
    ("bipa", "900003"),
    ("bipa", "900004"),
    ("trgocentar", "3201830"),
    ("djelo_vodice", "016258"),
    ("ntl", "087324"),
    ("studenac", "129660"),
}
KEEPER_KEYS = {
    ("bipa", "900010"),
    ("bipa", "900011"),
    ("bipa", "900012"),
    ("lesnina_xxxl", "L1"),
    ("zoocity", "Z1"),
}


def test_purge_script_deletes_only_offenders():
    from tests._db_provision import (
        deprovision,
        provision_scratch,
        require_local_postgres,
    )
    from tests.test_provenance_db import _su

    require_local_postgres()
    prov = provision_scratch(with_schema=True)
    try:
        _su(_CJENA_MIRROR_DDL, prov.database)
        _su(f"GRANT USAGE ON SCHEMA public TO {prov.role}", prov.database)
        _su(
            "GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES "
            f"IN SCHEMA public TO {prov.role}",
            prov.database,
        )
        _su(
            f"GRANT USAGE, UPDATE ON ALL SEQUENCES IN SCHEMA public TO {prov.role}",
            prov.database,
        )
        _su(f"GRANT USAGE ON SCHEMA cjena TO {prov.role}", prov.database)
        _su(
            f"GRANT SELECT, INSERT, DELETE ON cjena.price_spans, "
            f"cjena.chain_weekly TO {prov.role}",
            prov.database,
        )

        import asyncpg

        async def _seed():
            conn = await asyncpg.connect(prov.dsn)
            try:
                await _seed_scratch(conn)
            finally:
                await conn.close()

        asyncio.run(_seed())

        # Dry run: reads, writes nothing.
        args = argparse.Namespace(dsn=prov.dsn, apply=False)
        assert asyncio.run(purge._run(args)) == 0

        async def _count_rows():
            conn = await asyncpg.connect(prov.dsn)
            try:
                return await conn.fetchval("SELECT count(*) FROM public.chain_products")
            finally:
                await conn.close()

        assert asyncio.run(_count_rows()) == len(OFFENDER_KEYS) + len(KEEPER_KEYS)
        # Apply: deletes in one transaction.
        args = argparse.Namespace(dsn=prov.dsn, apply=True)
        assert asyncio.run(purge._run(args)) == 0

        async def _verify():
            conn = await asyncpg.connect(prov.dsn)
            try:
                remaining = {
                    (r["chain_code"], r["code"])
                    for r in await conn.fetch(
                        "SELECT c.code AS chain_code, cp.code FROM "
                        "public.chain_products cp JOIN public.chains c "
                        "ON c.id = cp.chain_id"
                    )
                }
                assert remaining == KEEPER_KEYS, remaining
                # Offender prices/chain_prices/price_spans are gone; keeper
                # rows remain.
                assert await conn.fetchval("SELECT count(*) FROM public.prices") == len(
                    KEEPER_KEYS
                )
                assert await conn.fetchval(
                    "SELECT count(*) FROM public.chain_prices"
                ) == len(KEEPER_KEYS)
                assert await conn.fetchval(
                    "SELECT count(*) FROM cjena.price_spans"
                ) == len(KEEPER_KEYS)
                # products: the two shared sample rows are orphaned and gone;
                # the all-zero row survives because lesnina still references
                # it (real product); keeper products survive.
                eans = {
                    r["ean"]
                    for r in await conn.fetch("SELECT ean FROM public.products")
                }
                assert "8999999999971" not in eans
                assert "0000000000000" in eans  # lesnina keeps it alive
                # chain_weekly: only the two rows of the orphaned sample
                # product (ntl + studenac pairs) are deleted; the fixture
                # seeded 8 distinct (chain, product) pairs.
                weekly = await conn.fetchval("SELECT count(*) FROM cjena.chain_weekly")
                assert weekly == 6, weekly
                # Idempotent re-run finds nothing.
            finally:
                await conn.close()

        asyncio.run(_verify())

        args = argparse.Namespace(dsn=prov.dsn, apply=True)
        assert asyncio.run(purge._run(args)) == 0
    finally:
        deprovision(prov)
