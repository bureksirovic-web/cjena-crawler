"""
Parser tests for the Baby Center adapter (issue #537).

Both fixtures are the complete real per-store files downloaded on 2026-12-08
from https://www.babycenter.hr/cjenici (the BU01 Varaždin and HR01 Zagreb
Jankomir 2026-12-07 lists, 7270 and 12744 rows). They preserve the source
encoding (UTF-8, no BOM), delimiter (";"), RFC-4180 quoting, CRLF line
endings and the embedded newlines inside some quoted product names.

The import proof at the bottom uses the scratch-DB pattern
tests/_db_provision.py: a unique role and database, the real importer, and
row counts read back. NEVER the live cjena DB.
"""

import asyncio
import importlib
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest

from crawler.store.babycenter import BabyCenterCrawler
from crawler.store.models import Store

# "import" is a keyword, so the module can't be imported with a statement
importer = importlib.import_module("service.db.import")

FIXTURES = Path(__file__).resolve().parents[2] / "fixtures" / "babycenter"
FIXTURE_BU01 = FIXTURES / "bu01_20261207.csv"
FIXTURE_HR01 = FIXTURES / "hr01_20261207.csv"

# Measured row counts of the complete files, as parsed by the csv module
# (multi-line quoted names count once).
ROW_COUNTS = {FIXTURE_BU01: 7270, FIXTURE_HR01: 12744}


def load_fixture(path: Path) -> str:
    # The published files are UTF-8 without BOM, semicolon-separated, CRLF.
    return path.read_text(encoding="utf-8")


@pytest.fixture(scope="module")
def crawler() -> BabyCenterCrawler:
    return BabyCenterCrawler()


@pytest.fixture(scope="module")
def bu01_products(crawler: BabyCenterCrawler):
    return crawler.parse_csv(load_fixture(FIXTURE_BU01), delimiter=";")


@pytest.fixture(scope="module")
def hr01_products(crawler: BabyCenterCrawler):
    return crawler.parse_csv(load_fixture(FIXTURE_HR01), delimiter=";")


@pytest.mark.parametrize("fixture", [FIXTURE_BU01, FIXTURE_HR01])
def test_every_row_parses(crawler: BabyCenterCrawler, fixture: Path):
    """No row of the complete file is dropped."""
    products = crawler.parse_csv(load_fixture(fixture), delimiter=";")
    assert len(products) == ROW_COUNTS[fixture]
    for product in products:
        assert product.product_id
        assert product.product


@pytest.mark.parametrize("fixture", [FIXTURE_BU01, FIXTURE_HR01])
def test_price_is_parsed_as_decimal(fixture: Path, crawler: BabyCenterCrawler):
    products = crawler.parse_csv(load_fixture(fixture), delimiter=";")
    assert isinstance(products[0].price, Decimal)


def test_known_row_bu01(bu01_products):
    """The first row of the BU01 file, with every published field."""
    p = next(p for p in bu01_products if p.product_id == "1200685")
    assert p.product == "PINKY PROMISE kruna iznenađenja"
    assert p.brand == "Pinky Promise"
    assert p.price == Decimal("2.24")
    assert p.anchor_price == Decimal("4.49")
    assert p.anchor_price_date is None  # the header states no date
    assert p.barcode == "3831023832104"
    assert p.quantity == ""
    assert p.unit == ""
    assert p.category == ""
    # DA row: the published price is the sale price
    assert p.special_price == Decimal("2.24")
    assert p.available is None  # the chain publishes no availability


def test_known_row_with_quantity(bu01_products):
    """A loose-weight row: quantity, unit and unit price are published."""
    p = next(p for p in bu01_products if p.product_id == "80972")
    assert p.product == "KINDER čokolada 100g"
    assert p.quantity == "0,1"
    assert p.unit == "kg"
    assert p.price == Decimal("1.89")
    assert p.unit_price == Decimal("18.90")
    assert p.special_price is None  # NE row


def test_multiline_quoted_name(bu01_products):
    """A quoted name containing a newline parses as one product.

    The shared parser splits the text into lines before csv reassembles the
    quoted field, so the embedded newline is dropped; the words stay joined
    without a separator. One row of the BU01 file has such a name.
    """
    p = next(p for p in bu01_products if p.product_id == "1341171")
    assert p.product == "DREAMEEZ Dreameez Winter Fantasy lutka4 sorto 81102"


@pytest.mark.parametrize("fixture", [FIXTURE_BU01, FIXTURE_HR01])
def test_on_sale_rows_get_special_price(crawler: BabyCenterCrawler, fixture: Path):
    """POSEBNI_OBLIK_PRODAJE=DA rows carry special_price == price."""
    products = crawler.parse_csv(load_fixture(fixture), delimiter=";")
    sale = [p for p in products if p.special_price is not None]
    assert sale, "expected at least one on-sale row"
    for p in sale:
        assert p.special_price == p.price


@pytest.mark.parametrize("fixture", [FIXTURE_BU01, FIXTURE_HR01])
def test_not_on_sale_rows_have_no_special_price(
    crawler: BabyCenterCrawler, fixture: Path
):
    products = crawler.parse_csv(load_fixture(fixture), delimiter=";")
    regular = [p for p in products if p.special_price is None]
    assert regular
    for p in regular:
        assert p.price is not None


@pytest.mark.parametrize("fixture", [FIXTURE_BU01, FIXTURE_HR01])
def test_barcode_never_synthetic_in_real_files(
    crawler: BabyCenterCrawler, fixture: Path
):
    """BARKOD and EAN_BARKOD are populated in every row of both files."""
    products = crawler.parse_csv(load_fixture(fixture), delimiter=";")
    assert not any(p.barcode.startswith("babycenter:") for p in products)


def test_synthetic_barcode_when_both_empty(crawler: BabyCenterCrawler):
    """A row with neither barcode column falls back to <chain>:<product_id>."""
    row = "Test Proizvod;999;TESTBRAND;;kom;10.00;NE;;;;"
    products = crawler.parse_csv(
        "NAZIV;SIFRA;MARKA;NETO_KOLICINA;JEDINICA_MJERE;MALOPRODAJNA_CIJENA;"
        "POSEBNI_OBLIK_PRODAJE;CIJENA_ZA_JEDINICU;BARKOD;EAN_BARKOD;"
        "BAZNA_CIJENA\n" + row + "\n",
        delimiter=";",
    )
    assert products[0].barcode == "babycenter:999"


def test_missing_required_column_abandons_file(crawler: BabyCenterCrawler):
    """Losing BAZNA_CIJENA entirely is a breaking format change."""
    text = load_fixture(FIXTURE_BU01)
    lines = text.splitlines()
    header = lines[0].split(";")
    assert "BAZNA_CIJENA" in header
    idx = header.index("BAZNA_CIJENA")
    trimmed = [
        ";".join(f.split(";")[:idx] + f.split(";")[idx + 1 :]) for f in lines[:50]
    ]
    with pytest.raises(ValueError, match="Missing required column"):
        crawler.parse_csv("\n".join(trimmed) + "\n", delimiter=";")


def test_index_picks_dated_files(crawler: BabyCenterCrawler, monkeypatch):
    """get_index reads the published index page structure.

    The markup mirrors the real page: one <li> per store inside
    ul.bc-seznam, the store code in .bc-kod, the store type in the .bc-meta
    line, and the CSV in the href of a.bc-preuzmi. The hrefs are the real
    ones measured on 2026-12-08, one for each of the two dates below.
    """
    url_bu01 = (
        "https://cdn.babycenter.si/info/bu01/"
        "97350708482_prodavaonica_optujska171varazdin_bu01_roba_341_"
        "20261207_0730.csv"
    )
    url_hrnet = (
        "https://cdn.babycenter.si/info/hrnet/"
        "97350708482_internet_zapresicka2jablanoveczapresic_hrnet_roba_341_"
        "20261206_0732.csv"
    )
    html = f"""
    <html><body>
      <div class="bilumina-cjenici"><div class="bc-mreza">
        <section class="bc-vsebina"><ul class="bc-seznam">
          <li>
            <span class="bc-mjesto">OPTUJSKA171VARAZDIN</span>
            <span class="bc-meta"><span class="bc-kod">BU01</span>
              Prodavaonica &#183; objavljeno u 07:30</span>
            <a class="bc-preuzmi" href="{url_bu01}" download
              title="97350708482_prodavaonica"></a>
          </li>
          <li>
            <span class="bc-mjesto">ZAPRESICKA2JABLANOVECZAPRESIC</span>
            <span class="bc-meta"><span class="bc-kod">HRNET</span>
              Internetska trgovina &#183; objavljeno u 07:32</span>
            <a class="bc-preuzmi" href="{url_hrnet}" download
              title="97350708482_internet"></a>
          </li>
        </ul></section>
      </div></div>
    </body></html>
    """
    monkeypatch.setattr(crawler, "fetch_text", lambda url, **kw: html)

    entries = crawler.get_index(date(2026, 12, 7))
    assert entries == [
        (
            "BU01",
            "store",
            "https://cdn.babycenter.si/info/bu01/"
            "97350708482_prodavaonica_optujska171varazdin_bu01_roba_341_"
            "20261207_0730.csv",
        )
    ]

    entries = crawler.get_index(date(2026, 12, 6))
    assert entries == [
        (
            "HRNET",
            "webshop",
            "https://cdn.babycenter.si/info/hrnet/"
            "97350708482_internet_zapresicka2jablanoveczapresic_hrnet_roba_"
            "341_20261206_0732.csv",
        )
    ]

    with pytest.raises(ValueError, match="No Baby Center price list"):
        crawler.get_index(date(2026, 1, 1))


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


def test_import_into_scratch_db(tmp_path, bu01_products, hr01_products, monkeypatch):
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

        day = tmp_path / "2026-12-07"
        writer = ChainWriter(day / "babycenter")
        for store_id, items in (
            ("BU01", bu01_products),
            ("HR01", hr01_products),
        ):
            writer.add(
                Store(
                    chain="babycenter",
                    store_id=store_id,
                    name=f"Baby Center {store_id}",
                    store_type="store",
                    city="",
                    street_address="",
                    zipcode="",
                    items=items,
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
                        "(SELECT id FROM chains WHERE code = 'babycenter')"
                    )
                    n_fresh = await conn.fetchval(
                        "SELECT count(*) FROM cjena.fold_runs WHERE chain_id = "
                        "(SELECT id FROM chains WHERE code = 'babycenter')"
                    )
                return n_prices, n_stores, n_products, n_fresh
            finally:
                await db.close()

        n_prices, n_stores, n_products, n_fresh = asyncio.run(_go())

        # Every row of both files lands; no row is lost on the way in.
        assert n_prices == ROW_COUNTS[FIXTURE_BU01] + ROW_COUNTS[FIXTURE_HR01]
        assert n_stores == 2
        # chain_products is distinct per chain: the two files share 4328
        # product IDs, so the union is smaller than the sum of the rows.
        assert n_products == 15686
        assert n_fresh == 1
    finally:
        deprovision(prov)
