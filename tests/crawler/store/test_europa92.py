"""Parser tests for the Europa 92 price-list adapter (issue #539).

The two roba fixtures are the COMPLETE, verbatim published files of two
stores of 2026-12-07 (12,422 and 22,636 rows), UTF-8 with BOM, ";"
delimited, CRLF — no trimming, so the artifact rows (0-priced loyalty
cards, gift bags, display mannequins) and the malformed tail rows the
chain publishes deep in the files are exercised by the tests. The usluga
fixture is the complete 8-row services file of the webshop store; it
documents why the adapter filters tip=roba (the file lacks the required
columns). See adapter-europa92-539-report.md for the measurements.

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

from crawler.store.europa92 import Europa92Crawler
from crawler.store.models import Store

# "import" is a keyword, so the module can't be imported with a statement
importer = importlib.import_module("service.db.import")

FIXTURES = Path(__file__).resolve().parents[2] / "fixtures" / "europa92"
EVIDENCE = Path(__file__).resolve().parents[3] / "evidence" / "adapter-europa92-539"

ROBA_7 = FIXTURES / "prod_7_roba_20261207.csv"
ROBA_22 = FIXTURES / "prod_22_roba_20261207.csv"
USLUGA_49 = FIXTURES / "prod_49_usluga_20261207.csv"
INDEX_EVIDENCE = EVIDENCE / "objavacjenika_europa92_20261208.html"

# The published file names of the stores behind the fixtures and the
# address-parsing cases, taken from the directory page fetched 2026-12-08
# (evidence file above).
FILE_7 = "38824657464_Prodavaonica_Zagreb_Trg_A._Starčevića_1_POSL4_ROBA_340_20261207_1100.csv"
FILE_22 = (
    "38824657464_Prodavaonica_Split_Put_brodarice_6_POSL15_ROBA_340_20261207_1100.csv"
)
FILE_8 = "38824657464_Prodavaonica_Sveti_Križ_Začretje__8_ROBA_340_20261207_1100.csv"
FILE_49 = "38824657464_Prodavaonica_Odra__49_ROBA_340_20261207_1100.csv"


def load_fixture(path: Path) -> str:
    # The published files are UTF-8 with BOM, ";"-delimited, CRLF.
    return path.read_text(encoding="utf-8-sig")


@pytest.fixture(scope="module")
def crawler() -> Europa92Crawler:
    return Europa92Crawler()


@pytest.fixture(scope="module")
def products_7(crawler: Europa92Crawler):
    return crawler.parse_csv(load_fixture(ROBA_7), delimiter=";")


@pytest.fixture(scope="module")
def products_22(crawler: Europa92Crawler):
    return crawler.parse_csv(load_fixture(ROBA_22), delimiter=";")


def _check_products(products, n_products: int, n_without_anchor: int):
    assert len(products) == n_products
    without_anchor = 0
    for product in products:
        assert product.product
        assert product.product_id
        # Every kept row has a positive price; the unit price is published
        # empty on every measured row, so the base fallback applies.
        assert product.price is not None and product.price > 0
        assert product.unit_price is not None and product.unit_price > 0
        # Rows without a published barcode get the chain-ID fallback.
        assert product.barcode
        # No column states the anchor date (issue #507/#509 mapping).
        assert product.anchor_price_date is None
        # The file publishes no availability column: absence must not be
        # read as "unavailable" (NN 101/2026, issue #509).
        assert product.available is None
        # "Prilika" is empty on every measured row, so no sale rows.
        assert product.special_price is None
        assert product.special_sale_type is None
        if product.anchor_price is None:
            without_anchor += 1
    assert without_anchor == n_without_anchor


def test_parse_roba_fixture_7(crawler: Europa92Crawler, products_7):
    # Measured 2026-12-08: the 12,422-row file drops 5 artifact rows
    # (keep_row) and keeps every remaining row, all with an anchor price.
    _check_products(products_7, 12417, 0)


def test_parse_roba_fixture_22(crawler: Europa92Crawler, products_22):
    # Measured 2026-12-08: the 22,636-row file drops 7 artifact rows and
    # 2 malformed tail rows; its one remaining malformed row (9 columns,
    # last two missing) parses without an anchor price.
    _check_products(products_22, 22626, 1)


def test_known_row_values(crawler: Europa92Crawler, products_7):
    """Exact values of the first row of the real prod=7 file."""
    first = products_7[0]
    assert first.product == "Majica logo kr lager"
    assert first.product_id == "1005454 7184-L"
    assert first.brand == "Mustang"
    assert first.unit == "kom"
    assert first.price == Decimal("11.98")
    # Unit price published empty -> base fallback to the price.
    assert first.unit_price == Decimal("11.98")
    # Anchor equals the price on this non-sale row.
    assert first.anchor_price == Decimal("11.98")
    assert first.barcode == "4062839464398"


def test_keep_row(crawler: Europa92Crawler):
    # 0-priced artifacts: loyalty cards, gift bags, display mannequins.
    assert crawler.keep_row({"Cijena": "0,00"}) is False
    # Malformed rows with an empty price column.
    assert crawler.keep_row({"Naziv": "", "Sifra": "8720245507264"}) is False
    assert crawler.keep_row({"Naziv": "", "Sifra": "9,99"}) is False
    # Regular rows.
    assert crawler.keep_row({"Cijena": "11,98"}) is True
    # A 0 price WITH a unit price is salvaged by the base fallback.
    assert crawler.keep_row({"Cijena": "0,00", "CijenaJediniceMjere": "5,00"}) is True
    # An empty price with a unit price is kept too.
    assert crawler.keep_row({"Cijena": "", "CijenaJediniceMjere": "5,00"}) is True


def test_malformed_tail_row_kept_without_anchor(crawler: Europa92Crawler, products_22):
    # The 22,636-row file ends with 3 malformed rows (measured 2026-12-08):
    # two 2-column rows with an empty Naziv, dropped by keep_row, and one
    # 9-column row missing the last two columns, which parses with no
    # anchor price and no EAN.
    without_anchor = [p for p in products_22 if p.anchor_price is None]
    assert len(without_anchor) == 1
    row = without_anchor[0]
    assert row.product == "Čarape"
    assert row.product_id == "V37157 1010-L"
    assert row.price == Decimal("9.99")
    # The Barkod column is present; the missing EANBarkod does not matter.
    assert row.barcode == "8720245507264"


def test_usluga_file_is_not_a_roba_list(crawler: Europa92Crawler):
    # The services twin has 4 columns (Naziv;Cijena;Prilika;BaznaCijena);
    # without Sifra it fails the required-column check, which is why the
    # adapter filters tip=roba.
    with pytest.raises(ValueError, match="Sifra"):
        crawler.parse_csv(load_fixture(USLUGA_49), delimiter=";")


def test_missing_required_column_abandons_file(crawler: Europa92Crawler):
    # A file without the anchor price column is a breaking format change.
    text = load_fixture(ROBA_7)
    header, *rows = text.splitlines()
    columns = header.split(";")
    kept = [c for c in columns if c != "BaznaCijena"]
    broken = ";".join(kept) + "\n" + "\n".join(rows)

    with pytest.raises(ValueError, match="BaznaCijena"):
        crawler.parse_csv(broken, delimiter=";")


def test_index_lists_files_for_the_date(crawler: Europa92Crawler, monkeypatch):
    # The real directory page fetched 2026-12-08 (evidence file);
    # get_store_files is fed it without network.
    content = INDEX_EVIDENCE.read_text(encoding="utf-8")
    monkeypatch.setattr(crawler, "fetch_text", lambda url, **kw: content)

    files = crawler.get_store_files(date(2026, 12, 7))
    # The page lists 80 rows for the newest date (40 stores x 2 tips);
    # only the 40 roba rows become files.
    assert len(files) == 40
    url, name, filename = files["7"]
    assert (
        url
        == "https://objavacjenika.biz/Europa92/cjenik.csv?prod=7&datum=2026-12-07&tip=roba"
    )
    assert name == "Importanne"
    assert filename == FILE_7
    assert files["22"][1] == "Split Joker"

    with pytest.raises(ValueError, match="No Europa 92 price list"):
        crawler.get_store_files(date(2026, 1, 1))


def test_index_truncated_oldest_date(crawler: Europa92Crawler, monkeypatch, caplog):
    # The page caps its listing at 1000 rows ("Prikazano prvih 1000
    # cjenika; ima ih još"), so the oldest date on it is partial:
    # 2026-11-25 listed 20 of the 40 stores on 2026-12-08.
    content = INDEX_EVIDENCE.read_text(encoding="utf-8")
    monkeypatch.setattr(crawler, "fetch_text", lambda url, **kw: content)

    files = crawler.get_store_files(date(2026, 11, 25))
    assert len(files) == 20
    assert "truncated" in caplog.text


@pytest.mark.parametrize(
    "filename, city, street",
    [
        # City first, street number last.
        (FILE_7, "Zagreb", "Trg A. Starčevića 1"),
        (FILE_22, "Split", "Put brodarice 6"),
        # Multi-word city, no street token (empty token before the code).
        (FILE_8, "Sveti Križ Začretje", ""),
        # Unmapped city: normalize_city's title-case fallback keeps it.
        (FILE_49, "Odra", ""),
    ],
)
def test_parse_address(crawler: Europa92Crawler, filename, city, street):
    assert crawler.parse_address(filename) == (city, street)


def test_parse_address_unexpected_format(crawler: Europa92Crawler):
    # A format change must not mislabel the store: empty details, warning.
    assert crawler.parse_address("weird_name.csv") == ("", "")


def test_build_store(crawler: Europa92Crawler):
    store = crawler.build_store("7", "Importanne", FILE_7)
    assert store == Store(
        chain="europa92",
        store_id="7",
        name="Importanne",
        store_type="store",
        city="Zagreb",
        street_address="Trg A. Starčevića 1",
        zipcode="",
    )

    webshop = crawler.build_store("49", "Webshop", FILE_49)
    assert webshop.store_type == "webshop"
    assert webshop.city == "Odra"
    assert webshop.street_address == ""


def test_sale_flag_sets_special_price(crawler: Europa92Crawler):
    # "Prilika" is empty on every measured row, but when the chain sets it
    # the published price must be mirrored into special_price so the
    # fake-sale check (#507) reads the flag (Emmezeta pattern).
    header = (
        "Naziv;Sifra;Marka;NetoKolicina;JM;Cijena;Prilika;"
        "CijenaJediniceMjere;Barkod;EANBarkod;BaznaCijena"
    )
    sale_row = "Test majica;T-1;;;kom;5,00;DA;;1234567890123;1234567890123;7,00"
    products = crawler.parse_csv("\n".join([header, sale_row]), delimiter=";")
    assert len(products) == 1
    assert products[0].price == Decimal("5.00")
    assert products[0].special_price == Decimal("5.00")
    assert products[0].anchor_price == Decimal("7.00")

    # Empty flag -> no special price, regular row.
    regular_row = "Test majica;T-2;;;kom;5,00;;;1234567890123;1234567890123;7,00"
    products = crawler.parse_csv("\n".join([header, regular_row]), delimiter=";")
    assert len(products) == 1
    assert products[0].special_price is None
    assert products[0].anchor_price == Decimal("7.00")


# --- Import proof on a scratch DB (never the live cjena DB) ---


def _su(sql: str, database: str) -> str:
    """Run SQL as the postgres superuser (same pattern as the sibling
    adapter lanes' scratch import proofs, e.g. test_bauhaus.py)."""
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
    tmp_path, crawler, products_7, products_22, monkeypatch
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

        # Build the archive the crawler would write for the two fixture
        # stores, with the store details parsed from their file names.
        day = tmp_path / "2026-12-07"
        writer = ChainWriter(day / "europa92")
        store7 = crawler.build_store("7", "Importanne", FILE_7)
        store7.items = products_7
        store22 = crawler.build_store("22", "Split Joker", FILE_22)
        store22.items = products_22
        writer.add(store7)
        writer.add(store22)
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
                        "(SELECT id FROM chains WHERE code = 'europa92')"
                    )
                    n_fresh = await conn.fetchval(
                        "SELECT count(*) FROM cjena.fold_runs WHERE chain_id = "
                        "(SELECT id FROM chains WHERE code = 'europa92')"
                    )
                    # The anchor price and the city made it into the DB.
                    n_anchor = await conn.fetchval(
                        "SELECT count(*) FROM prices WHERE anchor_price IS NOT NULL"
                    )
                    n_city = await conn.fetchval(
                        "SELECT count(*) FROM stores WHERE city != ''"
                    )
                return n_prices, n_stores, n_products, n_fresh, n_anchor, n_city
            finally:
                await db.close()

        result = asyncio.run(_go())
        n_prices, n_stores, n_products, n_fresh, n_anchor, n_city = result

        # Measured 2026-12-08 on the full files: 12,417 + 22,626 kept
        # price rows are declared in prices.csv. The chain publishes
        # duplicate product codes within each file (610 extra rows in
        # prod=7, 2,000 in prod=22, same price and anchor, different
        # barcodes); the importer keys prices by the global product, so
        # the UNIQUE(chain_product_id, store_id, price_date) constraint
        # keeps one row per code — 11,807 + 20,626 = 32,433 prices.
        # products.csv dedupes by product ID across stores: 23,262.
        # Every inserted price carries an anchor: the one parsed row
        # without one (V37157 1010-L, no BaznaCijena) shares its barcode
        # with V37157 0983-L, which has one, and wins the constraint.
        assert n_prices == 32433
        assert n_stores == 2
        assert n_products == 23262
        assert n_fresh == 1
        assert n_anchor == 32433
        # Both stores carry a city parsed from their file names.
        assert n_city == 2
    finally:
        deprovision(prov)
