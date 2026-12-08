import datetime
import logging
import re
from urllib.parse import unquote, urlsplit

from bs4 import BeautifulSoup

from crawler.store.models import Store

from .base import BaseCrawler, CrawlerBlocked

logger = logging.getLogger(__name__)


class DeichmannCrawler(BaseCrawler):
    """
    Crawler for Deichmann price lists (issue #538, fashion sector).

    The pricelist page https://www.deichmann.com/hr-hr/pricelist is an
    Angular app, but the links are server-rendered into its HTML (measured
    2026-12-08: plain curl, default user agent, HTTP 200, no browser needed).
    The page lists one CSV per store on the asset.deichmann.com CDN, e.g.

      https://asset.deichmann.com/raw/upload/v1796623592/pricelist/dhr/
      20261207/60959154399_ZAGREB_AVENUE_MALL_AVENIJA_DUBROVNIK_16_DHR1_
      ROBA_001_20261207_0700.csv

    55 such files, all dated 2026-12-07 in the page fetched that day; the
    date is also in the URL path (.../pricelist/dhr/YYYYMMDD/...). The
    version segment "v<number>" differs per file, so the hrefs must be read
    from the page, never constructed.

    Each CSV is UTF-8 without BOM, comma-separated, LF line endings, and has
    12 columns (measured on two full files of 13,879 and 12,217 rows):
    Naziv robe (product name), Šifra robe (article number), Marka robe
    (brand), Jedinica mjere (unit, empty in every row measured), Cijena za
    jedinicu mjere (price per unit, empty in every row measured),
    Maloprodajna cijena (retail price), Poseban oblik prodaje (name of the
    sale, e.g. "Sale -30.0%"), Jedinica mjere_2 (empty), EAN Barkod (EAN),
    barkod robe (internal article code, no Product field for it), Bazna
    cijena (anchor price), Datum bazne cijene (anchor date, d.m.Y).

    "Maloprodajna cijena" is the price; on sale rows it is the discounted
    price (verified: 24.49 = 34.99 * 0.70 on a "Sale -30.0%" row), and the
    regular price is only visible as the anchor. "Bazna cijena" is the anchor
    price under NN 101/2026, with its own per-row date in "Datum bazne
    cijene". There is NO availability column, so available stays None rather
    than being read as "unavailable" (measured 2026-12-08).

    An article number can repeat within a file (variant rows: 10 of 300 in
    the measured excerpts); rows are parsed as published and the importer
    dedupes per store.

    The store is identified by the file name: the OIB (60959154399), a
    store code "DHR<number>", and a "ROBA" (goods) marker. The store name
    is derived from the file name (the published text, reformatted); the
    chain publishes no separate address, and enrichment/stores.csv carries
    no deichmann rows yet, so city/street stay empty.
    """

    CHAIN = "deichmann"
    BASE_URL = "https://www.deichmann.com"
    INDEX_URL = f"{BASE_URL}/hr-hr/pricelist"

    # 55 files per day from one CDN host; keep a polite spacing. The CDN is
    # ungated (default httpx user agent measured HTTP 200 on 2026-12-08),
    # so no browser user agent is needed.
    REQUEST_DELAY = 1.0

    # Store code as published in the file name: "..._DHR<number>_ROBA_...".
    STORE_CODE_PATTERN = re.compile(r"_DHR(\d+)_ROBA_")

    # The date is in the URL path: ".../pricelist/dhr/YYYYMMDD/...".
    URL_DATE_PATTERN = re.compile(r"/pricelist/dhr/(\d{8})/")

    PRICE_MAP = {
        "price": ("Maloprodajna cijena", False),
        # Empty in every row measured; the base fills it from the price.
        "unit_price": ("Cijena za jedinicu mjere", False),
        "anchor_price": ("Bazna cijena", False),
    }

    FIELD_MAP = {
        "product": ("Naziv robe", True),
        "product_id": ("Šifra robe", True),
        "brand": ("Marka robe", False),
        # Empty in every row measured (0 of 13,879), so row-optional.
        "unit": ("Jedinica mjere", False),
        # EAN Barkod is empty on ~95 of 13,879 rows; the base falls back to
        # "deichmann:<product_id>" there. "barkod robe" (the internal article
        # code, filled on every row) has no Product field and is left alone.
        "barcode": ("EAN Barkod", False),
        # Not published per product; the registry maps deichmann -> fashion.
        "category": ("", False),
        "quantity": ("", False),
        "special_sale_type": ("Poseban oblik prodaje", False),
        "anchor_price_date": ("Datum bazne cijene", False),
    }

    # No availability column is published (measured 2026-12-08); available
    # stays None instead of being read as "unavailable".
    BOOL_MAP: dict = {}

    REQUIRED_COLUMNS = [
        "Naziv robe",
        "Šifra robe",
        "Maloprodajna cijena",
        ("EAN Barkod",),
        "Bazna cijena",
        "Datum bazne cijene",
    ]

    # Not required by NN 101/2026, or empty/variable in the measured files.
    OPTIONAL_COLUMNS = [
        "Marka robe",
        "Jedinica mjere",
        "Cijena za jedinicu mjere",
        "Poseban oblik prodaje",
        "barkod robe",
        "Jedinica mjere_2",
    ]

    def fix_product_data(self, data: dict) -> dict:
        data = super().fix_product_data(data)

        # One price column plus a sale name: on sale rows the published price
        # is the sale price, so special_price equals price there. The regular
        # price is not published separately; the anchor price is the
        # reference (NN 101/2026).
        if data.get("special_sale_type"):
            data["special_price"] = data["price"]

        return data

    def date_from_url(self, url: str) -> datetime.date | None:
        """Extract the publication date from a price list URL, if present."""
        m = self.URL_DATE_PATTERN.search(urlsplit(url).path)
        if not m:
            return None
        try:
            return datetime.date(int(m[1][:4]), int(m[1][4:6]), int(m[1][6:]))
        except ValueError:
            return None

    def get_index(self, date: datetime.date) -> list[str]:
        """
        Return the URLs of the price list CSVs published for the given date.

        The page lists one file per store, all for the current day; only the
        files whose URL path carries the requested date are returned. Raises
        ValueError when the day is not listed (the page keeps no history).
        """
        content = self.fetch_text(self.INDEX_URL)
        soup = BeautifulSoup(content, "html.parser")

        urls: list[str] = []
        for link in soup.select('a[href$=".csv"]'):
            href = str(link["href"])
            if "/pricelist/" not in href:
                continue
            if self.date_from_url(href) == date:
                urls.append(href)

        if not urls:
            raise ValueError(
                f"No Deichmann price lists published for {date} "
                f"(the pricelist page keeps no history)"
            )

        logger.info(f"Found {len(urls)} Deichmann price list(s) for {date}")
        return urls

    def store_from_url(self, url: str) -> Store:
        """
        Build the Store a price list file belongs to, from its file name.

        The name is the published file name reformatted: the OIB prefix and
        the "_DHR<number>_ROBA_001_<date>_<time>" suffix are dropped and the
        underscores turned into spaces. Nothing is invented; if the name no
        longer carries a store code, the whole stem becomes the id so the
        store is never lost.
        """
        file_name = unquote(urlsplit(url).path.rsplit("/", 1)[-1])
        stem = file_name.removesuffix(".csv")

        m = self.STORE_CODE_PATTERN.search(stem)
        if m:
            store_id = f"DHR{m[1]}"
            # Drop the OIB (first token), the "_ROBA_<n>_<date>_<time>"
            # suffix and the store code; what remains is the published
            # store text (city + location).
            middle = stem.split("_", 1)[1] if "_" in stem else stem
            middle = re.sub(r"_ROBA_\d+_\d{8}_\d{4}$", "", middle)
            middle = re.sub(r"_DHR\d+$", "", middle)
            name = middle.replace("_", " ").strip()
        else:
            logger.warning(f"No store code in {url}; using the file stem")
            store_id = stem
            name = stem

        # The OIB prefix ("60959154399_...") carries no store identity.
        name = re.sub(r"^\d{11}_", "", name).replace("_", " ").strip()

        return Store(
            chain=self.CHAIN,
            store_id=store_id,
            name=f"Deichmann {name}".strip(),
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

        Raises:
            CrawlerBlocked: Upstream is refusing our requests.
        """
        try:
            text = self.fetch_text(url, encodings=["utf-8-sig", "utf-8"])
        except CrawlerBlocked:
            raise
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

        store = self.store_from_url(url)
        store.items = products
        return store

    def iter_stores(self, date: datetime.date):
        try:
            urls = self.get_index(date)
        except CrawlerBlocked as e:
            logger.error(f"Stopping the Deichmann crawl: {e}")
            return
        except Exception as e:
            logger.error(f"Stopping the Deichmann crawl: {e}")
            return

        for url in urls:
            try:
                store = self.get_store_prices(url)
            except CrawlerBlocked as e:
                logger.error(f"Stopping the Deichmann crawl: {e}")
                return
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

        Raises:
            ValueError: If no valid price list is found for the date
        """
        stores = list(self.iter_stores(date))
        if not stores:
            raise ValueError(f"No valid price list found for {date}")
        return stores


if __name__ == "__main__":
    logging.basicConfig(level=logging.DEBUG)
    crawler = DeichmannCrawler()
    stores = crawler.get_all_products(datetime.date.today())
    for store in stores:
        print(store, len(store.items))
