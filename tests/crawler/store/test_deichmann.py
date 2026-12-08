"""Parser tests for the Deichmann price-list adapter (issue #538).

Both fixtures are real leading excerpts (header + 300 rows) of the published
2026-12-07 files, fetched without a browser from the asset.deichmann.com
CDN: the DHR1 Zagreb Avenue Mall file and the DHR20 Split City Center One
file. See adapter-deichmann-report.md for the trimming note and the
measurements on the full files.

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

from crawler.store.deichmann import DeichmannCrawler
from crawler.store.models import Store

# "import" is a keyword, so the module can't be imported with a statement
importer = importlib.import_module("service.db.import")

FIXTURES = Path(__file__).resolve().parents[2] / "fixtures" / "deichmann"
EVIDENCE = Path(__file__).resolve().parents[3] / "evidence" / "adapter-deichmann"

DHR1_FIXTURE = FIXTURES / "deichmann_dhr1_20261207_leading.csv"
DHR20_FIXTURE = FIXTURES / "deichmann_dhr20_20261207_leading.csv"
INDEX_EVIDENCE = EVIDENCE / "pricelist_index_20261208.html"


def load_fixture(path: Path) -> str:
    # The published files are UTF-8 without BOM, comma-separated, LF.
    return path.read_text(encoding="utf-8")


@pytest.fixture(scope="module")
def crawler() -> DeichmannCrawler:
    return DeichmannCrawler()


@pytest.fixture(scope="module")
def dhr1_products(crawler: DeichmannCrawler):
    return crawler.parse_csv(load_fixture(DHR1_FIXTURE), delimiter=",")


@pytest.fixture(scope="module")
def dhr20_products(crawler: DeichmannCrawler):
    return crawler.parse_csv(load_fixture(DHR20_FIXTURE), delimiter=",")


@pytest.mark.parametrize(
    "fixture", [DHR1_FIXTURE, DHR20_FIXTURE], ids=["dhr1", "dhr20"]
)
def test_parse_fixture(crawler: DeichmannCrawler, fixture: Path):
    products = crawler.parse_csv(load_fixture(fixture), delimiter=",")

    assert len(products) == 300
    for product in products:
        assert product.product_id
        assert product.product
        # Every published row has a price and an anchor price (measured on
        # the full files: 13,879 and 12,217 rows, never blank).
        assert product.price is not None and product.price > 0
        assert product.anchor_price is not None and product.anchor_price > 0
        # The anchor date is published per row and parsed to ISO.
        assert product.anchor_price_date is not None
        assert len(product.anchor_price_date) == 10
        # The file publishes no availability column: absence must not be
        # read as "unavailable" (NN 101/2026).
        assert product.available is None
        # Every row ends up with a barcode: the EAN column, or the
        # chain-ID fallback where the EAN is blank (95 of 13,879 rows).
        assert product.barcode


@pytest.mark.parametrize(
    "fixture", [DHR1_FIXTURE, DHR20_FIXTURE], ids=["dhr1", "dhr20"]
)
def test_sale_rows(crawler: DeichmannCrawler, fixture: Path):
    products = crawler.parse_csv(load_fixture(fixture), delimiter=",")

    sale = [p for p in products if p.special_sale_type]
    assert sale, "the excerpt contains sale rows"
    for product in sale:
        # One price column plus a sale name: the published price is the
        # sale price, so special_price equals price on sale rows.
        assert product.special_price == product.price
        sale_type = product.special_sale_type
        assert sale_type is not None
        assert sale_type.startswith("Sale -")
        # The anchor price is the regular reference price, higher on sale
        # rows (verified: 24.49 = 34.99 * 0.70 on a "Sale -30.0%" row).
        assert product.anchor_price is not None
        assert product.anchor_price > product.price

    regular = [p for p in products if not p.special_sale_type]
    assert regular
    for product in regular:
        assert product.special_price is None


def test_barcode_fallback_for_blank_ean_rows(crawler: DeichmannCrawler):
    # The first row of the DHR1 file has no EAN; it gets the chain-ID
    # fallback instead of an invented barcode.
    text = load_fixture(DHR1_FIXTURE)
    products = crawler.parse_csv(text, delimiter=",")
    assert products[0].barcode == f"deichmann:{products[0].product_id}"

    # A row that does publish an EAN keeps it.
    with_ean = [p for p in products if p.barcode.isdigit()]
    assert with_ean
    assert all(len(p.barcode) >= 8 for p in with_ean)


def test_known_row_values_dhr1(crawler: DeichmannCrawler, dhr1_products):
    """Exact values of the first row of the real DHR1 file."""
    first = dhr1_products[0]
    assert first.product == "NV"
    assert first.product_id == "1542932"
    assert first.brand == "Victory"
    assert first.price == Decimal("3.31")
    assert first.unit_price == Decimal("3.31")  # column empty -> price
    assert first.anchor_price == Decimal("9.16")
    assert first.anchor_price_date == "2026-09-10"
    # The EAN column is blank on this row -> chain-ID fallback.
    assert first.barcode == "deichmann:1542932"
    assert first.available is None
    assert first.special_price is None
    assert first.special_sale_type is None
    # The unit column exists but is empty in every row measured.
    assert first.unit == ""


def test_known_row_values_dhr20(crawler: DeichmannCrawler, dhr20_products):
    """Exact values of the first row of the real DHR20 file."""
    first = dhr20_products[0]
    assert first.product == "U NK ED LTWT ANKLE 3P 132"
    assert first.product_id == "39376199"
    assert first.brand == "Nike"
    assert first.price == Decimal("14.99")
    assert first.anchor_price == Decimal("14.99")
    assert first.anchor_price_date == "2026-10-09"
    assert first.barcode == "0198487835250"


def test_known_sale_row(crawler: DeichmannCrawler, dhr1_products):
    """A sale row: the published price is the discounted one."""
    by_id = {p.product_id: p for p in dhr1_products}
    sale = by_id["11026314"]
    assert sale.price == Decimal("24.49")
    assert sale.special_price == Decimal("24.49")
    assert sale.special_sale_type == "Sale -30.0%"
    assert sale.anchor_price == Decimal("34.99")


def test_missing_required_column_abandons_file(crawler: DeichmannCrawler):
    # A file without the anchor price column is a breaking format change.
    text = load_fixture(DHR1_FIXTURE)
    header, *rows = text.splitlines()
    columns = header.split(",")
    kept = [c for c in columns if c != "Bazna cijena"]
    broken = ",".join(kept) + "\n" + "\n".join(rows)

    with pytest.raises(ValueError, match="Bazna cijena"):
        crawler.parse_csv(broken, delimiter=",")


def test_index_lists_files_for_the_date(crawler: DeichmannCrawler, monkeypatch):
    # The real pricelist page fetched 2026-12-08 (evidence file); get_index
    # is fed it without network. The page lists 55 store files, all dated
    # 2026-12-07.
    content = INDEX_EVIDENCE.read_text(encoding="utf-8")
    monkeypatch.setattr(crawler, "fetch_text", lambda url, **kw: content)

    urls = crawler.get_index(date(2026, 12, 7))
    assert len(urls) == 55
    assert any("DHR1_ROBA_001_20261207_0700.csv" in url for url in urls)
    assert all("pricelist/dhr/20261207/" in url for url in urls)

    # The page keeps no history: another day raises.
    with pytest.raises(ValueError, match="No Deichmann price lists"):
        crawler.get_index(date(2026, 1, 1))


def test_store_from_url():
    crawler = DeichmannCrawler()
    store = crawler.store_from_url(
        "https://asset.deichmann.com/raw/upload/v1796623592/pricelist/dhr/"
        "20261207/60959154399_ZAGREB_AVENUE_MALL_AVENIJA_DUBROVNIK_16_"
        "DHR1_ROBA_001_20261207_0700.csv"
    )
    assert store == Store(
        chain="deichmann",
        store_id="DHR1",
        name="Deichmann ZAGREB AVENUE MALL AVENIJA DUBROVNIK 16",
        store_type="store",
        city="",
        street_address="",
        zipcode="",
        items=[],
    )

    # A percent-encoded name (Croatian diacritics) decodes; a file name
    # without a store code falls back to the stem so the store is not lost.
    encoded = crawler.store_from_url(
        "https://asset.deichmann.com/x/60959154399_POZEGA_SUPERNOVA_"
        "POZEGA_ZAGREBA%C4%8CKA_ULICA_52_DHR47_ROBA_001_20261207_0700.csv"
    )
    assert encoded.store_id == "DHR47"
    assert encoded.name == "Deichmann POZEGA SUPERNOVA POZEGA ZAGREBAČKA ULICA 52"

    fallback = crawler.store_from_url("https://asset.deichmann.com/x/weird.csv")
    assert fallback.store_id == "weird"
    assert fallback.name == "Deichmann weird"


# --- Import proof on a scratch DB (never the live cjena DB) ---


def _su(sql: str, database: str) -> str:
    """Run SQL as the postgres superuser (same pattern as the sibling
    adapter lanes' scratch import proofs, e.g. tests/crawler/store/
    test_bauhaus.py)."""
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


def test_import_into_scratch_db(tmp_path, dhr1_products, dhr20_products, monkeypatch):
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
        # one physical store per file.
        day = tmp_path / "2026-12-07"
        writer = ChainWriter(day / "deichmann")
        store1 = Store(
            chain="deichmann",
            store_id="DHR1",
            name="Deichmann ZAGREB AVENUE MALL AVENIJA DUBROVNIK 16",
            store_type="store",
            city="",
            street_address="",
            zipcode="",
            items=dhr1_products,
        )
        store20 = Store(
            chain="deichmann",
            store_id="DHR20",
            name="Deichmann SPLIT CITY CENTER ONE VUKOVARSKA 207",
            store_type="store",
            city="",
            street_address="",
            zipcode="",
            items=dhr20_products,
        )
        writer.add(store1)
        writer.add(store20)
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
                        "(SELECT id FROM chains WHERE code = 'deichmann')"
                    )
                    n_fresh = await conn.fetchval(
                        "SELECT count(*) FROM cjena.fold_runs WHERE chain_id = "
                        "(SELECT id FROM chains WHERE code = 'deichmann')"
                    )
                return n_prices, n_stores, n_products, n_fresh
            finally:
                await db.close()

        n_prices, n_stores, n_products, n_fresh = asyncio.run(_go())

        # Each file publishes 300 rows but only 290 distinct article numbers
        # (variant rows repeat the code); the importer dedupes within the
        # file (last row per code wins), so 290 prices land per store.
        assert n_prices == 580
        assert n_stores == 2
        # chain_products is distinct per chain: 571 distinct article numbers
        # across the two excerpts (9 article numbers appear in both stores).
        assert n_products == 571
        assert n_fresh == 1
    finally:
        deprovision(prov)
