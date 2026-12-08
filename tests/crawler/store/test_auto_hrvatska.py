"""Parser tests for the Auto Hrvatska price-list adapter (cjena-hr#534).

Both fixtures are complete real files published at
https://wc.autohrvatska.hr/CjeniciZaWeb/Cjenik rabljenih vozila/ on
2026-11-27 and 2026-12-07 (470 rows each, headerless). See
adapter-auto_hrvatska-report.md.
"""

import asyncio
import datetime
from decimal import Decimal
from pathlib import Path

import pytest

from crawler.store.auto_hrvatska import AutoHrvatskaCrawler

FIXTURES = Path(__file__).resolve().parents[2] / "fixtures" / "auto_hrvatska"

OLD_FIXTURE = FIXTURES / "used_vehicles_20261127.csv"
NEW_FIXTURE = FIXTURES / "used_vehicles_20261207.csv"


def load_fixture(path: Path) -> str:
    # The published files are UTF-8, CRLF, ";"-separated, no quotes.
    return path.read_text(encoding="utf-8-sig")


@pytest.fixture(scope="module")
def crawler() -> AutoHrvatskaCrawler:
    return AutoHrvatskaCrawler()


@pytest.mark.parametrize("fixture", [OLD_FIXTURE, NEW_FIXTURE], ids=["old", "new"])
def test_parse_fixture(crawler: AutoHrvatskaCrawler, fixture: Path):
    products = crawler.parse_file(load_fixture(fixture))

    # Measured on the full files: 470 rows, 158 without any price, so
    # 312 priced rows are kept.
    assert len(products) == 312
    for product in products:
        assert product.product
        assert product.product_id
        assert product.unit == "KOM"
        assert product.price is not None and product.price > 0
        assert product.unit_price is not None
        # No EAN on most rows; the base fallback fills the chain-scoped ID.
        assert product.barcode
        # Availability is not published: absence stays None, never False.
        assert product.available is None


@pytest.mark.parametrize("fixture", [OLD_FIXTURE, NEW_FIXTURE], ids=["old", "new"])
def test_anchor_price_equals_price(crawler: AutoHrvatskaCrawler, fixture: Path):
    products = crawler.parse_file(load_fixture(fixture))
    # Measured: the three price columns are equal on every priced row.
    for product in products:
        assert product.anchor_price == product.price
        assert product.unit_price == product.price


def test_known_rows(crawler: AutoHrvatskaCrawler):
    """Exact values of rows present in both real files."""
    products = crawler.parse_file(load_fixture(OLD_FIXTURE))
    by_id = {p.product_id: p for p in products}

    row = by_id["6R64193"]
    assert row.product == "FIAT DOBLO 1.6 MJT COMBI MAXI"
    assert row.brand == "FIAT"
    assert row.price == Decimal("12100.00")
    assert row.unit == "KOM"
    assert row.quantity == "1"
    # No EAN published for this row: the fallback is the chain-scoped ID.
    assert row.barcode == "auto_hrvatska:6R64193"
    assert row.available is None
    assert row.special_price is None

    # The EAN-13 rows keep their published barcode.
    ean_rows = [p for p in products if p.barcode.startswith("21098")]
    assert ean_rows
    for product in ean_rows:
        assert len(product.barcode) == 13 and product.barcode.isdigit()


def test_no_price_rows_are_skipped(crawler: AutoHrvatskaCrawler):
    # The files carry 470 rows; 158 publish no price in any price column.
    text = load_fixture(NEW_FIXTURE)
    total_rows = sum(1 for line in text.splitlines() if line.strip())
    products = crawler.parse_file(text)
    assert total_rows == 470
    assert len(products) == 470 - 158


def test_empty_file_raises(crawler: AutoHrvatskaCrawler):
    with pytest.raises(ValueError, match="empty"):
        crawler.parse_file("")


def test_changed_column_count_abandons_file(crawler: AutoHrvatskaCrawler):
    # A file whose first data row lost a column is a format change.
    lines = load_fixture(NEW_FIXTURE).splitlines()
    truncated = ";".join(lines[0].split(";")[:-1])
    broken = truncated + "\n" + lines[1]
    with pytest.raises(ValueError, match="columns"):
        crawler.parse_file(broken)


def test_header_row_is_skipped_when_published(crawler: AutoHrvatskaCrawler):
    # If the chain adds its own export's header, the file still parses.
    header = ";".join(AutoHrvatskaCrawler.COLUMNS)
    text = header + "\n" + load_fixture(NEW_FIXTURE)
    products = crawler.parse_file(text)
    assert len(products) == 312


def test_date_and_time_from_name():
    crawler = AutoHrvatskaCrawler()
    assert crawler.date_and_time_from_name(
        "23035642859_ZA_SVA_PRODAJNA_MJESTA_ROBA_19_20261207_060054.csv"
    ) == (datetime.date(2026, 12, 7), "060054")
    assert crawler.date_and_time_from_name(
        "23035642859_PRODAVAONICA_Bujanovo 6_51219_ČAVLE_71_ROBA_19_"
        "20261207_060003.csv"
    ) == (datetime.date(2026, 12, 7), "060003")
    assert crawler.date_and_time_from_name("aktualni.csv") is None


def test_make_store_used_vehicles():
    crawler = AutoHrvatskaCrawler()
    store = crawler.make_store("Cjenik rabljenih vozila", "ZA_SVA_PRODAJNA_MJESTA")
    assert store.chain == "auto_hrvatska"
    assert store.store_id == "sva_prodajna_mjesta"
    assert store.store_type == "webshop"


def test_make_store_rijeka():
    crawler = AutoHrvatskaCrawler()
    store = crawler.make_store(
        "Cjenik vozila i rezervnih dijelova Rijeka",
        "PRODAVAONICA_Bujanovo 6_51219_ČAVLE_71",
    )
    assert store.store_id == "cavle_71"
    assert store.city == "Rijeka"
    assert store.street_address == "Bujanovo 6"
    assert store.store_type == "poslovnica"


def test_index_picks_dated_files(crawler: AutoHrvatskaCrawler, monkeypatch):
    # get_index reads the published directory listings; serve copies.
    root_html = """
    <html><body>
      <a href="/CjeniciZaWeb/">[To Parent Directory]</a>
      <a href="/CjeniciZaWeb/Cjenik%20rabljenih%20vozila/">rabljena</a>
      <a href="/CjeniciZaWeb/Cjenik%20vozila%20i%20rezervnih%20dijelova%20Rijeka/">rijeka</a>
    </body></html>
    """
    used_html = """
    <html><body>
      <a href="/CjeniciZaWeb/Cjenik%20rabljenih%20vozila/23035642859_ZA_SVA_PRODAJNA_MJESTA_ROBA_18_20261206_070702.csv">old</a>
      <a href="/CjeniciZaWeb/Cjenik%20rabljenih%20vozila/23035642859_ZA_SVA_PRODAJNA_MJESTA_ROBA_19_20261207_060054.csv">new</a>
      <a href="/CjeniciZaWeb/Cjenik%20rabljenih%20vozila/23035642859_ZA_SVA_PRODAJNA_MJESTA_ROBA_20_20261207_090000.csv">newer-same-day</a>
    </body></html>
    """
    rijeka_html = """
    <html><body>
      <a href="/CjeniciZaWeb/Cjenik%20vozila%20i%20rezervnih%20dijelova%20Rijeka/23035642859_PRODAVAONICA_Bujanovo%206_51219_%C4%8CAVLE_71_ROBA_19_20261207_060003.csv">71</a>
      <a href="/CjeniciZaWeb/Cjenik%20vozila%20i%20rezervnih%20dijelova%20Rijeka/23035642859_PRODAVAONICA_Bujanovo%206_51219_%C4%8CAVLE_74_ROBA_19_20261207_060006.csv">74</a>
    </body></html>
    """
    # The directory links are percent-encoded; get_index fetches them as-is.
    pages = {
        crawler.INDEX_URL: root_html,
        "https://wc.autohrvatska.hr/CjeniciZaWeb/Cjenik%20rabljenih%20vozila/": used_html,
        "https://wc.autohrvatska.hr/CjeniciZaWeb/Cjenik%20vozila%20i%20rezervnih%20dijelova%20Rijeka/": rijeka_html,
    }
    monkeypatch.setattr(
        crawler, "fetch_text", lambda url, **kw: pages[url]
    )

    entries = crawler.get_index(datetime.date(2026, 12, 7))
    urls = [url for url, _store in entries]
    # One file per series; the latest export of the day wins.
    assert len(urls) == 3
    assert any(u.endswith("ROBA_20_20261207_090000.csv") for u in urls)
    assert not any(u.endswith("ROBA_18_20261206_070702.csv") for u in urls)
    assert any("CAVLE_71" in u.upper().replace("%C4%8A", "Č") for u in urls)

    stores = {store.store_id: store for _url, store in entries}
    assert set(stores) == {"sva_prodajna_mjesta", "cavle_71", "cavle_74"}

    with pytest.raises(ValueError, match="No price list found"):
        crawler.get_index(datetime.date(2026, 1, 1))

# --- Import proof on a scratch DB (never the live cjena DB) ---


def _su(sql: str, database: str) -> str:
    """Run SQL as the postgres superuser (same pattern as the sibling
    adapter lanes' scratch import proofs)."""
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


def test_import_into_scratch_db(tmp_path, monkeypatch, crawler: AutoHrvatskaCrawler):
    import importlib

    importer = importlib.import_module("service.db.import")

    from tests._db_provision import (
        deprovision,
        provision_scratch,
        require_local_postgres,
    )

    require_local_postgres()
    from service.db.psql import PostgresDatabase
    from crawler.store.output import ChainWriter, create_archive

    products = crawler.parse_file(load_fixture(NEW_FIXTURE))
    assert len(products) == 312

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

        # Build the archive the crawler would write for the file: one store.
        day = tmp_path / "2026-12-07"
        writer = ChainWriter(day / "auto_hrvatska")
        store = crawler.make_store(
            "Cjenik rabljenih vozila", "ZA_SVA_PRODAJNA_MJESTA"
        )
        store.items = products
        writer.add(store)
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
                        "(SELECT id FROM chains WHERE code = 'auto_hrvatska')"
                    )
                    n_fresh = await conn.fetchval(
                        "SELECT count(*) FROM cjena.fold_runs WHERE chain_id = "
                        "(SELECT id FROM chains WHERE code = 'auto_hrvatska')"
                    )
                return n_prices, n_stores, n_products, n_fresh
            finally:
                await db.close()

        n_prices, n_stores, n_products, n_fresh = asyncio.run(_go())

        # All 312 priced rows land; one store; distinct products.
        assert n_prices == 312
        assert n_stores == 1
        assert n_products == 312
        assert n_fresh == 1
    finally:
        deprovision(prov)
