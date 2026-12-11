"""Tests for scripts/ai0/extract_names.py — cjena-crawler#329 (AI0-ENRICH#1).

Ticket fixture contract: a scratch DB with 3 chains, duplicate names and a
NULL ean; expected JSONL rows and stable keys. Keys and hashes are computed
here INDEPENDENTLY (hashlib/json), so the tests pin the key formulas rather
than echoing the implementation.

Read-only proof (design decision #3): the scratch role's write privileges
are revoked — extract() must still succeed. Negative controls prove the
revocation is real (INSERT denied) and that the read-only transaction
extract() runs in genuinely rejects writes.

Store-queue caveat (design decision #2): public.stores has NO name column;
the raw store identifier is stores.code + address/city. The expected store
rows below pin that mapping loudly.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from decimal import Decimal
from pathlib import Path
from typing import Any

import asyncpg
import pytest
from asyncpg.exceptions import (
    InsufficientPrivilegeError,
    ReadOnlySQLTransactionError,
)

from scripts.ai0.extract_names import (
    MODEL_ID,
    PROMPT_VERSION,
    VALIDATOR_VERSION,
    _ProductGroup,
    _add_row,
    _source_row_hash,
    extract,
    row_key,
    work_key,
)
from tests._db_provision import (
    _pg,
    deprovision,
    provision_scratch,
    require_local_postgres,
)

# --- Key formulas, computed independently of the implementation ----------


def expected_row_key(chain: str, raw_name: str) -> str:
    """The ticket formula: key = sha256(chain|raw_name)."""
    return hashlib.sha256(f"{chain}|{raw_name}".encode("utf-8")).hexdigest()


def expected_work_key(
    *,
    chain: str,
    ean: str | None,
    raw_name: str,
    quantity: str | None,
    unit: str | None,
    source_row_hash: str,
    prompt_version: str = PROMPT_VERSION,
    validator_version: str = VALIDATOR_VERSION,
    model_id: str = MODEL_ID,
) -> str:
    """The amendment formula: sha256 over the ordered 9 parts.

    The pipe notation of the amendment is rendered as canonical JSON of the
    ordered parts (collision-free; a literal pipe join would conflate names
    containing "|" — pinned by test_work_key_is_pipe_collision_free).
    """
    parts = [
        chain,
        ean,
        raw_name,
        quantity,
        unit,
        source_row_hash,
        prompt_version,
        validator_version,
        model_id,
    ]
    canonical = json.dumps(parts, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def expected_source_row_hash(rows: list[list[Any]]) -> str:
    """sha256 over the sorted canonical JSON of the group's source rows."""
    canonical = sorted(
        json.dumps(r, ensure_ascii=False, separators=(",", ":")) for r in rows
    )
    return hashlib.sha256("\n".join(canonical).encode("utf-8")).hexdigest()


# --- Scratch fixture: 3 chains, duplicate names, NULL ean -----------------

SEED_SQL = """
INSERT INTO chains (code, category) VALUES
    ('konzum', 'grocery'), ('lidl', 'grocery'), ('spar', NULL);
INSERT INTO products (ean, brand, name, quantity, unit) VALUES
    ('111', 'Podravka', 'Mlijeko', 1.000, 'L'),
    ('222', 'Dali+', 'Mlijeko', 1.000, 'L');
INSERT INTO chain_products (chain_id, product_id, code, name, brand, category, unit, quantity) VALUES
    ((SELECT id FROM chains WHERE code = 'konzum'),
     (SELECT id FROM products WHERE ean = '111'), 'k1', 'Mlijeko', NULL, NULL, 'L', '1'),
    ((SELECT id FROM chains WHERE code = 'konzum'),
     (SELECT id FROM products WHERE ean = '222'), 'k2', 'Mlijeko', 'Dali+', NULL, 'kom', '2'),
    ((SELECT id FROM chains WHERE code = 'lidl'),
     NULL, 'l1', 'Mlijeko', 'no brand', NULL, NULL, NULL),
    ((SELECT id FROM chains WHERE code = 'spar'),
     (SELECT id FROM products WHERE ean = '111'), 's1', 'Mlijeko', NULL, NULL, 'L', '1');
INSERT INTO stores (chain_id, code, address, city) VALUES
    ((SELECT id FROM chains WHERE code = 'konzum'), 'K01', 'Ilica 1', 'Zagreb'),
    ((SELECT id FROM chains WHERE code = 'lidl'), 'L02', NULL, NULL),
    ((SELECT id FROM chains WHERE code = 'spar'), 'S03', 'Obala 3', 'Split'),
    ((SELECT id FROM chains WHERE code = 'spar'), '', 'Bez šifre 9', 'Rijeka');
"""


@pytest.fixture
def scratch_db(tmp_path: Path):
    """A scratch DB with the ticket fixture, connected as a READ-ONLY role.

    The role gets SELECT only (write privileges revoked): extract() must
    succeed against it (design decision #3). Seeds as the superuser.
    """
    require_local_postgres()
    prov = provision_scratch(with_schema=True)
    try:
        _pg(SEED_SQL, database=prov.database)
        # SELECT only — NO INSERT/UPDATE/DELETE grants on purpose.
        _pg(
            f"GRANT SELECT ON ALL TABLES IN SCHEMA public TO {prov.role}",
            database=prov.database,
        )
        yield prov
    finally:
        deprovision(prov)


@pytest.fixture
def scratch_db_no_chains_category():
    """Scratch DB shaped like the LIVE db: ``chains`` has NO category column.

    The repo schema adds ``chains.category`` via ALTER, but live has not
    applied it (verified read-only 2026-12-11). extract() must probe the
    column read-only and fall back to a NULL placeholder instead of failing.
    """
    require_local_postgres()
    prov = provision_scratch(with_schema=True)
    try:
        _pg(SEED_SQL, database=prov.database)
        # Drop the column to reproduce the live schema, then read-only role.
        _pg("ALTER TABLE public.chains DROP COLUMN category", database=prov.database)
        _pg(
            f"GRANT SELECT ON ALL TABLES IN SCHEMA public TO {prov.role}",
            database=prov.database,
        )
        yield prov
    finally:
        deprovision(prov)


@pytest.fixture
def scratch_db_listing_categories_no_chain_category():
    """Live-DB shape WITH populated ``chain_products.category``.

    Luna FIX (#357) finding 8: when ``chains.category`` is absent (the live
    DB shape), the old code discarded every ``chain_products.category`` value
    and emitted category null for all rows. This fixture seeds listing
    categories and drops ``chains.category``, so extract() must aggregate the
    listing categories into the emitted ``category`` instead.
    """
    require_local_postgres()
    prov = provision_scratch(with_schema=True)
    try:
        _pg(SEED_SQL, database=prov.database)
        # Populate listing categories, then drop chains.category (live shape).
        _pg(
            """
            UPDATE chain_products SET category = 'mlecni proizvodi'
            WHERE code IN ('k1', 'l1');
            UPDATE chain_products SET category = 'mlecni napitci'
            WHERE code = 'k2';
            """,
            database=prov.database,
        )
        _pg("ALTER TABLE public.chains DROP COLUMN category", database=prov.database)
        _pg(
            f"GRANT SELECT ON ALL TABLES IN SCHEMA public TO {prov.role}",
            database=prov.database,
        )
        yield prov
    finally:
        deprovision(prov)


@pytest.fixture
def scratch_db_null_product_name():
    """Scratch DB where ``chain_products.name`` can be NULL, with NULL rows.

    Luna FIX (#357) finding on head d88372a: chain_products.name is NOT NULL
    in the repo schema, but a NULL name makes raw_name None, and sorted()
    over the group keys crashes with TypeError once one chain holds both a
    None-named and a non-None-named row (measured: '<' not supported
    between 'str' and 'NoneType'). This fixture drops the constraint and
    seeds TWO NULL-named rows into konzum, which already has 'Mlijeko' —
    the exact crash shape. The rows are skipped and counted, and the
    surviving output must be byte-identical to the base seed.
    """
    require_local_postgres()
    prov = provision_scratch(with_schema=True)
    try:
        _pg(SEED_SQL, database=prov.database)
        _pg(
            "ALTER TABLE public.chain_products ALTER COLUMN name DROP NOT NULL",
            database=prov.database,
        )
        _pg(
            """
            INSERT INTO chain_products (chain_id, product_id, code, name, brand, category, unit, quantity) VALUES
                ((SELECT id FROM chains WHERE code = 'konzum'), NULL, 'k_null1', NULL, NULL, NULL, NULL, NULL),
                ((SELECT id FROM chains WHERE code = 'konzum'), NULL, 'k_null2', NULL, NULL, NULL, NULL, NULL);
            """,
            database=prov.database,
        )
        _pg(
            f"GRANT SELECT ON ALL TABLES IN SCHEMA public TO {prov.role}",
            database=prov.database,
        )
        yield prov
    finally:
        deprovision(prov)


@pytest.fixture
def scratch_db_numeric_source_quantity():
    """Scratch DB whose ``chain_products.quantity`` is NUMERIC, not VARCHAR.

    Luna FIX (#357) finding on head 472ea30: asyncpg returns ``decimal.Decimal``
    for NUMERIC columns, and ``json.dumps`` raises ``TypeError`` on those. The
    repo schema stores this column as VARCHAR(50), but products.quantity IS
    DECIMAL(10,3) and schema drift is the demonstrated risk in this ticket
    (chains.category went missing on live). This fixture ALTERs the column to
    NUMERIC with a value-preserving conversion ('1' -> 1), so extract() must
    (a) not abort on a Decimal source field and (b) emit rows/keys IDENTICAL
    to the VARCHAR schema — str(Decimal("1")) == "1".
    """
    require_local_postgres()
    prov = provision_scratch(with_schema=True)
    try:
        _pg(SEED_SQL, database=prov.database)
        _pg(
            "ALTER TABLE public.chain_products "
            "ALTER COLUMN quantity TYPE NUMERIC USING quantity::numeric",
            database=prov.database,
        )
        _pg(
            f"GRANT SELECT ON ALL TABLES IN SCHEMA public TO {prov.role}",
            database=prov.database,
        )
        yield prov
    finally:
        deprovision(prov)


@pytest.fixture
def scratch_db_duplicate_stores():
    """Scratch DB whose ``stores`` table can hold DUPLICATE (chain, code).

    The repo schema enforces ``UNIQUE(chain_id, code)``, but the store queue
    must guarantee one row per distinct (chain, store) even if that constraint
    is absent/inconsistent (Luna FIX on #357). We drop the constraint and seed
    two rows for the same store code with DIFFERENT address/city, so a naive
    query would emit two rows. extract() must collapse them deterministically.
    """
    require_local_postgres()
    prov = provision_scratch(with_schema=True)
    try:
        _pg(SEED_SQL, database=prov.database)
        # Allow duplicate (chain_id, code) to reproduce the risk.
        _pg(
            "ALTER TABLE public.stores DROP CONSTRAINT stores_chain_id_code_key",
            database=prov.database,
        )
        _pg(
            """
            INSERT INTO stores (chain_id, code, address, city) VALUES
                ((SELECT id FROM chains WHERE code = 'konzum'), 'K01', 'Ilica 1', 'Zagreb'),
                ((SELECT id FROM chains WHERE code = 'konzum'), 'K01', 'Ilica 99', NULL);
            """,
            database=prov.database,
        )
        _pg(
            f"GRANT SELECT ON ALL TABLES IN SCHEMA public TO {prov.role}",
            database=prov.database,
        )
        yield prov
    finally:
        deprovision(prov)


@pytest.fixture
def scratch_db_conflicting_stores():
    """Scratch DB with CONFLICTING duplicate rows for one store code.

    Three rows for (konzum, 'X99'): one city-only, one address-only, one
    complete. A field-wise merge (or an order that ranks address and city
    independently) would stitch an address from one record onto a city from
    another. The queue must emit exactly ONE WHOLE source row — the most
    complete one ('Ilica 9'/'Split') — and never a stitched combination.
    """
    require_local_postgres()
    prov = provision_scratch(with_schema=True)
    try:
        _pg(SEED_SQL, database=prov.database)
        _pg(
            "ALTER TABLE public.stores DROP CONSTRAINT stores_chain_id_code_key",
            database=prov.database,
        )
        _pg(
            """
            INSERT INTO stores (chain_id, code, address, city) VALUES
                ((SELECT id FROM chains WHERE code = 'konzum'), 'X99', NULL, 'Zagreb'),
                ((SELECT id FROM chains WHERE code = 'konzum'), 'X99', 'Ilica 1', NULL),
                ((SELECT id FROM chains WHERE code = 'konzum'), 'X99', 'Ilica 9', 'Split');
            """,
            database=prov.database,
        )
        _pg(
            f"GRANT SELECT ON ALL TABLES IN SCHEMA public TO {prov.role}",
            database=prov.database,
        )
        yield prov
    finally:
        deprovision(prov)


@pytest.fixture
def scratch_db_duplicate_blank_stores():
    """Scratch DB with DUPLICATE blank-code store rows.

    Blank codes carry no store identity, so the skip counter is a
    PER-SOURCE-ROW count (Luna FIX #357): the seed's one blank-code row plus
    two more duplicates must report 3 skipped rows, not 1 distinct store.
    """
    require_local_postgres()
    prov = provision_scratch(with_schema=True)
    try:
        _pg(SEED_SQL, database=prov.database)
        _pg(
            "ALTER TABLE public.stores DROP CONSTRAINT stores_chain_id_code_key",
            database=prov.database,
        )
        _pg(
            """
            INSERT INTO stores (chain_id, code, address, city) VALUES
                ((SELECT id FROM chains WHERE code = 'spar'), '', 'Put 1', 'Split'),
                ((SELECT id FROM chains WHERE code = 'spar'), '', 'Put 2', 'Split');
            """,
            database=prov.database,
        )
        _pg(
            f"GRANT SELECT ON ALL TABLES IN SCHEMA public TO {prov.role}",
            database=prov.database,
        )
        yield prov
    finally:
        deprovision(prov)


@pytest.fixture
def scratch_db_product_fallbacks():
    """Scratch DB exercising the product-master fallbacks (Luna FIX #357).

    Adds chain ``aggco`` whose listings point at a master product carrying a
    real brand and a quantity, to pin two behaviors on isolated groups:
    - finding 1: a whitespace-only SOURCE quantity must fall back to the
      CLEANED master quantity (group ``QtyTest``);
    - finding 2: the master brand must be aggregated alongside differing
      source brands, never discarded (group ``BrandTest`` has two rows with
      different source brands and one shared master brand).
    """
    require_local_postgres()
    prov = provision_scratch(with_schema=True)
    try:
        _pg(SEED_SQL, database=prov.database)
        _pg(
            """
            INSERT INTO chains (code, category) VALUES ('aggco', 'grocery');
            INSERT INTO products (ean, brand, name, quantity, unit) VALUES
                ('999', 'MasterBrand', 'AggProduct', 5.000, 'kg');
            -- Finding 1: whitespace-only source quantity -> master fallback.
            INSERT INTO chain_products
                (chain_id, product_id, code, name, brand, category, unit, quantity)
            VALUES
                ((SELECT id FROM chains WHERE code = 'aggco'),
                 (SELECT id FROM products WHERE ean = '999'),
                 'q1', 'QtyTest', NULL, NULL, NULL, '   ');
            -- Finding 2: differing source brands + a master brand that must
            -- survive aggregation (two rows, same (chain, raw_name)).
            INSERT INTO chain_products
                (chain_id, product_id, code, name, brand, category, unit, quantity)
            VALUES
                ((SELECT id FROM chains WHERE code = 'aggco'),
                 (SELECT id FROM products WHERE ean = '999'),
                 'b1', 'BrandTest', 'SourceA', NULL, NULL, NULL),
                ((SELECT id FROM chains WHERE code = 'aggco'),
                 (SELECT id FROM products WHERE ean = '999'),
                 'b2', 'BrandTest', 'SourceB', NULL, NULL, NULL);
            """,
            database=prov.database,
        )
        _pg(
            f"GRANT SELECT ON ALL TABLES IN SCHEMA public TO {prov.role}",
            database=prov.database,
        )
        yield prov
    finally:
        deprovision(prov)


@pytest.fixture
def scratch_db_master_pair_conflict():
    """One (chain, raw_name) group whose pairs CONFLICT, one fed by the master.

    Luna FIX (#357) round-11 finding on head 890fffd: the group ``ConflictPair``
    has two rows — c1 carries its own source pair ('L','1') with no master, and
    c2 has NULL source unit/quantity so its pair comes SOLELY from the master
    product 888 ('kg','5.000'). Two distinct pairs -> the flat unit/quantity
    fields are null, so a master change can ONLY reach work_key through
    source_row_hash. If the raw master fields are not hashed, changing master
    888 leaves work_key unchanged (a stale cached proposal is reused).
    """
    require_local_postgres()
    prov = provision_scratch(with_schema=True)
    try:
        _pg(SEED_SQL, database=prov.database)
        _pg(
            """
            INSERT INTO chains (code, category) VALUES ('confco', 'grocery');
            INSERT INTO products (ean, brand, name, quantity, unit) VALUES
                ('888', 'MasterCo', 'ConflictProduct', 5.000, 'kg');
            INSERT INTO chain_products
                (chain_id, product_id, code, name, brand, category, unit, quantity)
            VALUES
                ((SELECT id FROM chains WHERE code = 'confco'), NULL, 'c1',
                 'ConflictPair', NULL, NULL, 'L', '1'),
                ((SELECT id FROM chains WHERE code = 'confco'),
                 (SELECT id FROM products WHERE ean = '888'), 'c2',
                 'ConflictPair', NULL, NULL, NULL, NULL);
            """,
            database=prov.database,
        )
        _pg(
            f"GRANT SELECT ON ALL TABLES IN SCHEMA public TO {prov.role}",
            database=prov.database,
        )
        yield prov
    finally:
        deprovision(prov)


@pytest.fixture
def scratch_db_mixed_pairs():
    """One (chain, raw_name) group with a KNOWN pair plus a row lacking both.

    Luna FIX (#357) finding 2: the group ``MixedPair`` has one row with
    unit/quantity ('L'/'1') and one row with neither. The flat unit/quantity
    fields must NOT appear unambiguous (that would hide the row lacking
    them); the missing pair is preserved instead.
    """
    require_local_postgres()
    prov = provision_scratch(with_schema=True)
    try:
        _pg(SEED_SQL, database=prov.database)
        _pg(
            """
            INSERT INTO chains (code, category) VALUES ('mixco', 'grocery');
            INSERT INTO chain_products
                (chain_id, product_id, code, name, brand, category, unit, quantity)
            VALUES
                ((SELECT id FROM chains WHERE code = 'mixco'), NULL, 'm1',
                 'MixedPair', NULL, NULL, 'L', '1'),
                ((SELECT id FROM chains WHERE code = 'mixco'), NULL, 'm2',
                 'MixedPair', NULL, NULL, NULL, NULL);
            """,
            database=prov.database,
        )
        _pg(
            f"GRANT SELECT ON ALL TABLES IN SCHEMA public TO {prov.role}",
            database=prov.database,
        )
        yield prov
    finally:
        deprovision(prov)


@pytest.fixture
def scratch_db_whitespace_store_context():
    """Stores whose address/city are whitespace-only (Luna FIX #357 f1).

    K77 has two rows: one with whitespace-only address/city and one with real
    values — the whitespace row must NOT rank as complete (BTRIM), so the real
    row wins. W99's only address is whitespace, so the emitted address must be
    cleaned to None, not the raw "   ".
    """
    require_local_postgres()
    prov = provision_scratch(with_schema=True)
    try:
        _pg(SEED_SQL, database=prov.database)
        _pg(
            "ALTER TABLE public.stores DROP CONSTRAINT stores_chain_id_code_key",
            database=prov.database,
        )
        _pg(
            """
            INSERT INTO stores (chain_id, code, address, city) VALUES
                ((SELECT id FROM chains WHERE code = 'konzum'), 'K77', '   ', '   '),
                ((SELECT id FROM chains WHERE code = 'konzum'), 'K77', 'Ilica 1', 'Zagreb'),
                ((SELECT id FROM chains WHERE code = 'lidl'), 'W99', '   ', NULL);
            """,
            database=prov.database,
        )
        _pg(
            f"GRANT SELECT ON ALL TABLES IN SCHEMA public TO {prov.role}",
            database=prov.database,
        )
        yield prov
    finally:
        deprovision(prov)


def run_extract(dsn: str, out_path: Path) -> dict[str, Any]:
    async def go() -> dict[str, Any]:
        conn = await asyncpg.connect(dsn)
        try:
            return await extract(conn, out_path)
        finally:
            await conn.close()

    return asyncio.run(go())


def read_jsonl(path: Path) -> list[dict[str, Any]]:
    text = path.read_text(encoding="utf-8")
    assert text.endswith("\n"), "JSONL must end with a newline"
    return [json.loads(line) for line in text.splitlines()]


# --- Product queue: expected rows, stable keys ----------------------------


def test_product_rows(scratch_db, tmp_path: Path) -> None:
    out_path = tmp_path / "queue.jsonl"
    result = run_extract(scratch_db.dsn, out_path)
    rows = read_jsonl(out_path)
    assert result["products"] == 3

    # Luna FIX (#357): chain_category is part of the hashed source fields
    # (the emitted category aggregates chains.category AND
    # chain_products.category), so it must appear in every expected raw
    # source row. Luna FIX round 11: the RAW product-master unit/quantity
    # are hashed too (fields 9-10) — the emitted pair falls back to them
    # when the source row lacks unit/quantity. products.quantity is
    # DECIMAL(10,3): asyncpg returns Decimal("1.000"), normalized by
    # _json_safe to the string "1.000" — the same digest as the literal.
    konzum_srh = expected_source_row_hash(
        [
            ["k1", None, None, "L", "1", "111", "Podravka", "grocery", "L", "1.000"],
            ["k2", "Dali+", None, "kom", "2", "222", "Dali+", "grocery", "L", "1.000"],
        ]
    )
    lidl_srh = expected_source_row_hash(
        [["l1", "no brand", None, None, None, None, None, "grocery", None, None]]
    )
    spar_srh = expected_source_row_hash(
        [["s1", None, None, "L", "1", "111", "Podravka", None, "L", "1.000"]]
    )

    assert rows == [
        {
            "chain": "konzum",
            "raw_name": "Mlijeko",
            # duplicate names within the chain: deterministic aggregate of
            # the distinct non-null values, sorted and comma-joined.
            "ean": "111,222",
            # Luna FIX (#357): two distinct (unit, quantity) pairs exist
            # (L/1 and kom/2), so the flat fields are null and the actual
            # pairs are preserved — no cross-product suggestion.
            "unit": None,
            "quantity": None,
            "unit_quantity_pairs": [["L", "1"], ["kom", "2"]],
            # brand: union of the chain listing's brand and the product-
            # master brand (Luna FIX #357); placeholder brands ("no brand"/
            # "nema brend"/""/"-") treated as absent; sorted distinct values
            # joined. Here k1 contributes master "Podravka" and k2 "Dali+".
            "brand": "Dali+,Podravka",
            "category": "grocery",
            "key": expected_row_key("konzum", "Mlijeko"),
            "work_key": expected_work_key(
                chain="konzum",
                ean="111,222",
                raw_name="Mlijeko",
                quantity=None,
                unit=None,
                source_row_hash=konzum_srh,
            ),
            "source_row_hash": konzum_srh,
            "prompt_version": PROMPT_VERSION,
            "validator_version": VALIDATOR_VERSION,
            "model_id": MODEL_ID,
        },
        {
            "chain": "lidl",
            "raw_name": "Mlijeko",
            # NULL ean: chain_products.product_id is NULL -> no products row.
            "ean": None,
            "unit": None,
            "quantity": None,
            # Luna FIX (#357): the single row lacks both unit and quantity,
            # so the (missing) pair is preserved rather than dropped.
            "unit_quantity_pairs": [[None, None]],
            # "no brand" is a placeholder -> brand absent.
            "brand": None,
            "category": "grocery",
            "key": expected_row_key("lidl", "Mlijeko"),
            "work_key": expected_work_key(
                chain="lidl",
                ean=None,
                raw_name="Mlijeko",
                quantity=None,
                unit=None,
                source_row_hash=lidl_srh,
            ),
            "source_row_hash": lidl_srh,
            "prompt_version": PROMPT_VERSION,
            "validator_version": VALIDATOR_VERSION,
            "model_id": MODEL_ID,
        },
        {
            "chain": "spar",
            "raw_name": "Mlijeko",
            "ean": "111",
            # one unambiguous pair (L, 1) -> flat fields emitted as well.
            "unit": "L",
            "quantity": "1",
            "unit_quantity_pairs": [["L", "1"]],
            "brand": "Podravka",
            # chains.category is NULL for spar -> category absent.
            "category": None,
            "key": expected_row_key("spar", "Mlijeko"),
            "work_key": expected_work_key(
                chain="spar",
                ean="111",
                raw_name="Mlijeko",
                quantity="1",
                unit="L",
                source_row_hash=spar_srh,
            ),
            "source_row_hash": spar_srh,
            "prompt_version": PROMPT_VERSION,
            "validator_version": VALIDATOR_VERSION,
            "model_id": MODEL_ID,
        },
    ]


def test_chain_category_change_invalidates_work_key(scratch_db, tmp_path: Path) -> None:
    # Luna FIX (#357): the emitted category aggregates chains.category AND
    # chain_products.category (both hashed source fields), so a change to
    # chains.category must change work_key (via source_row_hash) — otherwise
    # a stale cached proposal would survive the change. The scratch role
    # stays SELECT-only for extract(); the category change is applied as
    # superuser on the scratch DB only.
    out_path = tmp_path / "queue.jsonl"
    run_extract(scratch_db.dsn, out_path)
    before = {r["key"]: r["work_key"] for r in read_jsonl(out_path)}

    _pg(
        "UPDATE chains SET category = 'retail-v2' WHERE code = 'konzum'",
        database=scratch_db.database,
    )
    out_path2 = tmp_path / "queue2.jsonl"
    run_extract(scratch_db.dsn, out_path2)
    after = {r["key"]: r["work_key"] for r in read_jsonl(out_path2)}

    assert before != after
    changed = sorted(k for k in before if before[k] != after[k])
    assert changed == [expected_row_key("konzum", "Mlijeko")]


def test_whitespace_source_quantity_falls_back_to_master(
    scratch_db_product_fallbacks, tmp_path: Path
) -> None:
    # Luna FIX (#357) finding 1: a whitespace-only SOURCE quantity must fall
    # back to the CLEANED product-master value, not emit nothing. The QtyTest
    # group's only source row has quantity '   ' and points at a master with
    # quantity 5.000, so the group must report the master value.
    out_path = tmp_path / "queue.jsonl"
    run_extract(scratch_db_product_fallbacks.dsn, out_path)
    rows = read_jsonl(out_path)
    qty_test = [r for r in rows if r["raw_name"] == "QtyTest"]
    assert len(qty_test) == 1
    assert qty_test[0]["quantity"] == "5.000"


def test_master_brand_aggregated_with_differing_source_brands(
    scratch_db_product_fallbacks, tmp_path: Path
) -> None:
    # Luna FIX (#357) finding 2: the product-master brand must be aggregated
    # alongside the source brands, never discarded. BrandTest has two rows
    # with DIFFERENT source brands (SourceA, SourceB) and one shared master
    # brand (MasterBrand); all three must appear, sorted distinct. (The old
    # COALESCE-style pick would emit only "SourceA,SourceB", dropping the
    # master brand.)
    out_path = tmp_path / "queue.jsonl"
    run_extract(scratch_db_product_fallbacks.dsn, out_path)
    rows = read_jsonl(out_path)
    brand_test = [r for r in rows if r["raw_name"] == "BrandTest"]
    assert len(brand_test) == 1
    assert brand_test[0]["brand"] == "MasterBrand,SourceA,SourceB"


def test_master_unit_quantity_change_invalidates_work_key(
    scratch_db_master_pair_conflict, tmp_path: Path
) -> None:
    # Luna FIX (#357) round-11 finding on head 890fffd: product_unit and
    # product_quantity affect the emitted (unit, quantity) pairs, but were
    # omitted from source_row_hash. In a group whose pairs CONFLICT the flat
    # unit/quantity fields are null, so a master change can ONLY reach
    # work_key through source_row_hash — without the master fields hashed, a
    # master change leaves work_key unchanged and reuses a stale proposal.
    # The ConflictPair group has c1 (source pair L/1, no master) and c2 (NULL
    # source pair, fed solely by master 888 kg/5.000): two distinct pairs, so
    # the flat fields are null. Changing master 888 must invalidate work_key.
    # Red before the fix: work_key unchanged (changed == []). The scratch role
    # stays SELECT-only for extract(); the change is applied as superuser.
    out_path = tmp_path / "queue.jsonl"
    run_extract(scratch_db_master_pair_conflict.dsn, out_path)
    before_rows = read_jsonl(out_path)
    conflict = [r for r in before_rows if r["raw_name"] == "ConflictPair"]
    assert len(conflict) == 1
    # Two distinct pairs -> flat fields null; the pairs themselves are kept.
    assert conflict[0]["unit"] is None and conflict[0]["quantity"] is None
    assert conflict[0]["unit_quantity_pairs"] == [["L", "1"], ["kg", "5.000"]]
    before = {r["key"]: r["work_key"] for r in before_rows}

    _pg(
        "UPDATE products SET unit = 'L', quantity = 7.000 WHERE ean = '888'",
        database=scratch_db_master_pair_conflict.database,
    )
    out_path2 = tmp_path / "queue2.jsonl"
    run_extract(scratch_db_master_pair_conflict.dsn, out_path2)
    after = {r["key"]: r["work_key"] for r in read_jsonl(out_path2)}

    # Only the ConflictPair group references master 888, so only it changes.
    assert sorted(k for k in before if before[k] != after[k]) == [
        expected_row_key("confco", "ConflictPair")
    ]


def test_unit_quantity_pairs_not_independently_aggregated(
    scratch_db, tmp_path: Path
) -> None:
    # Luna FIX (#357) finding 3: unit and quantity must never suggest a
    # combination that never existed. The konzum/Mlijeko group has two
    # distinct pairs (L/1 from k1, kom/2 from k2), so the flat unit/quantity
    # fields are null and the actual pairs are preserved; a group with one
    # unambiguous pair (spar/Mlijeko: L/1) emits the flat fields as well.
    out_path = tmp_path / "queue.jsonl"
    run_extract(scratch_db.dsn, out_path)
    rows = read_jsonl(out_path)

    # The three groups are distinguished by chain; check each explicitly.
    konzum = [r for r in rows if r["chain"] == "konzum"][0]
    assert konzum["unit"] is None
    assert konzum["quantity"] is None
    assert konzum["unit_quantity_pairs"] == [["L", "1"], ["kom", "2"]]
    # No cross-product combination is implied: every emitted pair is a real
    # source pairing, and the flat fields never claim an "L"->"2" style mix.
    assert ["L", "2"] not in konzum["unit_quantity_pairs"]
    assert ["kom", "1"] not in konzum["unit_quantity_pairs"]

    spar = [r for r in rows if r["chain"] == "spar"][0]
    assert spar["unit"] == "L"
    assert spar["quantity"] == "1"
    assert spar["unit_quantity_pairs"] == [["L", "1"]]

    lidl = [r for r in rows if r["chain"] == "lidl"][0]
    assert lidl["unit"] is None
    assert lidl["quantity"] is None
    # Luna FIX (#357): the single lidl row lacks both, so the missing pair is
    # preserved (not dropped to None).
    assert lidl["unit_quantity_pairs"] == [[None, None]]


def test_flat_fields_suppressed_when_some_rows_lack_pair(
    scratch_db_mixed_pairs, tmp_path: Path
) -> None:
    # Luna FIX (#357) finding 2: a group with one known pair (L/1) PLUS a row
    # lacking both must NOT emit flat unit/quantity as if unambiguous — that
    # would hide the listing lacking them. The missing pair is preserved, so
    # the flat fields are null and both pairs are listed.
    out_path = tmp_path / "queue.jsonl"
    run_extract(scratch_db_mixed_pairs.dsn, out_path)
    rows = read_jsonl(out_path)
    mix = [r for r in rows if r["chain"] == "mixco"][0]
    assert mix["unit"] is None
    assert mix["quantity"] is None
    # Sorted deterministically: the (missing) pair sorts before ("L","1").
    assert mix["unit_quantity_pairs"] == [[None, None], ["L", "1"]]


def test_partial_pairs_preserved_unit_only_and_quantity_only() -> None:
    # Luna FIX (#357) finding on head f2be6d9 claimed pairs drops rows where
    # only unit or only quantity is present. MEASUREMENT: it does not — the
    # add is unconditional. This test pins that partial pairs ((unit, None)
    # and (None, quantity)) AND the full pair are all preserved, so the
    # claim is dropped with its measurement and the behavior cannot regress.
    def row(code: str, unit: Any, quantity: Any) -> dict[str, Any]:
        return {
            "source_code": code,
            "source_brand": None,
            "source_category": None,
            "source_unit": unit,
            "source_quantity": quantity,
            "ean": None,
            "product_brand": None,
            "product_unit": None,
            "product_quantity": None,
            "chain_category": None,
        }

    group = _ProductGroup()
    _add_row(group, row("a", "L", "1"))  # full pair
    _add_row(group, row("b", "kg", None))  # unit only
    _add_row(group, row("c", None, "5"))  # quantity only
    _add_row(group, row("d", None, None))  # neither

    assert group.pairs == {("L", "1"), ("kg", None), (None, "5"), (None, None)}


def test_whitespace_store_context_not_ranked_complete(
    scratch_db_whitespace_store_context, tmp_path: Path
) -> None:
    # Luna FIX (#357) finding 1: whitespace-only address/city must not rank
    # as complete (the query BTRIMs before ranking), and the emitted
    # address/city are cleaned. K77's whitespace duplicate must lose to the
    # real row; W99's only whitespace address is cleaned to None.
    out_path = tmp_path / "queue.jsonl"
    result = run_extract(scratch_db_whitespace_store_context.dsn, out_path)
    rows = read_jsonl(Path(result["store_path"]))
    k77 = [r for r in rows if r["store"] == "K77"]
    assert len(k77) == 1
    assert k77[0]["address"] == "Ilica 1"
    assert k77[0]["city"] == "Zagreb"
    w99 = [r for r in rows if r["store"] == "W99"]
    assert len(w99) == 1
    assert w99[0]["address"] is None  # whitespace cleaned to None, not "   "


def test_extract_tolerates_missing_chains_category_column(
    scratch_db_no_chains_category, tmp_path: Path
) -> None:
    # Live-DB shape: chains has NO category column. extract() must not fail;
    # with no listing categories either, every row's category is None (the
    # ticket's "if present"). Populated-listing-category fallback is pinned
    # by test_listing_categories_aggregated_when_chains_category_absent.
    out_path = tmp_path / "queue.jsonl"
    result = run_extract(scratch_db_no_chains_category.dsn, out_path)
    assert result["products"] == 3
    rows = read_jsonl(out_path)
    assert all(r["category"] is None for r in rows)
    # The rest of the row is unchanged from the category-present case.
    by_chain = {r["chain"]: r for r in rows}
    assert by_chain["konzum"]["ean"] == "111,222"
    assert by_chain["konzum"]["key"] == expected_row_key("konzum", "Mlijeko")


def test_listing_categories_aggregated_when_chains_category_absent(
    scratch_db_listing_categories_no_chain_category, tmp_path: Path
) -> None:
    # Luna FIX (#357) finding 8: when chains.category is absent (live-DB
    # shape), chain_products.category values must NOT be discarded — they are
    # aggregated into the emitted category (sorted distinct, comma-joined),
    # mirroring the brand aggregation.
    out_path = tmp_path / "queue.jsonl"
    run_extract(scratch_db_listing_categories_no_chain_category.dsn, out_path)
    rows = read_jsonl(out_path)
    by_chain = {r["chain"]: r for r in rows}
    # konzum group: k1 'mlecni proizvodi' + k2 'mlecni napitci' -> sorted join.
    assert by_chain["konzum"]["category"] == "mlecni napitci,mlecni proizvodi"
    # lidl group: single listing category, emitted as-is.
    assert by_chain["lidl"]["category"] == "mlecni proizvodi"
    # spar group: no category anywhere -> absent (ticket's "if present").
    assert by_chain["spar"]["category"] is None


def test_listing_category_change_invalidates_work_key(
    scratch_db_listing_categories_no_chain_category, tmp_path: Path
) -> None:
    # Luna FIX (#357) finding 8, second half: the category aggregate must be
    # covered by work_key invalidation. chain_products.category is a hashed
    # source field (source_row_hash), so changing it changes work_key and a
    # stale cached proposal cannot survive. The scratch role stays SELECT-only
    # for extract(); the change is applied as superuser on the scratch DB.
    out_path = tmp_path / "queue.jsonl"
    run_extract(scratch_db_listing_categories_no_chain_category.dsn, out_path)
    before = {r["key"]: r["work_key"] for r in read_jsonl(out_path)}

    _pg(
        "UPDATE chain_products SET category = 'novi-kategoriji' WHERE code = 'k1'",
        database=scratch_db_listing_categories_no_chain_category.database,
    )
    out_path2 = tmp_path / "queue2.jsonl"
    run_extract(scratch_db_listing_categories_no_chain_category.dsn, out_path2)
    after = {r["key"]: r["work_key"] for r in read_jsonl(out_path2)}

    assert before != after
    changed = sorted(k for k in before if before[k] != after[k])
    assert changed == [expected_row_key("konzum", "Mlijeko")]


def test_source_row_hash_normalizes_decimal_values() -> None:
    # Luna FIX (#357) finding on head 472ea30: asyncpg returns decimal.Decimal
    # for NUMERIC columns and json.dumps raises TypeError on those, which would
    # abort extraction. MEASUREMENT: the crash path is unreachable TODAY (the
    # only numeric column, products.quantity, is selected but NOT among the 8
    # hashed fields; all 8 are varchar/text in both repo and live schemas) —
    # but schema drift already happened once in this ticket (chains.category),
    # so the hash must be robust. Red before the fix: TypeError; green after:
    # a deterministic digest that is IDENTICAL to the string form of the same
    # value, so a value-preserving drift cannot change work_key.
    digest = _source_row_hash([["k1", None, "mlecni", Decimal("1.000")]])
    assert digest == _source_row_hash([["k1", None, "mlecni", "1.000"]])
    assert len(digest) == 64


def test_numeric_source_quantity_drift_preserves_rows_and_keys(
    scratch_db, scratch_db_numeric_source_quantity, tmp_path: Path
) -> None:
    # Luna FIX (#357) finding on head 472ea30, end-to-end: a NUMERIC
    # chain_products.quantity (asyncpg -> Decimal) must NOT abort extraction,
    # and a value-preserving drift (VARCHAR '1' -> NUMERIC 1) must NOT change
    # the emitted rows or work_keys — str(Decimal("1")) == "1". Red before the
    # fix: extract() raises TypeError on the drifted DB.
    base_path = tmp_path / "base.jsonl"
    drifted_path = tmp_path / "drifted.jsonl"
    run_extract(scratch_db.dsn, base_path)
    run_extract(scratch_db_numeric_source_quantity.dsn, drifted_path)
    assert read_jsonl(base_path) == read_jsonl(drifted_path)
    assert read_jsonl(base_path)  # non-empty: the comparison is meaningful


def test_null_product_names_skipped_and_counted(
    scratch_db, scratch_db_null_product_name, tmp_path: Path
) -> None:
    # Luna FIX (#357) finding on head d88372a: a NULL chain_products.name
    # makes raw_name None; sorted() over the group keys then crashes with
    # TypeError once one chain holds both a None-named and a non-None-named
    # row (measured on this fixture shape). Usable-name rows must survive
    # untouched (raw value, unchanged key formula) and unusable rows must be
    # skipped and counted per-source-row, mirroring stores_skipped_no_code.
    # Red before the fix: extract() raises TypeError on this fixture.
    base_path = tmp_path / "base.jsonl"
    null_path = tmp_path / "with_nulls.jsonl"
    base_result = run_extract(scratch_db.dsn, base_path)
    null_result = run_extract(scratch_db_null_product_name.dsn, null_path)
    assert null_result["products_skipped_no_name"] == 2
    assert null_result["products"] == base_result["products"]
    # The NULL-named rows contribute nothing: output is byte-identical to
    # the base seed, so no key/aggregate drift and no "None"-string collision
    # (row_key(None, chain) hashes the same as the literal name "None").
    assert read_jsonl(base_path) == read_jsonl(null_path)


def test_store_rows_match_expected_jsonl(scratch_db, tmp_path: Path) -> None:
    out_path = tmp_path / "queue.jsonl"
    result = run_extract(scratch_db.dsn, out_path)
    store_path = Path(result["store_path"])
    rows = read_jsonl(store_path)
    assert result["stores"] == 3
    # The empty-code store carries no name to clean: skipped, not silent.
    assert result["stores_skipped_no_code"] == 1
    # public.stores has NO name column: the raw store identifier is
    # stores.code, with address/city as context (design decision #2).
    assert rows == [
        {
            "chain": "konzum",
            "store": "K01",
            "address": "Ilica 1",
            "city": "Zagreb",
            "key": expected_row_key("konzum", "K01"),
        },
        {
            "chain": "lidl",
            "store": "L02",
            "address": None,
            "city": None,
            "key": expected_row_key("lidl", "L02"),
        },
        {
            "chain": "spar",
            "store": "S03",
            "address": "Obala 3",
            "city": "Split",
            "key": expected_row_key("spar", "S03"),
        },
    ]


def test_store_queue_dedups_duplicate_store_rows(
    scratch_db_duplicate_stores, tmp_path: Path
) -> None:
    # Luna FIX (#357): the store queue must emit ONE row per distinct
    # (chain, store) even when the source has duplicates (the fixture drops
    # UNIQUE(chain_id, code) and seeds three rows for konzum/K01). The
    # deterministic winner is the first row in the query's total order: a
    # non-NULL address/city is preferred, then lexicographic — here that is
    # "Ilica 1"/"Zagreb", NOT the "Ilica 99" duplicate.
    out_path = tmp_path / "queue.jsonl"
    result = run_extract(scratch_db_duplicate_stores.dsn, out_path)
    rows = read_jsonl(Path(result["store_path"]))

    # Distinct stores only: K01, L02, S03 (the empty-code row is skipped).
    assert result["stores"] == 3
    assert result["stores_skipped_no_code"] == 1
    # Exactly one row per (chain, store): no duplicate keys in the output.
    store_pairs = [(r["chain"], r["store"]) for r in rows]
    assert len(store_pairs) == len(set(store_pairs)), "store queue must dedup"
    k01 = [r for r in rows if r["store"] == "K01"]
    assert len(k01) == 1, "the three K01 source rows must collapse to one"
    assert k01[0]["address"] == "Ilica 1"
    assert k01[0]["city"] == "Zagreb"


def test_store_queue_picks_one_whole_row_for_conflicting_duplicates(
    scratch_db_conflicting_stores, tmp_path: Path
) -> None:
    # Luna FIX (#357) finding 1: the winner must be ONE WHOLE source row —
    # the most complete one ('Ilica 9'/'Split') — never an address stitched
    # from one duplicate record onto a city from another (the stitched
    # combination 'Ilica 1'/'Zagreb' must NOT appear).
    out_path = tmp_path / "queue.jsonl"
    result = run_extract(scratch_db_conflicting_stores.dsn, out_path)
    rows = read_jsonl(Path(result["store_path"]))
    x99 = [r for r in rows if r["store"] == "X99"]
    assert len(x99) == 1, "the three X99 source rows must collapse to one"
    assert x99[0]["address"] == "Ilica 9"
    assert x99[0]["city"] == "Split"
    assert (x99[0]["address"], x99[0]["city"]) != ("Ilica 1", "Zagreb")


def test_stores_skipped_no_code_counts_source_rows(
    scratch_db_duplicate_blank_stores, tmp_path: Path
) -> None:
    # Luna FIX (#357) finding 2: blank codes carry no store identity, so the
    # skip counter is a PER-SOURCE-ROW count: the seed's one blank-code row
    # plus two duplicates report 3, not 1 distinct store.
    out_path = tmp_path / "queue.jsonl"
    result = run_extract(scratch_db_duplicate_blank_stores.dsn, out_path)
    assert result["stores_skipped_no_code"] == 3
    # Named stores are unaffected by the blank-code duplicates.
    rows = read_jsonl(Path(result["store_path"]))
    assert result["stores"] == 3
    pairs = sorted((r["chain"], r["store"]) for r in rows)
    assert pairs == [("konzum", "K01"), ("lidl", "L02"), ("spar", "S03")]


def test_idempotent_same_bytes_on_rerun(scratch_db, tmp_path: Path) -> None:
    out_path = tmp_path / "queue.jsonl"
    run_extract(scratch_db.dsn, out_path)
    first = out_path.read_bytes()
    run_extract(scratch_db.dsn, out_path)
    second = out_path.read_bytes()
    assert first == second, "extract() must be idempotent: same DB -> same bytes"


def test_keys_stable_across_runs(scratch_db, tmp_path: Path) -> None:
    out_path = tmp_path / "queue.jsonl"
    run_extract(scratch_db.dsn, out_path)
    keys_first = {r["key"] for r in read_jsonl(out_path)}
    run_extract(scratch_db.dsn, out_path)
    keys_second = {r["key"] for r in read_jsonl(out_path)}
    assert keys_first == keys_second
    assert keys_first == {
        expected_row_key("konzum", "Mlijeko"),
        expected_row_key("lidl", "Mlijeko"),
        expected_row_key("spar", "Mlijeko"),
    }


# --- row_key: the ticket formula ------------------------------------------


def test_row_key_matches_ticket_formula() -> None:
    # Signature is row_key(raw_name, chain) — name FIRST, per the ticket.
    assert row_key("Mlijeko", "konzum") == expected_row_key("konzum", "Mlijeko")
    # Stable across calls.
    assert row_key("Mlijeko", "konzum") == row_key("Mlijeko", "konzum")
    # Argument order matters: (raw_name, chain) not (chain, raw_name).
    assert row_key("a", "b") != row_key("b", "a")
    # Duplicate names in different chains get different row identities.
    assert row_key("Mlijeko", "konzum") != row_key("Mlijeko", "lidl")


# --- work_key: the amendment's 9-part cache key ---------------------------


BASE_PARTS = {
    "chain": "konzum",
    "ean": "111",
    "raw_name": "Mlijeko",
    "quantity": "1",
    "unit": "L",
    "source_row_hash": "a" * 64,
    "prompt_version": "v1",
    "validator_version": "v1",
    "model_id": "qwen",
}


def test_work_key_matches_amendment_formula() -> None:
    assert work_key(**BASE_PARTS) == expected_work_key(**BASE_PARTS)
    # Stable across calls.
    assert work_key(**BASE_PARTS) == work_key(**BASE_PARTS)


@pytest.mark.parametrize("part", sorted(BASE_PARTS))
def test_work_key_changes_when_any_part_changes(part: str) -> None:
    base = work_key(**BASE_PARTS)
    changed = dict(BASE_PARTS)
    original = changed[part]
    changed[part] = (original or "") + "-changed"
    assert work_key(**changed) != base, (
        f"a change in {part!r} must invalidate the cached proposal"
    )


def test_work_key_null_and_empty_string_differ() -> None:
    # None and "" are different inputs: both must be representable and
    # distinct in the key (JSON encoding keeps them distinct). The shared
    # parts stay a homogeneous str dict so **unpacking type-checks; ean is
    # passed explicitly to vary it.
    common = dict(BASE_PARTS)
    del common["ean"]
    assert work_key(ean=None, **common) != work_key(ean="", **common)


def test_work_key_is_pipe_collision_free() -> None:
    # A literal "chain|ean|raw_name|..." join would conflate these two
    # inputs (both render as "x|1|a|b|2|3|4|5|6|7"); canonical JSON does not.
    left = {
        **BASE_PARTS,
        "chain": "x",
        "ean": "1",
        "raw_name": "a|b",
        "quantity": "2",
        "unit": "3",
        "source_row_hash": "4",
        "prompt_version": "5",
        "validator_version": "6",
        "model_id": "7",
    }
    right = {
        **BASE_PARTS,
        "chain": "x",
        "ean": "1",
        "raw_name": "a",
        "quantity": "b|2",
        "unit": "3",
        "source_row_hash": "4",
        "prompt_version": "5",
        "validator_version": "6",
        "model_id": "7",
    }
    assert work_key(**left) != work_key(**right)


def test_row_and_work_key_disagree_on_purpose(scratch_db, tmp_path: Path) -> None:
    # Design decision #1: row identity (key) groups/dedups; work_key is the
    # cache key. Two rows with the SAME raw_name in different chains share
    # nothing but the name: keys differ AND work_keys differ.
    out_path = tmp_path / "queue.jsonl"
    run_extract(scratch_db.dsn, out_path)
    rows = read_jsonl(out_path)
    by_chain = {r["chain"]: r for r in rows}
    assert by_chain["konzum"]["key"] != by_chain["lidl"]["key"]
    assert by_chain["konzum"]["work_key"] != by_chain["lidl"]["work_key"]
    # Every row's work_key is recomputable from the row's own fields
    # (self-describing rows).
    for r in rows:
        assert r["work_key"] == expected_work_key(
            chain=r["chain"],
            ean=r["ean"],
            raw_name=r["raw_name"],
            quantity=r["quantity"],
            unit=r["unit"],
            source_row_hash=r["source_row_hash"],
            prompt_version=r["prompt_version"],
            validator_version=r["validator_version"],
            model_id=r["model_id"],
        )


# --- Read-only proof + negative controls ----------------------------------


def test_extract_succeeds_with_write_privileges_revoked(
    scratch_db, tmp_path: Path
) -> None:
    # The scratch_db role has SELECT only. extract() runs in a read-only
    # transaction and only issues SELECTs, so it must succeed.
    out_path = tmp_path / "queue.jsonl"
    result = run_extract(scratch_db.dsn, out_path)
    assert result["products"] == 3


def test_negative_control_insert_denied_for_readonly_role(scratch_db) -> None:
    # The revocation is real: the same role cannot INSERT. Without this
    # control, the read-only proof above would be vacuous.
    async def go() -> None:
        conn = await asyncpg.connect(scratch_db.dsn)
        try:
            async with conn.transaction():
                await conn.execute("INSERT INTO chains (code) VALUES ('zzz')")
        finally:
            await conn.close()

    with pytest.raises(InsufficientPrivilegeError):
        asyncio.run(go())


def test_negative_control_readonly_transaction_rejects_writes(tmp_path: Path) -> None:
    # extract()'s read-only transaction genuinely rejects writes, even for
    # a role that HAS write privileges (the readonly=True flag is what
    # enforces it, not the grants alone).
    require_local_postgres()
    prov = provision_scratch(with_schema=True)
    try:
        _pg(
            f"GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES "
            f"IN SCHEMA public TO {prov.role}",
            database=prov.database,
        )

        async def go() -> None:
            conn = await asyncpg.connect(prov.dsn)
            try:
                async with conn.transaction(isolation="repeatable_read", readonly=True):
                    await conn.execute("INSERT INTO chains (code) VALUES ('zzz')")
            finally:
                await conn.close()

        with pytest.raises(ReadOnlySQLTransactionError):
            asyncio.run(go())
    finally:
        deprovision(prov)
