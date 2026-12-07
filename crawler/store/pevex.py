import datetime
import logging
import re
from typing import Generator, Optional
from urllib.parse import unquote, urljoin

from bs4 import BeautifulSoup

from crawler.store.models import Store

from .base import BaseCrawler, CrawlerBlocked

logger = logging.getLogger(__name__)


class PevexCrawler(BaseCrawler):
    """
    Crawler for Pevex prices.

    Pevex publishes the price list of its national webshop as one CSV per
    day, linked from https://www.pevex.hr/objava-cjenika under
    /Documents/cjenici/store-3/. Since 2026-12-02 the file names carry the
    company OIB and a "ROBA" (goods) marker, e.g.
    "73660371074_webshop_www-pevex-hr_store-3_ROBA_0001_20261207_1000.csv";
    until then they looked like
    "webshop_www-pevex-hr_store-3_0001_20261130T073002.csv". The page also
    links "aktualni.csv" (the current list, no date in the name).

    The page sits behind a Cloudflare challenge that intermittently answers
    403 "Just a moment..." to non-browser clients (measured 2026-12-07:
    default httpx UA 403, browser UA + Accept-Language 200), so a browser
    user agent is required and a 403 is retried as a rate limit rather than
    treated as a ban.

    The CSV is UTF-8 with BOM, semicolon-separated. The 2026-12-02 file
    added "neto_kolicina" and "ean_barkod" (the same values as "barkod" in
    every row measured) and renamed nothing else; the older files lack both
    columns. There is no category column.

    One price column ("maloprodajna_cijena") plus a 0/1 sale flag
    ("posebni_oblik_prodaje") and the sale's name
    ("naziv_posebnog_oblika_prodaje", "Sniženje proizvoda" in every sale
    row measured): on sale rows the published price is the sale price, and
    the regular price is not published. "sidrena_cijena" is the anchor
    price, with a per-row date in "datum_sidrene_cijene" (ISO format).
    "dostupnost" is dostupno/nedostupno.
    """

    CHAIN = "pevex"
    BASE_URL = "https://www.pevex.hr"
    INDEX_URL = f"{BASE_URL}/objava-cjenika"

    # Cloudflare rejects the default httpx UA with a 403 challenge page.
    USER_AGENT = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    )

    # The index rate-limits; keep at least 2 s between requests (issue #515).
    REQUEST_DELAY = 2.0

    # A Cloudflare challenge 403 is transient, not a ban: retry it like any
    # other rate limit. A sustained 403 exhausts MAX_RETRIES and fails the
    # chain with the last status.
    BLOCKED_STATUS = frozenset()
    RETRY_STATUS = frozenset({408, 425, 429, 403})

    # One national webshop list, no per-store files.
    STORE_ID = "webshop"
    STORE_NAME = "Pevex webshop"

    # "..._20261207_1000.csv" since 2026-12-02, "..._20261130T073002.csv"
    # before it. Both carry the date; the second group is the time of day.
    DATE_PATTERNS = (
        re.compile(r"_(?P<date>\d{8})_(?P<time>\d{4})\.csv$"),
        re.compile(r"_(?P<date>\d{8})T(?P<time>\d{6})\.csv$"),
    )

    PRICE_MAP = {
        "price": ("maloprodajna_cijena", False),
        "unit_price": ("cijena_po_jedinici_mjere", False),
        "anchor_price": ("sidrena_cijena", False),
    }

    FIELD_MAP = {
        "product": ("naziv", True),
        "product_id": ("sifra", True),
        "brand": ("marka", False),
        # Added 2026-12-02; mostly empty even there (44,260 of 48,521 rows
        # measured), so row-optional and the column itself optional.
        "quantity": ("neto_kolicina", False),
        "unit": ("jedinica_mjere", False),
        # "ean_barkod" was added 2026-12-02 with the same values as
        # "barkod"; the first present column wins.
        "barcode": ("barkod", "ean_barkod"),
        # Not published by Pevex.
        "category": ("", False),
        "special_sale_type": ("naziv_posebnog_oblika_prodaje", False),
        "anchor_price_date": ("datum_sidrene_cijene", False),
    }

    # 0/1 flag; there is no separate special price (see the class docstring).
    BOOL_MAP = {
        "on_special": ("posebni_oblik_prodaje", False),
        "available": ("dostupnost", False),
    }

    # Anchor price, sale flag and availability are what issues #507/#509
    # depend on, and all three are published today; a file missing one is a
    # breaking format change.
    REQUIRED_COLUMNS = [
        "naziv",
        "sifra",
        "jedinica_mjere",
        "maloprodajna_cijena",
        ("barkod", "ean_barkod"),
        "sidrena_cijena",
        "posebni_oblik_prodaje",
        "dostupnost",
    ]

    # Not required by NN 101/2026, or added/removed between file versions.
    OPTIONAL_COLUMNS = [
        "neto_kolicina",
        "ean_barkod",
        "cijena_po_jedinici_mjere",
        "naziv_posebnog_oblika_prodaje",
        "datum_sidrene_cijene",
    ]

    def __init__(self):
        super().__init__()
        self.client.headers.update(
            {
                "User-Agent": self.USER_AGENT,
                "Accept-Language": "hr,en;q=0.9",
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            }
        )

    def fix_product_data(self, data: dict) -> dict:
        on_special = data.pop("on_special", None)
        data = super().fix_product_data(data)

        # One price column plus a 0/1 flag: on sale rows the published price
        # is the sale price, and the regular price is not published.
        if on_special:
            data["special_price"] = data["price"]

        return data

    def date_from_filename(self, filename: str) -> Optional[datetime.date]:
        """Extract the date embedded in a price list file name, if present."""
        for pattern in self.DATE_PATTERNS:
            m = pattern.search(filename)
            if not m:
                continue
            try:
                return datetime.date(
                    int(m["date"][:4]), int(m["date"][4:6]), int(m["date"][6:])
                )
            except ValueError:
                continue
        return None

    def get_index(self, date: datetime.date) -> list[str]:
        """
        Return the URL of the price list CSV for the given date.

        The index page links one file per day, roughly the last 30 days,
        plus "aktualni.csv" without a date. If several files carry the same
        date, the one published latest (by the time in its name) wins.
        """
        content = self.fetch_text(self.INDEX_URL)
        soup = BeautifulSoup(content, "html.parser")

        chosen: Optional[tuple[str, str]] = None  # (time, url)
        available: set[datetime.date] = set()
        undated: list[str] = []

        for link in soup.select('a[href$=".csv"]'):
            href = str(link["href"])
            filename = unquote(href.split("?", 1)[0]).rsplit("/", 1)[-1]

            # A services list would not match the goods columns.
            if "usluge" in filename.lower():
                continue

            csv_date = self.date_from_filename(filename)
            if csv_date is None:
                undated.append(filename)
                continue

            available.add(csv_date)
            if csv_date != date:
                continue

            m = next(
                (p.search(filename) for p in self.DATE_PATTERNS if p.search(filename)),
                None,
            )
            time = m["time"] if m else ""
            if chosen is None or time > chosen[0]:
                chosen = (time, urljoin(self.INDEX_URL, href))

        if chosen is None:
            raise ValueError(
                f"No price list found for {date} "
                f"(available: {[d.isoformat() for d in sorted(available)]}"
                f"{', undated: ' + str(len(undated)) + ' link(s)' if undated else ''})"
            )

        logger.info(f"Found Pevex price list for {date}: {chosen[1]}")
        return [chosen[1]]

    def get_store_prices(self, url: str) -> Optional[Store]:
        """
        Download and parse the price list CSV.

        Returns the webshop store with its products, or None if the download
        or the CSV cannot be parsed.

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
        if "\t" in header:
            delimiter = "\t"
        elif ";" in header:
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

        return Store(
            chain=self.CHAIN,
            store_id=self.STORE_ID,
            name=self.STORE_NAME,
            store_type="webshop",
            city="",
            street_address="",
            zipcode="",
            items=products,
        )

    def iter_stores(self, date: datetime.date) -> Generator[Store, None, None]:
        try:
            urls = self.get_index(date)
        except CrawlerBlocked as e:
            logger.error(f"Stopping the Pevex crawl: {e}")
            return

        for url in urls:
            try:
                store = self.get_store_prices(url)
            except CrawlerBlocked as e:
                logger.error(f"Stopping the Pevex crawl: {e}")
                return
            if store:
                yield store

    def get_all_products(self, date: datetime.date) -> list[Store]:
        """
        Main method to fetch and parse the webshop price list.

        Args:
            date: The date for which to fetch the price list

        Returns:
            List with a single Store object containing all products.

        Raises:
            ValueError: If no price list is found or none can be parsed
        """
        stores = list(self.iter_stores(date))
        if not stores:
            raise ValueError(f"No valid price list found for {date}")
        return stores


if __name__ == "__main__":
    logging.basicConfig(level=logging.DEBUG)
    crawler = PevexCrawler()
    stores = crawler.get_all_products(datetime.date.today())
    print(stores[0])
    print(len(stores[0].items))
