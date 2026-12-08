"""Parser tests for the Školska knjiga price-list adapter (issue #536).

Both fixtures are real leading excerpts (header + 300 rows) of published
files served from webshopskripta.skolskaknjiga.hr/cjenici: the 2026-12-07
internet-sales (webshop) file and a 2026-11-26 bookstore file, from two
different publication days so the tests also cover format stability across
versions. See adapter-skolska-knjiga-report.md for the trimming note and
the measurements on the full files.

The import proof at the bottom uses the scratch-DB pattern
(tests/_db_provision.py): a private database + role, the upstream schema,
the real importer, and row counts read back. NEVER the live cjena DB.
"""

import asyncio
import csv
import importlib
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest

from crawler.store.models import Store
from crawler.store.skolska_knjiga import SkolskaKnjigaCrawler

# "import" is a keyword, so the module can't be imported with a statement
importer = importlib.import_module("service.db.import")

FIXTURES = Path(__file__).resolve().parents[2] / "fixtures" / "skolska_knjiga"
EVIDENCE = Path(__file__).resolve().parents[3] / "evidence" / "adapter-skolska-knjiga"

ONLINE_FIXTURE = FIXTURES / "skolska_knjiga_online_20261207_leading.csv"
STORE_FIXTURE = FIXTURES / "skolska_knjiga_store_20261126_leading.csv"
MANIFEST_EVIDENCE = EVIDENCE / "manifest_20261208.json"


def load_fixture(path: Path) -> str:
    # The published files are UTF-8 with BOM, semicolon-separated.
    return path.read_text(encoding="utf-8-sig")


def raw_rows(path: Path) -> list[dict[str, str]]:
    with path.open(encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f, delimiter=";"))


@pytest.fixture(scope="module")
def crawler() -> SkolskaKnjigaCrawler:
    return SkolskaKnjigaCrawler()


@pytest.fixture(scope="module")
def online_products(crawler: SkolskaKnjigaCrawler):
    return crawler.parse_csv(load_fixture(ONLINE_FIXTURE), delimiter=";")


@pytest.fixture(scope="module")
def store_products(crawler: SkolskaKnjigaCrawler):
    return crawler.parse_csv(load_fixture(STORE_FIXTURE), delimiter=";")


@pytest.mark.parametrize(
    "fixture", [ONLINE_FIXTURE, STORE_FIXTURE], ids=["online", "store"]
)
def test_parse_fixture(crawler: SkolskaKnjigaCrawler, fixture: Path):
    products = crawler.parse_csv(load_fixture(fixture), delimiter=";")
    raw = raw_rows(fixture)

    assert len(products) == len(raw) == 300
    for product, row in zip(products, raw):
        assert product.product == row["Naziv artikla"]
        assert product.product_id == row["Šifra artikla"]
        assert product.unit == row["Jedinica mjere"] == "komad"
        # Every published row has a retail price and an anchor price
        # (measured on the full files: blanks only in Marka/Neto količina/
        # Cijena za jedinicu mj., never in price columns).
        assert product.price is not None and product.price > 0
        assert product.anchor_price is not None and product.anchor_price > 0
        assert product.price == Decimal(row["MP cijena"].replace(",", "."))
        # No anchor date is stated anywhere in the file, so it stays empty.
        assert product.anchor_price_date is None
        # The file publishes no availability column: absence must not be
        # read as "unavailable" (NN 101/2026).
        assert product.available is None
        # Neither a name-of-sale column: None, never invented.
        assert product.special_sale_type is None
        # Marka/Neto količina/Cijena za jedinicu mj. are empty in every
        # measured row; the unit price falls back to the retail price.
        assert product.brand == ""
        assert product.quantity == ""
        assert product.unit_price == product.price

        if row["Akcija"] == "Da":
            # On sale rows the published price is the sale price, and the
            # anchor (regular) price is higher.
            assert product.special_price == product.price
            assert product.anchor_price > product.price
        else:
            assert product.special_price is None

        # "Barkod" and "EAN barkod" carry the same value; rows without one
        # get the chain-ID fallback instead of an invented EAN.
        if row["Barkod"].strip():
            assert product.barcode == row["Barkod"]
            assert row["EAN barkod"] == row["Barkod"]
        else:
            assert product.barcode == f"skolska_knjiga:{product.product_id}"


def test_known_row_values_online(crawler: SkolskaKnjigaCrawler, online_products):
    """Exact values of the first row of the real 2026-12-07 webshop file."""
    first = online_products[0]
    assert first.product == "KOLAŽ PAPIR-25 BOJA-5 TEKSTURA"
    assert first.product_id == "011805"
    assert first.price == Decimal("2.12")
    assert first.anchor_price == Decimal("2.12")
    assert first.barcode == "3850150118059"
    assert first.available is None


def test_known_row_values_store(crawler: SkolskaKnjigaCrawler, store_products):
    """Exact values of the first row of the real 2026-11-26 bookstore file."""
    first = store_products[0]
    assert first.product == "U SUSRET ZDRAVLJU"
    assert first.product_id == "000005"
    assert first.price == Decimal("5.97")
    assert first.anchor_price == Decimal("5.97")
    assert first.barcode == "9789530000056"
    assert first.available is None


def test_missing_required_column_abandons_file(crawler: SkolskaKnjigaCrawler):
    # A file without the anchor price column is a breaking format change.
    text = load_fixture(STORE_FIXTURE)
    header, *rows = text.splitlines()
    columns = header.split(";")
    kept = [c for c in columns if c != "Bazna cijena"]
    broken = ";".join(kept) + "\n" + "\n".join(rows)

    with pytest.raises(ValueError, match=r"Bazna cijena"):
        crawler.parse_csv(broken, delimiter=";")


def test_get_index_from_real_manifest(crawler: SkolskaKnjigaCrawler, monkeypatch):
    # The real manifest.json fetched 2026-12-08 (evidence file); get_index
    # is fed it without network.
    content = MANIFEST_EVIDENCE.read_text(encoding="utf-8")
    monkeypatch.setattr(crawler, "fetch_text", lambda url, **kw: content)

    entries = crawler.get_index(date(2026, 12, 7))
    # 31 ROBA files for that day; the USLUGA services file is skipped.
    assert len(entries) == 31
    assert all(e["kind"] == "ROBA" for e in entries)
    assert all(e["date"] == "2026-12-07" for e in entries)

    online = next(e for e in entries if e["code"] == "0292")
    url = crawler.file_url(online)
    # "#" in file names must be percent-encoded.
    assert url == (
        "https://webshopskripta.skolskaknjiga.hr/cjenici/2026-12-07/"
        "38967655335%23PRODAJA_PUTEM_INTERNETA%23Masarykova_28%230292"
        "%23ROBA%2326341%2320261207_0303.csv"
    )

    with pytest.raises(ValueError, match="No Školska knjiga price lists"):
        crawler.get_index(date(2026, 1, 1))


def test_build_store_webshop_and_physical(crawler: SkolskaKnjigaCrawler):
    # The two entries below are verbatim manifest entries measured on
    # 2026-12-07 (evidence/adapter-skolska-knjiga/manifest_20261208.json).
    online = crawler.build_store(
        {
            "address": "Masarykova 28",
            "branch": "Internet prodaja",
            "code": "0292",
            "kind": "ROBA",
            "name": "38967655335#PRODAJA_PUTEM_INTERNETA#Masarykova_28#0292"
            "#ROBA#26341#20261207_0303.csv",
            "date": "2026-12-07",
        }
    )
    assert online == Store(
        chain="skolska_knjiga",
        store_id="0292",
        name="Internet prodaja",
        store_type="webshop",
        city="",
        street_address="Masarykova 28",
        zipcode="",
        items=[],
    )

    physical = crawler.build_store(
        {
            "address": "Masarykova 28, 10000 Zagreb",
            "branch": "Knjižara P02 Masarykova 28, ZG",
            "code": "P222",
            "kind": "ROBA",
            "name": "38967655335#PRODAVAONICA#Masarykova_28_10000_Zagreb#P222"
            "#ROBA#26341#20261207_0301.csv",
            "date": "2026-12-07",
        }
    )
    assert physical.store_id == "P222"
    assert physical.name == "Knjižara P02 Masarykova 28, ZG"
    assert physical.store_type == "store"
    # The published address splits into street, postal code and city.
    assert physical.street_address == "Masarykova 28"
    assert physical.zipcode == "10000"
    assert physical.city == "Zagreb"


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

        # Build the archive the crawler would write for the two files: the
        # webshop store and a bookstore. The fixtures come from two
        # publication days (2026-12-07 and 2026-11-26); the proof only
        # exercises the import plumbing, so both go into one archive day.
        day = tmp_path / "2026-12-07"
        writer = ChainWriter(day / "skolska_knjiga")
        webshop = Store(
            chain="skolska_knjiga",
            store_id="0292",
            name="Internet prodaja",
            store_type="webshop",
            city="",
            street_address="Masarykova 28",
            zipcode="",
            items=online_products,
        )
        bookstore = Store(
            chain="skolska_knjiga",
            store_id="P222",
            name="Knjižara P02 Masarykova 28, ZG",
            store_type="store",
            city="Zagreb",
            street_address="Masarykova 28",
            zipcode="10000",
            items=store_products,
        )
        writer.add(webshop)
        writer.add(bookstore)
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
                        "(SELECT id FROM chains WHERE code = 'skolska_knjiga')"
                    )
                    n_fresh = await conn.fetchval(
                        "SELECT count(*) FROM cjena.fold_runs WHERE chain_id = "
                        "(SELECT id FROM chains WHERE code = 'skolska_knjiga')"
                    )
                return n_prices, n_stores, n_products, n_fresh
            finally:
                await db.close()

        n_prices, n_stores, n_products, n_fresh = asyncio.run(_go())

        # 300 rows per file, both named; no row is lost on the way in.
        assert n_prices == 600
        assert n_stores == 2
        # chain_products is distinct per chain: the two excerpts share 5 of
        # their 300 product IDs (measured), so the union is 595.
        assert n_products == 595
        assert n_fresh == 1
    finally:
        deprovision(prov)
