"""Parser tests for the Intersport price-list adapter (issue #543).

Both fixtures are real leading excerpts (header + 300 rows) of the published
2026-12-07 files: one webshop file (WEBTRGOVINA) and one store file
(PRODAVAONICA), downloaded ungated from
https://www.intersport.hr/media/pricelist/hr_hr/2026-12-07/. The published
files are UTF-8 with BOM, semicolon-separated, 10 columns (NN 101/2026
schema). See adapter-intersport-report.md for the full measurements.
"""

import asyncio
import datetime
from pathlib import Path

import pytest

from crawler.store.intersport import IntersportCrawler
from crawler.store.models import Product

FIXTURES = Path(__file__).resolve().parents[2] / "fixtures" / "intersport"

WEB_FIXTURE = FIXTURES / "intersport_web_20261207_leading.csv"
STORE_FIXTURE = FIXTURES / "intersport_store_20261207_leading.csv"


def load_fixture(path: Path) -> str:
    # The published files are UTF-8 with BOM, semicolon-separated.
    return path.read_text(encoding="utf-8-sig")


@pytest.fixture(scope="module")
def crawler() -> IntersportCrawler:
    return IntersportCrawler()


@pytest.fixture(scope="module")
def web_products(crawler: IntersportCrawler) -> list[Product]:
    return crawler.parse_csv(load_fixture(WEB_FIXTURE), delimiter=";")


@pytest.fixture(scope="module")
def store_products(crawler: IntersportCrawler) -> list[Product]:
    return crawler.parse_csv(load_fixture(STORE_FIXTURE), delimiter=";")


def test_chain_and_base_url():
    assert IntersportCrawler.CHAIN == "intersport"
    assert (
        IntersportCrawler.BASE_URL == "https://www.intersport.hr/media/pricelist/hr_hr"
    )


def test_category_is_sport():
    from service.chain_categories import get_chain_category

    assert get_chain_category("intersport") == "sport"


@pytest.mark.parametrize("fixture", [WEB_FIXTURE, STORE_FIXTURE], ids=["web", "store"])
def test_parse_fixture(crawler: IntersportCrawler, fixture: Path):
    products = crawler.parse_csv(load_fixture(fixture), delimiter=";")
    assert len(products) == 300
    for product in products:
        assert product.product
        assert product.product_id
        # The chain publishes name, code, brand, unit, price and barcode on
        # every row (measured on the full files).
        assert product.brand
        assert product.unit == "KOM"
        assert product.price is not None and product.price > 0
        assert product.barcode
        # Every row publishes an anchor price except a handful (measured:
        # 10/44,844 webshop, 2/46,028 store); the excerpts contain none of
        # those, so every excerpt row has one.
        assert product.anchor_price is not None and product.anchor_price > 0
        # The chain publishes no anchor date and no category; they must stay
        # empty rather than be invented.
        assert product.anchor_price_date is None
        assert product.category == ""
        assert product.quantity == ""


def test_price_and_unit_price(crawler: IntersportCrawler, web_products: list[Product]):
    # "CIJENA ZA JEDINICU MJERE" is empty on nearly every row (measured:
    # 44,827/44,844 webshop); the base class falls back to the price, so
    # unit_price must never be None. Where the column IS published (9 rows
    # in this excerpt) the published value wins, even when it differs from
    # the price (2 rows measured: a pack price above the per-item price).
    import csv
    import io

    raw = list(csv.DictReader(io.StringIO(load_fixture(WEB_FIXTURE)), delimiter=";"))
    assert len(raw) == len(web_products)
    for row, product in zip(raw, web_products):
        assert product.unit_price is not None
        published = row["CIJENA ZA JEDINICU MJERE"].strip()
        if published:
            assert product.unit_price == crawler.parse_price(published)
        else:
            assert product.unit_price == product.price


def test_barcode(web_products: list[Product], store_products: list[Product]):
    # BARKOD is published on every row (0 empty in both full files); the
    # values are plain EAN digits, never the synthetic "chain:code" form.
    for product in web_products + store_products:
        assert product.barcode.isdigit()
        assert not product.barcode.startswith("intersport:")


def test_sale_rows(web_products: list[Product], store_products: list[Product]):
    # A row is on sale exactly when NAZIV POSEBNOG OBLIKA is non-empty
    # ("Akcija" in every sale row measured); on sale rows the published price
    # is the sale price and is strictly lower than the anchor (measured:
    # 21,445 webshop + 21,940 store sale rows, zero exceptions).
    for products in (web_products, store_products):
        sale = [p for p in products if p.special_sale_type]
        assert sale, "the excerpt must contain sale rows"
        for product in sale:
            assert product.special_sale_type == "Akcija"
            assert product.special_price == product.price
            assert product.anchor_price is not None
            assert product.price < product.anchor_price
        nonsale = [p for p in products if not p.special_sale_type]
        assert nonsale
        for product in nonsale:
            assert product.special_price is None


def test_availability(store_products: list[Product]):
    # DOSTUPNOST is dostupno/nedostupno; the store excerpt contains both
    # values (measured: 229 nedostupno / 71 dostupno in the leading 300).
    assert any(p.available is True for p in store_products)
    assert any(p.available is False for p in store_products)
    assert all(p.available is not None for p in store_products)


def test_availability_absent_column_is_none(crawler: IntersportCrawler):
    # NN 101/2026 columns may be dropped (issue #543: never invent a field
    # the file lacks). Removing DOSTUPNOST must yield available=None, not
    # False, and must not abandon the file.
    text = load_fixture(WEB_FIXTURE)
    lines = text.splitlines()
    header = lines[0].split(";")
    idx = header.index("DOSTUPNOST")
    trimmed = []
    for i, line in enumerate(lines):
        cols = line.split(";")
        del cols[idx]
        trimmed.append(";".join(cols))
    products = crawler.parse_csv("\n".join(trimmed), delimiter=";")
    assert len(products) == 300
    assert all(p.available is None for p in products)


def test_missing_required_column_abandons_file(crawler: IntersportCrawler):
    # Losing BARKOD is a breaking format change: the file is abandoned.
    text = load_fixture(WEB_FIXTURE)
    lines = text.splitlines()
    header = lines[0].split(";")
    idx = header.index("BARKOD")
    trimmed = []
    for line in lines:
        cols = line.split(";")
        del cols[idx]
        trimmed.append(";".join(cols))
    with pytest.raises(ValueError, match="Missing required column"):
        crawler.parse_csv("\n".join(trimmed), delimiter=";")


def test_get_index_filters_by_date(crawler: IntersportCrawler):
    # The fetchPriceLists API returns ~31 days and ignores date filters;
    # get_index must filter client-side and return only that date's files.
    # Live-network test: skip (visibly) if the API is unreachable so a
    # transient outage doesn't turn CI red.
    import httpx

    from crawler.store.base import CrawlerBlocked

    try:
        # attempts=2: keep the test fast when the API is challenged (the
        # adapter's own retry ladder is exercised in production, not here).
        entries = crawler.post_json(crawler.API_URL, {}, attempts=2)
    except (httpx.HTTPError, CrawlerBlocked, ValueError) as err:
        pytest.skip(f"fetchPriceLists API unreachable or challenged: {err}")

    # Pick the most recent date the API actually publishes, so the test does
    # not rot as days pass.
    dates = []
    for entry in entries:
        d = entry.get("date") or {}
        try:
            dates.append(datetime.date(d["year"], d["month"], d["day"]))
        except (KeyError, TypeError, ValueError):
            continue
    assert dates, "the API returned no dated entries"
    target = max(dates)

    files = crawler.get_index(target)
    assert files
    prefix = f"https://www.intersport.hr/media/pricelist/hr_hr/{target.isoformat()}/"
    for file_info in files:
        assert file_info["url"].startswith(prefix)
        assert file_info["fileName"].endswith(".csv")


def test_build_store_webshop(crawler: IntersportCrawler):
    store = crawler.build_store(
        {
            "fileName": "WEBTRGOVINA_11421_WEB_X_10020_ZAGREB_3183_07122026_0640.csv",
            "label": [],
            "isWebshop": True,
        }
    )
    assert store.chain == "intersport"
    assert store.store_type == "webshop"
    assert store.store_id == "11421"


def test_build_store_physical(crawler: IntersportCrawler):
    store = crawler.build_store(
        {
            "fileName": "PRODAVAONICA_11373_ZAGREB_4_ARENA_VICE_VUKOVA_6_10000_ZAGREB_3179_07122026_0637.csv",
            "label": ["INTERSPORT ARENA ZAGREB, Vice Vukova 6, 10000 Zagreb"],
            "isWebshop": False,
        }
    )
    assert store.chain == "intersport"
    assert store.store_type == "store"
    assert store.store_id == "11373"
    assert store.name == "INTERSPORT ARENA ZAGREB"
    assert store.street_address == "Vice Vukova 6"
    assert store.zipcode == "10000"
    assert store.city == "Zagreb"


# --- Scratch-DB import proof (issue #193 pattern; never the live cjena DB) ---


def test_scratch_db_import_proof(web_products: list[Product]):
    """Proof the parsed products import into a scratch database: chain row,
    chain_products rows with the category from service.chain_categories."""
    import subprocess

    from service.chain_categories import get_chain_category
    from service.db.models import Chain, ChainProduct
    from service.db.psql import PostgresDatabase
    from tests._db_provision import (
        deprovision,
        local_postgres_available,
        provision_scratch,
    )

    if not local_postgres_available():
        pytest.skip(
            "no local postgres reachable via sudo "
            "(set CJENA_REQUIRE_DB=1 to fail closed)"
        )

    provision = provision_scratch(with_schema=True)

    # The private role gets CREATE on schema public but the schema tables were
    # created by the postgres superuser, so grant it DML on them (scratch DB
    # only; the live cjena DB is never touched).
    grant = subprocess.run(
        [
            "sudo",
            "-n",
            "-u",
            "postgres",
            "psql",
            "-d",
            provision.database,
            "-tAc",
            f"GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES "
            f"IN SCHEMA public TO {provision.role}; "
            f"GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO {provision.role}",
        ],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert grant.returncode == 0, f"grant failed: {grant.stderr.strip()}"

    db = PostgresDatabase(provision.dsn, min_size=2, max_size=4)

    async def scenario():
        await db.connect()
        pool = db.pool
        assert pool is not None  # connect() created the asyncpg pool
        try:
            chain_id = await db.add_chain(Chain(code="intersport"))
            # The chains.category column carries the service value.
            category = get_chain_category("intersport")
            assert category == "sport"
            await pool.execute(
                "UPDATE chains SET category = $1 WHERE id = $2",
                category,
                chain_id,
            )
            rows = []
            for product in web_products[:50]:
                product_id = await db.add_ean(product.barcode)
                rows.append(
                    ChainProduct(
                        chain_id=chain_id,
                        product_id=product_id,
                        code=product.product_id,
                        name=product.product,
                        brand=product.brand,
                        category=category,
                        unit=product.unit,
                        quantity=None,
                    )
                )
            n = await db.add_many_chain_products(rows)
            assert n == len(rows)

            stored = await pool.fetch(
                "SELECT count(*) AS n FROM chain_products WHERE chain_id = $1",
                chain_id,
            )
            assert stored[0]["n"] == len(rows)
            eans = await pool.fetch(
                "SELECT count(DISTINCT p.ean) AS n FROM chain_products cp "
                "JOIN products p ON p.id = cp.product_id WHERE cp.chain_id = $1",
                chain_id,
            )
            assert eans[0]["n"] == len(rows)
        finally:
            await db.close()

    try:
        asyncio.run(scenario())
    finally:
        deprovision(provision)
