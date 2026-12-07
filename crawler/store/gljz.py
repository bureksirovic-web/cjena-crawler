import datetime
import logging
import re
from io import BytesIO
from typing import Generator, Optional
from urllib.parse import unquote, urljoin

from lxml import etree  # type: ignore

from crawler.store.models import Store

from .base import BaseCrawler, CrawlerBlocked

logger = logging.getLogger(__name__)


class GljzCrawler(BaseCrawler):
    """
    Crawler for Gradska ljekarna Zagreb (city pharmacy) prices.

    Under NN 101/2026 the chain publishes one XML price list per pharmacy
    per day on the price list page at https://gljz.hr/cjenici, keeping
    roughly the last month under /cjenici/arhiva/. Only published files are
    read; product pages are never scraped.

    Store metadata is encoded in the file name, not in the XML, e.g.
    "37268254106_Ljekarna_Anina-96-Zagreb_62_Roba_001_20261206_0605.xml":
    the company OIB, the address, the store number, the goods list and the
    publication date and time. Files published before 2026-11-18 lack the
    OIB prefix and the "Roba" segment and use a six-digit time; the archive
    still links them, so both forms are matched.

    Every article carries the NN 101/2026 fields except availability: name,
    code, brand, retail price, the special sale flag (PosebanOblikProdaje,
    DA/NE) and the anchor price (SidrenaCijena) with its own date
    (DatumSidreneCijene). The unit and the unit price ("0.50 €/KOM") are
    row-optional: per-piece goods (diapers, syringes) carry neither. The
    anchor price is the price the article carried before the last price
    increase, so it is lower than the retail price on increased rows, not a
    promotion; the sale flag is the PosebanOblikProdaje DA/NE tag.
    Availability is not published at all, so it stays None rather than
    being read as false.
    """

    CHAIN = "gljz"
    BASE_URL = "https://gljz.hr"
    INDEX_URL = f"{BASE_URL}/cjenici"
    REQUEST_DELAY = 2.0  # be polite: at least 2s between requests

    # "<oib>_Ljekarna_<name>_<number>_Roba_001_<yyyymmdd>_<hhmm>.xml". The
    # OIB prefix and the "Roba" segment are absent from files published
    # before 2026-11-18, whose time has six digits instead of four.
    FILE_PATTERN = re.compile(
        r"^(?:(?P<oib>\d+)_)?Ljekarna_(?P<name>.+)_(?P<number>\d+)"
        r"(?:_Roba)?_001_(?P<date>\d{8})_(?P<time>\d{4,6})\.xml$"
    )

    PRICE_MAP = {
        "price": ("MaloprodajnaCijena", False),
        "unit_price": ("CijenaZaJedinicuMjere", False),
        "anchor_price": ("SidrenaCijena", False),
    }

    FIELD_MAP = {
        "product": ("NazivArtikla", True),
        "product_id": ("SifraArtikla", True),
        "brand": ("Marka", False),
        "quantity": ("", False),  # not published
        "unit": ("JedinicaMjere", False),
        "barcode": ("Barkod", False),
        "category": ("", False),  # not published
        # The anchor price date is published per row, not in a header
        "anchor_price_date": ("DatumSidreneCijene", False),
    }

    # PosebanOblikProdaje is a DA/NE flag for the special form of sale; the
    # chain does not publish a name for it. On sale rows the published price
    # is the sale price, so the flag turns into special_price in
    # fix_product_data (like Instar). Availability is not published.
    BOOL_MAP = {
        "on_special": ("PosebanOblikProdaje", False),
    }

    REQUIRED_COLUMNS = [
        "MaloprodajnaCijena",
        "SidrenaCijena",
        "NazivArtikla",
        "SifraArtikla",
        "Marka",
        "Barkod",
        "PosebanOblikProdaje",
    ]

    # Not required by NN 101/2026, so the chain may drop them when it
    # switches. The unit tags are row-optional in this format: the first
    # article of 14 of 44 files (2026-12-06) carries no JedinicaMjere /
    # CijenaZaJedinicuMjere, and the rows without them are per-piece goods
    # (diapers, syringes, bandages) where the base unit_price = price
    # fallback is the right value. EanBarkod duplicates Barkod (which
    # carries a leading zero) and is absent on rows without a barcode.
    OPTIONAL_COLUMNS = [
        "JedinicaMjere",
        "CijenaZaJedinicuMjere",
        "EanBarkod",
        "DatumSidreneCijene",
    ]

    # No header states an anchor date; each row carries one in
    # DatumSidreneCijene, which parse_anchor_date reads per row.
    ANCHOR_PRICE_DATE = None

    @staticmethod
    def parse_price(price_str: str | None, required: bool = True):
        # Unit prices are published as "0.50 €/KOM"; keep the numeric part.
        if price_str and "/" in price_str:
            price_str = price_str.split("/", 1)[0]
        return BaseCrawler.parse_price(price_str, required=required)

    def parse_store_from_filename(self, url: str) -> Optional[Store]:
        """
        Extract the pharmacy store from the file name.

        Args:
            url: URL of the store's XML price list

        Returns:
            Store object with parsed store information, or None if parsing
            fails
        """
        filename = url.rsplit("/", 1)[-1]
        m = self.FILE_PATTERN.match(filename)
        if not m:
            logger.warning(f"Filename doesn't match expected pattern: {filename}")
            return None

        # The address part uses "-" as a separator and ends with the city
        # when the address carries one, e.g. "Anina-96-Zagreb"; names that
        # are only a street number ("79") carry no city.
        name = unquote(m["name"]).replace("_", " ").strip()
        parts = [part for part in name.split("-") if part]
        city = ""
        if parts and any(character.isalpha() for character in parts[-1]):
            city = parts.pop()
        street_address = " ".join(parts)

        store = Store(
            chain=self.CHAIN,
            store_id=m["number"],
            name=f"Gradska ljekarna Zagreb {m['number']}",
            store_type="pharmacy",
            city=city or "Zagreb",
            street_address=street_address,
            items=[],
        )

        logger.info(
            f"Parsed store: {store.name}, {store.store_type}, {store.city}, "
            f"{store.street_address}"
        )
        return store

    def parse_index(self, html: str, date: datetime.date) -> list[str]:
        """
        Find the day's file for each store on the index page.

        The index links every file still online, for roughly the last month,
        in both file-name forms. A store with several files for the date
        keeps the one published last; stores without a file for the date are
        simply absent.

        Raises:
            ValueError: If no file for the date is linked at all
        """
        best: dict[str, tuple[str, str]] = {}  # store number -> (time, url)
        available: set[datetime.date] = set()

        for href in re.findall(r'href="([^"]+\.xml)"', html):
            # The real page links absolute URLs; urljoin also covers relative
            # ones without changing the absolute form.
            url = urljoin(self.INDEX_URL + "/", href)
            m = self.FILE_PATTERN.match(url.rsplit("/", 1)[-1])
            if not m:
                logger.debug(f"Skipping link, filename did not match pattern: {href}")
                continue

            try:
                file_date = datetime.date(
                    int(m["date"][:4]), int(m["date"][4:6]), int(m["date"][6:])
                )
            except ValueError:
                logger.debug(f"Skipping link, invalid date in file name: {href}")
                continue
            available.add(file_date)

            if file_date != date:
                continue

            number = m["number"]
            previous = best.get(number)
            # Times are zero-padded HHMM (old form: HHMMSS); compare on the
            # leading HHMM so the two forms sort correctly against each other.
            if previous is None or m["time"][:4] > previous[0][:4]:
                best[number] = (m["time"], url)

        if not best:
            raise ValueError(
                f"No price list found for {date} "
                f"(available: {[d.isoformat() for d in sorted(available)]})"
            )

        urls = [url for _time, url in best.values()]
        logger.info(f"Found {len(urls)} price lists for {date}")
        return urls

    def parse_xml(self, content: bytes, store: Store) -> Optional[Store]:
        """
        Parse one store's XML price list into the store object.

        Args:
            content: XML content as bytes
            store: Store object to fill with products

        Returns:
            The store with its products, or None if parsing fails
        """
        try:
            root = etree.fromstring(content)

            product_elems = root.xpath("//Artikl")
            self.check_xml_columns(product_elems)

            products = []
            for product_elem in product_elems:
                try:
                    products.append(self.parse_xml_product(product_elem))
                except Exception as e:
                    logger.warning(
                        f"Failed to parse product: {etree.tostring(product_elem)}: {e}",
                        exc_info=True,
                    )
                    continue

            store.items = products
            logger.debug(f"Parsed {len(products)} products for store {store.name}")
            return store

        except Exception as e:
            logger.error(f"Failed to parse XML: {e}", exc_info=True)
            return None

    def fetch_xml(self, url: str) -> bytes:
        """Download an XML file and return its raw bytes."""
        buffer = BytesIO()
        self.fetch_binary(url, buffer)
        return buffer.getvalue()

    def iter_stores(self, date: datetime.date) -> Generator[Store, None, None]:
        """
        Fetch the day's price lists and yield the stores one at a time.

        Args:
            date: The date for which to fetch the price lists

        Yields:
            Store objects, each with its products.

        Raises:
            ValueError: If the index page links no file for the date
            httpx.HTTPError: If the index page cannot be downloaded
        """
        html = self.fetch_text(self.INDEX_URL)
        urls = self.parse_index(html, date)

        for url in urls:
            store = self.parse_store_from_filename(url)
            if not store:
                logger.warning(f"Skipping {url} due to store parsing failure")
                continue

            # A store that fails after the retries is skipped, not the chain
            try:
                content = self.fetch_xml(url)
            except CrawlerBlocked:
                raise
            except Exception as e:
                logger.error(f"Error downloading {url}: {e}", exc_info=True)
                continue

            parsed = self.parse_xml(content, store)
            if parsed:
                yield parsed


if __name__ == "__main__":
    logging.basicConfig(level=logging.DEBUG)
    crawler = GljzCrawler()
    stores = crawler.get_all_products(datetime.date.today())
    print(stores[0])
    print(stores[0].items[0])
