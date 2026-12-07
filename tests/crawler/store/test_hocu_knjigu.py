"""Parser tests for the Hoću knjigu price-list adapter (issue #535).

Both fixtures are real leading excerpts (header + 300 rows) of the published
per-store CSVs fetched 2026-12-08 from https://hocuknjigu.hr/cjenici: the
P04 Jankomir33 Zagreb Susedgrad file of 2026-12-01 and the P11 Putbrodarice6
Split file of 2026-12-07. See adapter-hocu-knjigu-report.md for the
trimming note and the measurements on the full files.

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

from crawler.store.hocu_knjigu import HocuKnjiguCrawler
from crawler.store.models import Store

# "import" is a keyword, so the module can't be imported with a statement
importer = importlib.import_module("service.db.import")

FIXTURES = Path(__file__).resolve().parents[2] / "fixtures" / "hocu_knjigu"
EVIDENCE = Path(__file__).resolve().parents[3] / "evidence" / "adapter-hocu-knjigu"

P04_FIXTURE = FIXTURES / "hocu_knjigu_p04_20261201_leading.csv"
P11_FIXTURE = FIXTURES / "hocu_knjigu_p11_20261207_leading.csv"
INDEX_EVIDENCE = EVIDENCE / "cjenici_index_20261208.html"


def load_fixture(path: Path) -> str:
    # The published files are UTF-8 without BOM, semicolon-separated, CRLF.
    return path.read_text(encoding="utf-8")


@pytest.fixture(scope="module")
def crawler() -> HocuKnjiguCrawler:
    return HocuKnjiguCrawler()


@pytest.mark.parametrize("fixture", [P04_FIXTURE, P11_FIXTURE], ids=["p04", "p11"])
def test_parse_fixture(crawler: HocuKnjiguCrawler, fixture: Path):
    products = crawler.parse_csv(load_fixture(fixture), delimiter=";")

    # The excerpt keeps the file's first 300 rows; the placeholder row
    # (whitespace-only name, Šifra 100000) is skipped by keep_row.
    assert len(products) == 299
    for product in products:
        assert product.product_id
        assert product.product.strip()
        assert product.unit == "KOM"
        # Every published row has a price and an anchor price (measured on
        # the full files: blanks only in a handful of rows, never price).
        assert product.price is not None and product.price > 0
        # No anchor date is stated anywhere in the file, so it stays empty.
        assert product.anchor_price_date is None
        # The file publishes availability on every row (dostupno/nedostupno).
        assert product.available is True or product.available is False


@pytest.mark.parametrize("fixture", [P04_FIXTURE, P11_FIXTURE], ids=["p04", "p11"])
def test_availability_flags(crawler: HocuKnjiguCrawler, fixture: Path):
    products = crawler.parse_csv(load_fixture(fixture), delimiter=";")
    # The full files publish both values; the excerpts must contain both too.
    assert any(p.available is True for p in products)
    assert any(p.available is False for p in products)
    assert all(p.available is not None for p in products)


@pytest.mark.parametrize("fixture", [P04_FIXTURE, P11_FIXTURE], ids=["p04", "p11"])
def test_unit_price_falls_back_to_price(crawler: HocuKnjiguCrawler, fixture: Path):
    products = crawler.parse_csv(load_fixture(fixture), delimiter=";")
    # "Cijena za jedinicu mjere" is empty on every row of the measured
    # files, so unit_price falls back to the published price (base class).
    for product in products:
        assert product.unit_price == product.price


def test_known_row_values(crawler: HocuKnjiguCrawler):
    """Exact values of rows present in both real files."""
    products = crawler.parse_csv(load_fixture(P04_FIXTURE), delimiter=";")
    by_id = {p.product_id: p for p in products}

    # A regular, unavailable row (the first named row of the file).
    regular = by_id["100001"]
    assert regular.product == "Boka Kotorska od kampanela do kampanela !!"
    assert regular.brand == "AGM d.o.o."
    assert regular.price == Decimal("35.84")
    assert regular.anchor_price == Decimal("35.84")
    assert regular.barcode == "9789531743983"
    assert regular.available is False
    assert regular.special_price is None
    assert regular.special_sale_type is None


def test_sale_rows_mirror_price(crawler: HocuKnjiguCrawler):
    # One price column plus a DA/NE flag: on DA rows the published price is
    # the sale price (same handling as Pevex and Emmezeta). The excerpt's
    # first 300 rows contain no DA row (measured), so the flag is exercised
    # on a row shaped exactly like the real DA rows of the full files.
    row = {
        "Naziv proizvoda": "Šalica For him set",
        "Šifra artikla": "101752",
        "Marka proizvoda": "",
        "Jedinica mjere": "KOM",
        "Cijena za jedinicu mjere": "",
        "Maloprodajna cijena": "6,37",
        "Posebni oblik prodaje": "DA",
        "Naziv posebnog oblika prodaje": "Trajno sniženje-igračke i dar",
        "Dodatna / sidrena cijena": "10,62",
        "Barkod": "3856005148233",
        "Dostupnost": "nedostupno",
    }
    header = ";".join(row)
    values = ";".join(str(v) for v in row.values())
    products = crawler.parse_csv(f"{header}\n{values}\n", delimiter=";")
    assert len(products) == 1
    product = products[0]
    assert product.price == Decimal("6.37")
    assert product.special_price == Decimal("6.37")
    assert product.anchor_price == Decimal("10.62")
    assert product.special_sale_type == "Trajno sniženje-igračke i dar"
    assert product.available is False


def test_keep_row_skips_nameless_placeholder(crawler: HocuKnjiguCrawler):
    # The full files carry a placeholder row (Šifra 100000) whose name is
    # whitespace; it is dropped before parsing.
    row = {"Naziv proizvoda": "   ", "Šifra artikla": "100000"}
    assert crawler.keep_row(row) is False
    assert crawler.keep_row({"Naziv proizvoda": "Boka", "Šifra artikla": "1"}) is True


def test_barcode_fallback_for_unnamed_barcode_rows(crawler: HocuKnjiguCrawler):
    # A named row with an empty barcode gets "hocu_knjigu:<product_id>".
    # The full files have 4 such rows (measured), e.g. "Poklon bon Hoću
    # knjigu" (POKLON BON); the excerpt's first 300 rows contain none, so
    # the fallback is exercised on a row shaped like them.
    text = load_fixture(P04_FIXTURE)
    header, *rows = text.splitlines()
    columns = header.split(";")
    barcode_at = columns.index("Barkod")
    rows[1] = ";".join(
        "" if i == barcode_at else v for i, v in enumerate(rows[1].split(";"))
    )
    products = crawler.parse_csv("\n".join([header, *rows]), delimiter=";")
    assert products[0].barcode == f"hocu_knjigu:{products[0].product_id}"


def test_missing_required_column_abandons_file(crawler: HocuKnjiguCrawler):
    # A file without the anchor price column is a breaking format change.
    text = load_fixture(P04_FIXTURE)
    header, *rows = text.splitlines()
    columns = header.split(";")
    kept = [c for c in columns if c != "Dodatna / sidrena cijena"]
    broken = ";".join(kept) + "\n" + "\n".join(rows)

    with pytest.raises(ValueError, match="sidrena"):
        crawler.parse_csv(broken, delimiter=";")


def test_index_lists_files_for_the_date(crawler: HocuKnjiguCrawler, monkeypatch):
    # The real index page fetched 2026-12-08 (evidence file); get_index is
    # fed it without network.
    content = INDEX_EVIDENCE.read_text(encoding="utf-8")
    monkeypatch.setattr(crawler, "fetch_text", lambda url, **kw: content)

    entries = crawler.get_index(date(2026, 12, 7))
    assert len(entries) == 12  # 12 stores listed for the day
    codes = {code for code, _name, _url in entries}
    assert codes == {
        "P02",
        "P04",
        "P05",
        "P06",
        "P07",
        "P08",
        "P09",
        "P10",
        "P11",
        "P12",
        "P13",
        "P14",
    }
    # Both link shapes on the page resolve to absolute URLs.
    assert any(url.startswith("https://hocuknjigu.hr/") for _c, _n, url in entries)

    with pytest.raises(ValueError, match="No Hoću knjigu price lists"):
        crawler.get_index(date(2026, 1, 1))


def test_build_store(crawler: HocuKnjiguCrawler):
    store = crawler.build_store(
        "P04", "JANKOMIR33, ZAGREBSUSEDGRAD", "https://example.invalid/x.CSV"
    )
    assert store == Store(
        chain="hocu_knjigu",
        store_id="P04",
        name="Hocu knjigu JANKOMIR33, ZAGREBSUSEDGRAD",
        store_type="store",
        city="",
        street_address="",
        zipcode="",
        items=[],
    )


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


def test_import_into_scratch_db(tmp_path, crawler, monkeypatch):
    from tests._db_provision import (
        deprovision,
        provision_scratch,
        require_local_postgres,
    )

    require_local_postgres()
    from service.db.psql import PostgresDatabase
    from crawler.store.output import ChainWriter, create_archive

    p04_products = crawler.parse_csv(load_fixture(P04_FIXTURE), delimiter=";")
    p11_products = crawler.parse_csv(load_fixture(P11_FIXTURE), delimiter=";")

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

        # Build the archive the crawler would write for the two files.
        day = tmp_path / "2026-12-07"
        writer = ChainWriter(day / "hocu_knjigu")
        writer.add(
            Store(
                chain="hocu_knjigu",
                store_id="P04",
                name="Hocu knjigu JANKOMIR33, ZAGREBSUSEDGRAD",
                store_type="store",
                city="",
                street_address="",
                zipcode="",
                items=p04_products,
            )
        )
        writer.add(
            Store(
                chain="hocu_knjigu",
                store_id="P11",
                name="Hocu knjigu PUTBRODARICE6, SPLIT",
                store_type="store",
                city="",
                street_address="",
                zipcode="",
                items=p11_products,
            )
        )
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
                        "(SELECT id FROM chains WHERE code = 'hocu_knjigu')"
                    )
                    n_fresh = await conn.fetchval(
                        "SELECT count(*) FROM cjena.fold_runs WHERE chain_id = "
                        "(SELECT id FROM chains WHERE code = 'hocu_knjigu')"
                    )
                return n_prices, n_stores, n_products, n_fresh
            finally:
                await db.close()

        n_prices, n_stores, n_products, n_fresh = asyncio.run(_go())

        # 299 rows per file, both named; no row is lost on the way in.
        assert n_prices == 598
        assert n_stores == 2
        # chain_products is distinct per chain: the two excerpts carry the
        # same national catalogue (measured: identical product IDs), so it
        # dedupes to 299.
        assert n_products == 299
        assert n_fresh == 1
    finally:
        deprovision(prov)
