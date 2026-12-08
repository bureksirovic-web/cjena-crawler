"""Parser tests for the Bauhaus price-list adapter (issue #541).

Both fixtures are real leading excerpts (header + 300 rows) of the published
2026-12-07 files from the public GCS bucket
storage.googleapis.com/retail-prices_www_bauhaus_hr: the 951 Zagreb-Jankomir
store file and the "Online" webshop file. See adapter-bauhaus-report.md for
the trimming note and the measurements on the full files.

The import proof at the bottom uses the scratch-DB pattern
(tests/_db_provision.py): a private database + role, the upstream schema,
the real importer, and row counts read back. NEVER the live cjena DB.
"""

import asyncio
import importlib
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest

from crawler.store.bauhaus import BauhausCrawler
from crawler.store.models import Store

# "import" is a keyword, so the module can't be imported with a statement
importer = importlib.import_module("service.db.import")

FIXTURES = Path(__file__).resolve().parents[2] / "fixtures" / "bauhaus"
EVIDENCE = Path(__file__).resolve().parents[3] / "evidence" / "adapter-bauhaus"

STORE_FIXTURE = FIXTURES / "bauhaus_951_20261207_leading.csv"
ONLINE_FIXTURE = FIXTURES / "bauhaus_online_20261207_leading.csv"
INDEX_EVIDENCE = EVIDENCE / "gcs_index_20261208.html"


def load_fixture(path: Path) -> str:
    # The published files are UTF-8 with BOM, comma-separated, CRLF.
    return path.read_text(encoding="utf-8-sig")


@pytest.fixture(scope="module")
def crawler() -> BauhausCrawler:
    return BauhausCrawler()


@pytest.fixture(scope="module")
def store_products(crawler: BauhausCrawler):
    return crawler.parse_csv(load_fixture(STORE_FIXTURE), delimiter=",")


@pytest.fixture(scope="module")
def online_products(crawler: BauhausCrawler):
    return crawler.parse_csv(load_fixture(ONLINE_FIXTURE), delimiter=",")


@pytest.mark.parametrize(
    "fixture", [STORE_FIXTURE, ONLINE_FIXTURE], ids=["store", "online"]
)
def test_parse_fixture(crawler: BauhausCrawler, fixture: Path):
    products = crawler.parse_csv(load_fixture(fixture), delimiter=",")

    assert len(products) == 300
    for product in products:
        assert product.product_id
        assert product.product
        # Every published row has a price and an anchor price (measured on
        # the full files: blanks only in Brand/Base unit/anchor, never price).
        assert product.price is not None and product.price > 0
        assert product.anchor_price is not None and product.anchor_price > 0
        # No anchor date is stated anywhere in the file, so it stays empty.
        assert product.anchor_price_date is None
        # The file publishes no availability column: absence must not be
        # read as "unavailable" (NN 101/2026).
        assert product.available is None
        # No sale/promotion column either.
        assert product.special_price is None
        assert product.special_sale_type is None


@pytest.mark.parametrize(
    "fixture", [STORE_FIXTURE, ONLINE_FIXTURE], ids=["store", "online"]
)
def test_unit_price_and_barcode(crawler: BauhausCrawler, fixture: Path):
    products = crawler.parse_csv(load_fixture(fixture), delimiter=",")

    # "Base price" is the unit price as published; a few rows (2 of 300 in
    # the store excerpt) publish 0, which is kept as published rather than
    # replaced with the retail price.
    for product in products:
        assert product.unit_price is not None and product.unit_price >= 0

    # Barcode column exists; rows without one (bundle placeholders are
    # skipped by keep_row, but a named row may still lack a barcode) get the
    # chain-ID fallback instead of an invented EAN.
    for product in products:
        assert product.barcode


def test_barcode_fallback_for_unnamed_barcode_rows(crawler: BauhausCrawler):
    # A named row with an empty barcode gets "bauhaus:<product_id>".
    text = load_fixture(STORE_FIXTURE)
    header, *rows = text.splitlines()
    columns = header.split(",")
    barcode_at = columns.index("Barcode (GTIN/EAN)")
    rows[0] = ",".join(
        "" if i == barcode_at else v for i, v in enumerate(rows[0].split(","))
    )
    products = crawler.parse_csv("\n".join([header, *rows]), delimiter=",")
    assert products[0].barcode == f"bauhaus:{products[0].product_id}"


def test_known_row_values(crawler: BauhausCrawler, store_products):
    """Exact values of the first row of the real store file."""
    first = store_products[0]
    assert first.product == "SPAX TRX vijak      4.5X80 XXL 150 kom"
    assert first.product_id == "10012830"
    assert first.brand == "Spax"
    assert first.unit == "Komad"
    assert first.price == Decimal("20.95")
    assert first.unit_price == Decimal("0.14")  # 0.139667 rounded to 2dp
    assert first.anchor_price == Decimal("20.95")
    assert first.barcode == "4003530158230"


def test_keep_row_skips_nameless_bundle_rows(crawler: BauhausCrawler):
    # The full store file carries 6 "Set-..." rows with prices but no name;
    # the excerpt keeps its first 300 rows, all named, so none are skipped.
    products = crawler.parse_csv(load_fixture(STORE_FIXTURE), delimiter=",")
    assert len(products) == 300
    assert all(p.product for p in products)

    # A nameless row is dropped before parsing.
    row = {"Product name": "", "Product ID": "Set-Z07260001"}
    assert crawler.keep_row(row) is False
    assert crawler.keep_row({"Product name": "Što", "Product ID": "1"}) is True


def test_missing_required_column_abandons_file(crawler: BauhausCrawler):
    # A file without the anchor price column is a breaking format change.
    text = load_fixture(STORE_FIXTURE)
    header, *rows = text.splitlines()
    columns = header.split(",")
    kept = [c for c in columns if c != "Reference (anchor) price"]
    broken = ",".join(kept) + "\n" + "\n".join(rows)

    with pytest.raises(ValueError, match=r"Reference \(anchor\) price"):
        crawler.parse_csv(broken, delimiter=",")


def test_index_lists_files_for_the_date(crawler: BauhausCrawler, monkeypatch):
    # The real bucket index fetched 2026-12-08 (evidence file); get_index
    # is fed it without network.
    content = INDEX_EVIDENCE.read_text(encoding="utf-8")
    monkeypatch.setattr(crawler, "fetch_text", lambda url, **kw: content)

    urls = crawler.get_index(date(2026, 12, 7))
    assert len(urls) == 9  # 8 stores + the Online file
    assert any("951_Zagreb-Jankomir_2026-12-07.csv" in url for url in urls)
    assert any("Online_2026-12-07.csv" in url for url in urls)

    with pytest.raises(ValueError, match="No Bauhaus price lists"):
        crawler.get_index(date(2026, 1, 1))


def test_build_store_webshop_and_physical(crawler: BauhausCrawler):
    online = crawler.build_store(
        [
            {
                "retail location (shop id)": "Online",
                "retail location (shop name)": "Online",
            }
        ],
        "https://example.invalid/Online_2026-12-07.csv",
    )
    assert online == Store(
        chain="bauhaus",
        store_id="webshop",
        name="Bauhaus webshop",
        store_type="webshop",
        city="",
        street_address="",
        zipcode="",
        items=[],
    )

    physical = crawler.build_store(
        [
            {
                "retail location (shop id)": "951",
                "retail location (shop name)": "Zagreb-Jankomir",
            }
        ],
        "https://example.invalid/951_2026-12-07.csv",
    )
    assert physical.store_id == "951"
    assert physical.name == "Bauhaus Zagreb-Jankomir"
    assert physical.store_type == "store"


# --- Import proof on a scratch DB (never the live cjena DB) ---


def _su(sql: str, database: str) -> str:
    """Run SQL as the postgres superuser (same pattern as the sibling
    adapter lanes' scratch import proofs, e.g. evidence/adapter-bigbang/
    scratch_import_proof.py)."""
    import subprocess

    r = subprocess.run(
        [
            "sudo",
            "-n",
            "-u",
            "postgres",
            "psql",
            "-d",
            database,
            "-v",
            "ON_ERROR_STOP=1",
            "-tAc",
            sql,
        ],
        capture_output=True,
        text=True,
        timeout=120,
    )
    if r.returncode != 0:
        raise RuntimeError(f"psql failed: {r.stderr.strip()}")
    return r.stdout.strip()


def test_import_into_scratch_db(
    tmp_path, store_products, online_products, crawler, monkeypatch
):
    from tests._db_provision import (
        deprovision,
        provision_scratch,
        require_local_postgres,
    )

    require_local_postgres()
    from service.db.psql import PostgresDatabase
    from crawler.store.output import ChainWriter, create_archive

    prov = provision_scratch(with_schema=True)
    try:
        # The private role needs DML on the tables the superuser created,
        # and the minimal cjena.fold_runs mirror the importer's freshness
        # gate (#129) writes to (same prep as the sibling adapter proofs).
        _su(f"GRANT USAGE ON SCHEMA public TO {prov.role}", prov.database)
        _su(
            f"GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES "
            f"IN SCHEMA public TO {prov.role}",
            prov.database,
        )
        _su(
            f"GRANT USAGE, UPDATE ON ALL SEQUENCES IN SCHEMA public TO {prov.role}",
            prov.database,
        )
        _su("CREATE SCHEMA IF NOT EXISTS cjena", prov.database)
        _su(
            "CREATE TABLE IF NOT EXISTS cjena.fold_runs ("
            "chain_id INTEGER NOT NULL REFERENCES chains(id), "
            "price_date DATE NOT NULL, "
            "folded_at TIMESTAMPTZ NOT NULL, "
            "verdict TEXT NOT NULL, "
            "gate_reason TEXT, "
            "prices_in INTEGER, "
            "n_stores INTEGER, "
            "PRIMARY KEY (chain_id, price_date))",
            prov.database,
        )
        _su(f"GRANT USAGE ON SCHEMA cjena TO {prov.role}", prov.database)
        _su(
            f"GRANT SELECT, INSERT, UPDATE ON ALL TABLES IN SCHEMA cjena "
            f"TO {prov.role}",
            prov.database,
        )

        db = PostgresDatabase(prov.dsn, min_size=1, max_size=2)
        # Point the real importer at the scratch DSN, never the live DB.
        monkeypatch.setattr(importer, "db", db)

        # Build the archive the crawler would write for the two files:
        # one physical store and the webshop.
        day = tmp_path / "2026-12-07"
        writer = ChainWriter(day / "bauhaus")
        store = Store(
            chain="bauhaus",
            store_id="951",
            name="Bauhaus Zagreb-Jankomir",
            store_type="store",
            city="",
            street_address="",
            zipcode="",
            items=store_products,
        )
        webshop = Store(
            chain="bauhaus",
            store_id="webshop",
            name="Bauhaus webshop",
            store_type="webshop",
            city="",
            street_address="",
            zipcode="",
            items=online_products,
        )
        writer.add(store)
        writer.add(webshop)
        writer.finish()

        archive = tmp_path / "2026-12-07.zip"
        create_archive(day, archive)

        async def _go():
            await db.connect()
            try:
                failed = await importer.import_archive(
                    archive, compute_stats_flag=False
                )
                assert failed == []

                async with db._get_conn() as conn:
                    n_prices = await conn.fetchval("SELECT count(*) FROM prices")
                    n_stores = await conn.fetchval("SELECT count(*) FROM stores")
                    n_products = await conn.fetchval(
                        "SELECT count(*) FROM chain_products WHERE chain_id = "
                        "(SELECT id FROM chains WHERE code = 'bauhaus')"
                    )
                    n_fresh = await conn.fetchval(
                        "SELECT count(*) FROM cjena.fold_runs WHERE chain_id = "
                        "(SELECT id FROM chains WHERE code = 'bauhaus')"
                    )
                return n_prices, n_stores, n_products, n_fresh
            finally:
                await db.close()

        n_prices, n_stores, n_products, n_fresh = asyncio.run(_go())

        # 300 rows per file, both named; no row is lost on the way in.
        assert n_prices == 600
        assert n_stores == 2
        # chain_products is distinct per chain: the webshop list mirrors the
        # store list (measured: identical product IDs in both excerpts).
        assert n_products == 300
        assert n_fresh == 1
    finally:
        deprovision(prov)
