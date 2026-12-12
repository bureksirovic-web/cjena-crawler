import asyncio
import os
from pathlib import Path
from uuid import uuid4

import asyncpg
import pytest
import yaml

from scripts.ai0.category_batch import (
    DDL,
    Classifier,
    build,
    rollback,
)
from service.category_classifier import CategoryClassifier

DATA = Path(__file__).resolve().parents[1] / "data"

LEAVES = [
    {"id": "coffee", "parent": "coffee", "inc": ["kava", "kava mljevena"]},
    {"id": "rice", "parent": "grains", "inc": ["riz", "riža"]},
    {"id": "spray", "parent": "cleaning", "inc": ["sonax"], "flags": ["non_food"]},
]


def test_off_rules_and_quarantine():
    classify = Classifier(LEAVES, {"en:coffees": "coffee", "en:rices": "rice"})
    assert classify("unknown", "", "en:coffees") == ("coffee", "off", 0.9, None)
    assert classify("kava mljevena", "", "en:coffees")[1] == "off"
    assert classify("riža", "", "en:coffees")[3] == "off_rule_conflict"
    assert classify("unknown", "", "en:unknown")[3] == "unmapped_off"
    assert classify("unknown", "KOZMETIKA", "en:coffees")[3] == "retailer_off_conflict"
    assert classify("Sonax", "KOZMETIKA", "")[:2] == ("spray", "rule")
    assert classify("kava", "Hrana", "")[:2] == ("coffee", "rule")
    assert classify("Sonax kava", "Hrana;KOZMETIKA", "")[3] == "retailer_conflict"
    assert classify("kavalir rizično", "", "")[3] == "no_match"
    assert classify("kava riža", "", "")[3] == "ambiguous_rule"
    # #405: comma-separated OFF tags are accepted alongside semicolons.
    assert classify("unknown", "", "en:coffees,en:rices")[3] == "ambiguous_off"
    assert classify("unknown", "", "en:rices") == ("rice", "off", 0.9, None)
    # #405: unknown ancestors alongside one mapped leaf allow that leaf.
    assert classify("unknown", "", "en:snacks;en:coffees") == (
        "coffee",
        "off",
        0.9,
        None,
    )
    assert classify("unknown", "", "en:snacks,en:coffees")[1] == "off"
    # #405: completely unknown tags still quarantine.
    assert classify("riža", "", "en:snacks,en:mystery")[3] == "unmapped_off"
    # #405: empty tags preserve rule-only behavior.
    assert classify("riža", "", "")[:2] == ("rice", "rule")


def test_off_map_coverage():
    off_map = yaml.safe_load((DATA / "off_map.yaml").read_text(encoding="utf-8"))
    assert isinstance(off_map, dict) and off_map
    for tag, leaf in off_map.items():
        assert isinstance(tag, str) and tag.strip(), "blank OFF tag"
        assert isinstance(leaf, str) and leaf.strip(), f"{tag}: blank leaf"
    taxonomy = yaml.safe_load((DATA / "taxonomy.yaml").read_text(encoding="utf-8"))
    leaf_ids = {leaf["id"] for leaf in taxonomy["leaves"]}
    unknown = set(off_map.values()) - leaf_ids
    assert not unknown, f"off_map references unknown leaves: {sorted(unknown)}"
    # Owner fixtures from crawler issue #405 must stay covered.
    assert off_map["en:skyrs"] == "skyr"
    assert off_map["en:plain-skyrs"] == "skyr"
    assert off_map["en:rices"] == "tj.riza"
    # Generic ancestor tags are never mapped (guide: map specific tags only;
    # generic en:coffees must not imply ground coffee).
    for generic in (
        "en:coffees",
        "en:dairies",
        "en:snacks",
        "en:sweet-snacks",
        "en:milks",
        "en:yogurts",
        "en:cheeses",
        "en:cereal-grains",
    ):
        assert generic not in off_map, f"{generic} is a generic ancestor tag"


def test_off_owner_eans_match_rules():
    taxonomy = yaml.safe_load((DATA / "taxonomy.yaml").read_text(encoding="utf-8"))
    leaves = taxonomy["leaves"]
    off_map = yaml.safe_load((DATA / "off_map.yaml").read_text(encoding="utf-8"))
    # Real examples from enrichment/products.csv lines 472 and 1382.
    fixtures = [
        (
            "3850108031454",
            "Jogurt Protein Skyr Natur",
            "en:dairies,en:skyrs,en:plain-skyrs",
            "skyr",
        ),
        ("3838700540314", "Riža Zlato Polje", "en:cereal-grains,en:rices", "tj.riza"),
    ]
    for ean, name, tags, expected in fixtures:
        assert CategoryClassifier(leaves).classify(name, ["HRANA"]) == expected, (
            f"{ean}: rule classifier must agree with the OFF leaf"
        )
        assert Classifier(leaves, off_map)(name, "HRANA", tags) == (
            expected,
            "off",
            0.9,
            None,
        ), f"{ean}: batch classification must return the OFF leaf"


def test_scratch_batch_rollback(tmp_path):
    dsn = os.getenv("CJENA_CI_DSN")
    if not dsn:
        pytest.skip("category integration needs an isolated CJENA_CI_DSN")

    async def exercise():
        name = f"cjena_scratchdb_{os.getpid()}_{uuid4().hex[:8]}"
        admin = await asyncpg.connect(dsn)
        try:
            with pytest.raises(asyncpg.RaiseError, match="scratch"):
                await admin.execute(DDL.read_text())
            await admin.execute(f"CREATE DATABASE {name}")
            try:
                conn = await asyncpg.connect(dsn, database=name)
                try:
                    await prove(conn)
                finally:
                    await conn.close()
            finally:
                await admin.execute(f"DROP DATABASE {name}")
        finally:
            await admin.close()

    async def prove(conn):
        await conn.execute("""
            CREATE TABLE public.products (id integer PRIMARY KEY, ean text);
            INSERT INTO public.products VALUES (1, '001'), (2, '002'), (3, '003');
            CREATE TABLE public.prices (price numeric, price_date date);
            INSERT INTO public.prices VALUES (1.80, '2026-12-11');
            CREATE FUNCTION deny_price_write() RETURNS trigger LANGUAGE plpgsql
                AS $$ BEGIN RAISE EXCEPTION 'price write'; END; $$;
            CREATE TRIGGER protect_prices BEFORE INSERT OR UPDATE OR DELETE OR TRUNCATE
                ON prices FOR EACH STATEMENT EXECUTE FUNCTION deny_price_write();
            """)
        originals = await conn.fetch(
            "SELECT * FROM prices CROSS JOIN products ORDER BY id"
        )
        await conn.execute(DDL.read_text())
        await conn.execute(DDL.read_text())
        source = tmp_path / "source.csv"
        reference = tmp_path / "reference.json"
        holdout = tmp_path / "holdout.json"
        reference.write_text('{"1":"coffee"}')
        holdout.write_text('{"2":"rice"}')
        source.write_text(
            "product_id,name,retailer_category,off_tags\n1,kava,,\n2,riža,,\n3,unknown,,\n"
        )
        classify = Classifier(LEAVES, {})
        first = await build(conn, classify, source, reference, holdout)
        assert (first["assigned"], first["quarantined"]) == (2, 1)
        assert first["holdout"]["candidate_correct"] == 1
        assert (
            await conn.fetchval("SELECT reason FROM public.product_category_quarantine")
            == "no_match"
        )
        assert not await conn.fetchval(
            "SELECT bool_or(reviewed) FROM public.product_category"
        )
        reference.write_text('{"1":"rice"}')
        with pytest.raises(ValueError, match="frozen reference"):
            await build(conn, classify, source, reference, holdout)
        reference.write_text('{"1":"coffee"}')
        await conn.execute(
            "UPDATE public.product_category SET reviewed = true WHERE product_id = 1"
        )
        prior_rows = await conn.fetch(
            "SELECT * FROM public.product_category_active ORDER BY product_id"
        )
        prior_quarantine = await conn.fetch(
            "SELECT * FROM public.product_category_quarantine_active"
        )
        source.write_text(
            "product_id,name,retailer_category,off_tags\n1,riža,,\n2,riža,,\n3,kava,,\n"
        )
        with pytest.raises(ValueError, match="regression"):
            await build(conn, classify, source, reference, holdout)
        assert (
            await conn.fetchval("SELECT count(*) FROM public.product_category_batch")
            == 1
        )
        source.write_text(
            "product_id,name,retailer_category,off_tags\n1,kava,,\n2,riža,,\n3,kava,,\n"
        )
        with source.open("a") as file:
            file.write("99,unknown,,\n")
        with pytest.raises(asyncpg.ForeignKeyViolationError):
            await build(conn, classify, source, reference, holdout)
        assert (
            await conn.fetchval("SELECT count(*) FROM public.product_category_batch")
            == 1
        )
        source.write_text(
            "product_id,name,retailer_category,off_tags\n1,kava,,\n2,riža,,\n3,kava,,\n"
        )
        second = await build(conn, classify, source, reference, holdout)
        assert (second["assigned"], second["quarantined"]) == (3, 0)
        with pytest.raises(ValueError, match="active"):
            await rollback(conn, first["batch_id"])
        assert await rollback(conn, second["batch_id"]) == first["batch_id"]
        assert (
            await conn.fetch(
                "SELECT * FROM public.product_category_active ORDER BY product_id"
            )
            == prior_rows
        )
        assert (
            await conn.fetch("SELECT * FROM public.product_category_quarantine_active")
            == prior_quarantine
        )
        assert await rollback(conn, first["batch_id"]) is None
        assert (
            await conn.fetchval("SELECT count(*) FROM public.product_category_active")
            == 0
        )
        assert (
            await conn.fetch("SELECT * FROM prices CROSS JOIN products ORDER BY id")
            == originals
        )

    asyncio.run(exercise())
