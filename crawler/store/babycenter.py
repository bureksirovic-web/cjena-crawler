import datetime
import logging
import re
from typing import Generator
from urllib.parse import unquote, urljoin

from bs4 import BeautifulSoup

from crawler.store.models import Store

from .base import BaseCrawler, CrawlerBlocked

logger = logging.getLogger(__name__)


class BabyCenterCrawler(BaseCrawler):
    """
    Crawler for Baby Center (baby and toy shops).

    The index page https://www.babycenter.hr/cjenici lists one CSV per store
    (about 40 "Prodavaonica" stores plus the "Internetska trgovina" web shop),
    each hosted on cdn.babycenter.si under a path keyed by the store code,
    e.g. "info/bu01/97350708482_prodavaonica_optujska171varazdin_bu01_roba_341_
    20261207_0730.csv". The file names carry the publication date and time;
    the page lists only the current day's files, so an older date raises.

    The CSVs are UTF-8 (no BOM), semicolon-separated, CRLF, with RFC-4180
    quoting (some product names contain embedded newlines). The columns match
    the NN 132/2026 rulebook format that Big Bang publishes:

    - "MALOPRODAJNA_CIJENA" is the price; "POSEBNI_OBLIK_PRODAJE" is a DA/NE
      flag with no separate special price and no name for the sale, so on sale
      rows the published price is the sale price.
    - "BAZNA_CIJENA" is the anchor price; the header states no date. In the
      2026-12-07 files, 1638 of the 1639 DA rows are below it and 5390 of the
      5631 NE rows equal it.
    - "NETO_KOLICINA", "JEDINICA_MJERE" and "CIJENA_ZA_JEDINICU" are published
      together for the loose-weight rows only (about 12% of rows); the rest is
      empty.
    - "BARKOD" and "EAN_BARKOD" carry the same value in every row measured.
    - There is no category, availability or anchor-price-date column.

    The page also publishes a per-store location slug ("bc-mjesto", e.g.
    "OPTUJSKA171VARAZDIN") with no separators or diacritics, so the store
    address is left empty rather than guessed; the chain is not in
    enrichment/stores.csv. The store type comes from the page: "Internetska
    trgovina" is the web shop, "Prodavaonica" a physical store.
    """

    CHAIN = "babycenter"
    BASE_URL = "https://www.babycenter.hr"
    INDEX_URL = f"{BASE_URL}/cjenici"

    # One request per store plus the index; no throttling was observed, but
    # keep the crawl gentle on a host serving ~40 files.
    REQUEST_DELAY = 1.0

    # "..._roba_341_20261207_0730.csv": publication date and time of day.
    FILE_DATE_PATTERN = re.compile(r"_(?P<date>\d{8})_(?P<time>\d{4})\.csv$")

    PRICE_MAP = {
        "price": ("MALOPRODAJNA_CIJENA", False),
        "unit_price": ("CIJENA_ZA_JEDINICU", False),
        "anchor_price": ("BAZNA_CIJENA", False),
    }

    FIELD_MAP = {
        "product": ("NAZIV", True),
        "product_id": ("SIFRA", True),
        "brand": ("MARKA", False),
        "quantity": ("NETO_KOLICINA", False),
        "unit": ("JEDINICA_MJERE", False),
        # Both columns carry the same value in every row measured; the first
        # present one wins. Not required: a row with neither gets the
        # synthetic <chain>:<product_id> barcode at output time.
        "barcode": (("BARKOD", "EAN_BARKOD"), False),
        # Not published by Baby Center.
        "category": ("", False),
    }

    # DA/NE. There is no separate special price and no name for the sale.
    BOOL_MAP = {
        "on_special": ("POSEBNI_OBLIK_PRODAJE", False),
    }

    # Without the sale flag, sale prices would pass as regular prices. At
    # least one of the two barcode columns must be present, and the anchor
    # price is what issues #507/#509 depend on.
    REQUIRED_COLUMNS = [
        "NAZIV",
        "SIFRA",
        "MARKA",
        "JEDINICA_MJERE",
        "MALOPRODAJNA_CIJENA",
        "POSEBNI_OBLIK_PRODAJE",
        ("BARKOD", "EAN_BARKOD"),
        "BAZNA_CIJENA",
    ]

    # Published together for the loose-weight rows only; empty in the rest.
    OPTIONAL_COLUMNS = [
        "NETO_KOLICINA",
        "CIJENA_ZA_JEDINICU",
    ]

    # The "BAZNA_CIJENA" header states no date
    ANCHOR_PRICE_DATE = None

    def fix_product_data(self, data: dict) -> dict:
        on_special = data.pop("on_special", None)
        data = super().fix_product_data(data)

        # One price column plus a DA/NE flag: on sale rows the published price
        # is the sale price, and the regular price is not published.
        if on_special:
            data["special_price"] = data["price"]

        return data

    def get_index(self, date: datetime.date) -> list[tuple[str, str, str]]:
        """
        Return the (store code, store type, file URL) triples for the date.

        The page lists the current day's file per store; a file whose name
        carries another date is skipped, and a date with no files raises.
        """
        content = self.fetch_text(self.INDEX_URL)
        soup = BeautifulSoup(content, "html.parser")

        found: list[tuple[str, str, str]] = []
        available: set[datetime.date] = set()

        for item in soup.select("ul.bc-seznam > li"):
            link = item.select_one("a.bc-preuzmi")
            code = item.select_one(".bc-kod")
            if link is None or code is None:
                continue

            href = str(link["href"])
            filename = unquote(href.split("?", 1)[0]).rsplit("/", 1)[-1]
            m = self.FILE_DATE_PATTERN.search(filename)
            if m is None:
                logger.warning(f"Skipping {filename}: no date in the file name")
                continue

            file_date = datetime.date(
                int(m["date"][:4]), int(m["date"][4:6]), int(m["date"][6:])
            )
            available.add(file_date)
            if file_date != date:
                continue

            # The type is published next to the store code in the meta line,
            # e.g. "BU01 Prodavaonica · objavljeno u 07:30".
            meta = item.select_one(".bc-meta")
            text = meta.get_text(" ", strip=True) if meta else ""
            store_type = "webshop" if "Internetska trgovina" in text else "store"

            store_id = code.get_text(strip=True)
            found.append((store_id, store_type, urljoin(self.INDEX_URL, href)))

        if not found:
            raise ValueError(
                f"No Baby Center price list found for {date} "
                f"(available: {[d.isoformat() for d in sorted(available)]})"
            )

        return found

    def get_store_prices(
        self, store_id: str, store_type: str, url: str
    ) -> Store | None:
        """
        Download and parse one store's price list CSV.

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
            logger.error(f"Failed to download Baby Center {store_id} {url}: {e}")
            return None

        try:
            products = self.parse_csv(text, delimiter=";")
        except Exception as e:
            logger.error(f"Failed to parse Baby Center {store_id} {url}: {e}")
            return None

        return Store(
            chain=self.CHAIN,
            store_id=store_id,
            name=f"Baby Center {store_id}",
            store_type=store_type,
            city="",
            street_address="",
            zipcode="",
            items=products,
        )

    def iter_stores(self, date: datetime.date) -> Generator[Store, None, None]:
        try:
            entries = self.get_index(date)
        except CrawlerBlocked as e:
            logger.error(f"Stopping the Baby Center crawl: {e}")
            return

        for store_id, store_type, url in entries:
            try:
                store = self.get_store_prices(store_id, store_type, url)
            except CrawlerBlocked as e:
                logger.error(f"Stopping the Baby Center crawl: {e}")
                return
            if store:
                yield store

    def get_all_products(self, date: datetime.date) -> list[Store]:
        """
        All stores for the date, for tests and __main__ blocks.

        Raises:
            ValueError: If no store's price list could be parsed
        """
        stores = list(self.iter_stores(date))
        if not stores:
            raise ValueError(f"No valid Baby Center price list found for {date}")
        return stores


if __name__ == "__main__":
    logging.basicConfig(level=logging.DEBUG)
    crawler = BabyCenterCrawler()
    stores = crawler.get_all_products(datetime.date.today())
    print(stores[0])
    print(len(stores[0].items))
