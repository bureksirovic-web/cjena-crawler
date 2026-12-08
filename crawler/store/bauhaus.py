import datetime
import logging
from csv import DictReader
from urllib.parse import urljoin

from bs4 import BeautifulSoup

from crawler.store.models import Store

from .base import BaseCrawler

logger = logging.getLogger(__name__)


class BauhausCrawler(BaseCrawler):
    """
    Crawler for BAUHAUS Hrvatska price lists (issue #541).

    The website www.bauhaus.hr sits behind a WAF that answers 403 to
    non-browser clients, but the price lists themselves are published in a
    public Google Cloud Storage bucket that is not gated at all (measured
    2026-12-07/08: plain curl with no special headers gets HTTP 200):
    https://storage.googleapis.com/retail-prices_www_bauhaus_hr/.

    The bucket root carries an "index.html" directory listing with one
    section per day ("day-YYYY-MM-DD"), each linking the per-store CSVs of
    that day, e.g. "2026-12-07/951_Zagreb-Jankomir_2026-12-07.csv", plus an
    "Online_" file for the webshop. Roughly the last 20 days are kept.

    Each CSV is UTF-8 with BOM, comma-separated, CRLF line endings, and has
    13 columns (measured on the full 2026-12-07 files):
    Product name, Product ID, Brand, Unit of measure, Retail selling price,
    Currency, Base price, Base unit, Reference (anchor) price,
    Barcode (GTIN/EAN), Retail location (shop id), Retail location (shop
    name), Publication date.

    "Retail selling price" is the price; "Base price" is the price per
    "Base unit" (unit price). "Reference (anchor) price" is the anchor price
    under NN 101/2026; no anchor date is stated anywhere in the file, so
    ANCHOR_PRICE_DATE stays None. There is NO sale/promotion column and NO
    availability column, so those are left unset rather than invented:
    available is None, special_price and special_sale_type are None.

    The "Retail location (shop id)" and "Retail location (shop name)"
    columns identify the store the rows belong to ("Online" in the webshop
    file); they build the Store, they are not product fields. The "Currency"
    column is always "EUR" and carries no extra information.

    Rows without a Product name are bundle placeholders ("Set-..." product
    IDs, 6 per store file measured) and are skipped: an unnamed row cannot
    be shown as a product.
    """

    CHAIN = "bauhaus"
    BASE_URL = "https://storage.googleapis.com/retail-prices_www_bauhaus_hr"
    INDEX_URL = f"{BASE_URL}/index.html"

    # The bucket is ungated, so no browser user agent is needed (unlike the
    # bauhaus.hr site itself). Files are ~8 MB each; be patient and polite.
    TIMEOUT = 120.0
    REQUEST_DELAY = 1.0

    PRICE_MAP = {
        "price": ("Retail selling price", False),
        "unit_price": ("Base price", False),
        "anchor_price": ("Reference (anchor) price", False),
    }

    FIELD_MAP = {
        "product": ("Product name", True),
        "product_id": ("Product ID", True),
        "brand": ("Brand", False),
        "unit": ("Unit of measure", False),
        "barcode": ("Barcode (GTIN/EAN)", False),
        # Not published by Bauhaus.
        "category": ("", False),
        "quantity": ("", False),
    }

    # No availability column is published (measured 2026-12-08); available
    # stays None instead of being read as "unavailable".
    BOOL_MAP: dict = {}

    REQUIRED_COLUMNS = [
        "Product name",
        "Product ID",
        "Unit of measure",
        "Retail selling price",
        ("Barcode (GTIN/EAN)",),
        "Reference (anchor) price",
        "Retail location (shop id)",
        "Retail location (shop name)",
    ]

    # Not required by NN 101/2026, or empty/variable in the measured files.
    OPTIONAL_COLUMNS = [
        "Brand",
        "Base price",
        "Base unit",
        "Currency",
        "Publication date",
    ]

    SHOP_ID_COLUMN = "retail location (shop id)"
    SHOP_NAME_COLUMN = "retail location (shop name)"

    def keep_row(self, row: dict[str, str]) -> bool:
        # Bundle placeholder rows ("Set-..." IDs) carry prices but no name.
        return bool((row.get("Product name") or "").strip())

    def get_index(self, date: datetime.date) -> list[str]:
        """
        Return the URLs of the price list CSVs published for the given date.

        The bucket index lists one section per day; the section id is the
        ISO date. Raises ValueError when the day is not listed.
        """
        content = self.fetch_text(self.INDEX_URL)
        soup = BeautifulSoup(content, "html.parser")

        sections = soup.select("section.day")
        section = next(
            (s for s in sections if s.get("id") == f"day-{date.isoformat()}"), None
        )
        if section is None:
            days = [str(s.get("id", "")).removeprefix("day-") for s in sections]
            raise ValueError(
                f"No Bauhaus price lists listed for {date} "
                f"(available: {', '.join(sorted(d for d in days if d))})"
            )

        urls = [
            urljoin(self.INDEX_URL, str(a["href"]))
            for a in section.select("a[href]")
            if str(a["href"]).endswith(".csv")
        ]
        if not urls:
            raise ValueError(f"Bauhaus index lists no CSV for {date}")

        logger.info(f"Found {len(urls)} Bauhaus price list(s) for {date}")
        return urls

    def build_store(self, rows: list[dict[str, str]], url: str) -> Store:
        """
        Build the Store a file's rows belong to.

        The shop id and shop name come from the rows themselves ("Online" in
        the webshop file). Rows of one file all carry the same store; the
        first row's values are used.
        """
        first = rows[0] if rows else {}
        shop_id = (first.get(self.SHOP_ID_COLUMN) or "").strip()
        shop_name = (first.get(self.SHOP_NAME_COLUMN) or "").strip()

        if shop_id.lower() == "online":
            return Store(
                chain=self.CHAIN,
                store_id="webshop",
                name="Bauhaus webshop",
                store_type="webshop",
                city="",
                street_address="",
                zipcode="",
            )

        if not shop_id:
            logger.warning(f"No shop id in {url}; store details left empty")

        return Store(
            chain=self.CHAIN,
            store_id=shop_id,
            name=f"Bauhaus {shop_name}".strip(),
            store_type="store",
            city="",
            street_address="",
            zipcode="",
        )

    def get_store_prices(self, url: str) -> Store | None:
        """
        Download and parse one price list CSV.

        Returns the store with its products, or None if the download or the
        CSV cannot be parsed.
        """
        try:
            text = self.fetch_text(url, encodings=["utf-8-sig", "utf-8"])
        except Exception as e:
            logger.error(f"Failed to download {url}: {e}", exc_info=True)
            return None

        header = text.splitlines()[0] if text else ""
        if ";" in header:
            delimiter = ";"
        elif "," in header:
            delimiter = ","
        else:
            logger.warning(f"Unknown delimiter in CSV: {url}; ignoring")
            return None

        try:
            products = self.parse_csv(text, delimiter=delimiter)
        except Exception as e:
            logger.error(f"Failed to parse {url}: {e}", exc_info=True)
            return None

        store = self.build_store(self.read_rows(text, delimiter), url)
        store.items = products
        return store

    @staticmethod
    def read_rows(text: str, delimiter: str) -> list[dict[str, str]]:
        reader = DictReader(text.splitlines(), delimiter=delimiter)
        return [{(k or "").lower(): v for k, v in row.items()} for row in reader]

    def iter_stores(self, date: datetime.date):
        try:
            urls = self.get_index(date)
        except Exception as e:
            logger.error(f"Stopping the Bauhaus crawl: {e}")
            return

        for url in urls:
            try:
                store = self.get_store_prices(url)
            except Exception as e:
                logger.error(f"Failed {url}: {e}", exc_info=True)
                continue
            if store:
                yield store

    def get_all_products(self, date: datetime.date) -> list[Store]:
        """
        Main method to fetch and parse all price lists for the date.

        Args:
            date: The date for which to fetch the price lists

        Returns:
            List with one Store per file, each with its products.
        """
        stores = list(self.iter_stores(date))
        if not stores:
            raise ValueError(f"No valid price list found for {date}")
        return stores


if __name__ == "__main__":
    logging.basicConfig(level=logging.DEBUG)
    crawler = BauhausCrawler()
    stores = crawler.get_all_products(datetime.date.today())
    for store in stores:
        print(store, len(store.items))
