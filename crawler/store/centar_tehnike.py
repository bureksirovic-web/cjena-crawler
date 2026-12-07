import datetime
import logging
import re
from typing import Optional
from urllib.parse import unquote, urljoin

from bs4 import BeautifulSoup

from crawler.store.models import Store

from .base import BaseCrawler, CrawlerBlocked

logger = logging.getLogger(__name__)


class CentarTehnikeCrawler(BaseCrawler):
    """
    Crawler for Centar tehnike prices.

    Centar tehnike (electronics chain, Osijek) publishes one national CSV
    for its webshop per day on the price list page
    https://www.centar-tehnike.hr/cjenik-proizvoda/, keeping roughly the
    last week as direct links (NN 101/2026 requires a 30-day archive).
    The file names carry an export counter and the export date and time,
    e.g. "proizvodi-web-webshop-web1-82-20261207T012205.csv"; the links
    point at hashed directories under /upload_data/.

    The CSV uses the NN 132/2026 shape: UTF-8 with BOM, ";" delimiter,
    one price column plus a DA/NE sale flag and the name of the special
    form of sale, without a separate sale price column. The anchor price
    column "sidrena_cijena" states no reference date, so
    ANCHOR_PRICE_DATE stays None rather than guessing one.

    The webshop is the chain's only store; its details are the company's
    registered address from the site footer (Centar Tehnike d.o.o.,
    Županijska 31, 31000 Osijek, OIB 95735819993).
    """

    CHAIN = "centar_tehnike"
    BASE_URL = "https://www.centar-tehnike.hr"
    INDEX_URL = f"{BASE_URL}/cjenik-proizvoda/"

    # Polite to the retailer: two requests per crawl (index + one CSV),
    # and the page is a plain WordPress site with no rate-limit headers.
    REQUEST_DELAY = 2.0

    # proizvodi-web-webshop-web1-82-20261207T012205.csv
    # The number before the date is an export counter; the date and time
    # after it identify the daily file.
    FILE_PATTERN = re.compile(r"-(\d{8})T(\d{6})\.csv$")

    # The web shop is the only store.
    WEBSHOP_ID = "webshop"
    WEBSHOP_NAME = "Centar tehnike webshop"
    # Company address from the site footer; the webshop serves the whole
    # country, so this is the chain's registered seat, not a branch.
    STREET_ADDRESS = "Županijska 31"
    ZIPCODE = "31000"
    CITY = "Osijek"

    PRICE_MAP = {
        "price": ("maloprodajna_cijena", False),
        "unit_price": ("cijena_za_jedinicu_mjere", False),
        "anchor_price": ("sidrena_cijena", False),
    }

    FIELD_MAP = {
        "product": ("naziv", True),
        "product_id": ("sifra", True),
        "brand": ("marka", False),
        "quantity": ("", False),  # not published, part of the name
        "unit": ("jedinica_mjere", False),
        "barcode": ("barkod", False),
        "category": ("", False),  # not published
        "special_sale_type": ("naziv_posebnog_oblika_prodaje", False),
    }

    # "poseban_oblik_prodaje" is the NN 101/2026 sale flag (DA/NE) and
    # "dostupnost" the availability flag (dostupno/nedostupno); both feed
    # the fake-sale check (#507) and the stock search (#509).
    BOOL_MAP = {
        "available": ("dostupnost", False),
        "on_special": ("poseban_oblik_prodaje", False),
    }

    REQUIRED_COLUMNS = [
        "naziv",
        "sifra",
        "marka",
        "jedinica_mjere",
        "maloprodajna_cijena",
        "cijena_za_jedinicu_mjere",
        "sidrena_cijena",
        "barkod",
    ]

    # The sale name, the sale flag and the availability are NN 101/2026
    # fields and are published today, but a chain that drops one of them
    # still has usable prices; a warning beats abandoning the file.
    OPTIONAL_COLUMNS = [
        "poseban_oblik_prodaje",
        "naziv_posebnog_oblika_prodaje",
        "dostupnost",
    ]

    # "sidrena_cijena" states no reference date in the header. NN 132/2026
    # fixes 10.9.2026 for non-food goods, but the chain's compliance with
    # that date is not verifiable from the file, so the date stays empty
    # rather than guessed (see base.BaseCrawler.ANCHOR_PRICE_DATE).

    def get_index(self, date: datetime.date) -> str:
        """
        Return the URL of the webshop CSV for the given date.

        The price list page links the daily CSVs directly, each in its own
        hashed directory. The date is taken from the file name. When several
        files exist for the date, the latest export wins.

        Raises:
            ValueError: If no file for the date is linked.
        """
        content = self.fetch_text(self.INDEX_URL)
        soup = BeautifulSoup(content, "html.parser")

        day = f"{date:%Y%m%d}"
        best: Optional[tuple[str, str]] = None
        available: set[str] = set()

        for link in soup.select('a[href$=".csv"]'):
            url = urljoin(self.INDEX_URL, str(link["href"]))
            filename = unquote(url.rsplit("/", 1)[-1])
            m = self.FILE_PATTERN.search(filename)
            if not m:
                logger.warning(f"Skipping {filename}: unexpected file name")
                continue

            file_day, export_time = m.groups()
            available.add(file_day)
            if file_day != day:
                continue

            # A later export for the same day replaces the earlier one.
            if best is None or export_time > best[0]:
                best = (export_time, url)

        if best is None:
            raise ValueError(
                f"No price list found for {date} "
                f"(available: {sorted(available, reverse=True)})"
            )

        logger.info(f"Found the Centar tehnike price list for {date}")
        return best[1]

    def get_all_products(self, date: datetime.date) -> list[Store]:
        """
        Download and parse the webshop CSV for the date.

        Args:
            date: The date for which to fetch the price list

        Returns:
            A list with the single webshop store, or an empty list when no
            price list is published for the date.

        Raises:
            httpx.HTTPError: If the index page or the CSV cannot be downloaded
        """
        try:
            url = self.get_index(date)
        except ValueError as e:
            # No file for the date is a normal gap, not a format break.
            logger.info(f"No Centar tehnike price list for {date}: {e}")
            return []

        try:
            text = self.fetch_text(url, encodings=["utf-8-sig"])
        except CrawlerBlocked:
            raise

        # NN 132/2026 fixes the CSV delimiter to ";". A file that changed it
        # fails loudly in check_columns rather than parsing as one column.
        products = self.parse_csv(text, delimiter=";")

        store = Store(
            chain=self.CHAIN,
            store_id=self.WEBSHOP_ID,
            name=self.WEBSHOP_NAME,
            store_type="webshop",
            city=self.CITY,
            street_address=self.STREET_ADDRESS,
            zipcode=self.ZIPCODE,
            items=products,
        )
        return [store]

    # products.ean is VARCHAR(50) (service/db/import.py MAX_BARCODE_LENGTH);
    # a longer barcode makes the importer drop the row. One row of both
    # fixture files has no EAN and a 37-character sifra (the chain publishes
    # the product name as its code), so the synthetic fallback barcode would
    # be 54 characters. Truncating to 50 keeps the row; no other sifra in
    # either file shares the truncated prefix (checked 2026-12-07).
    MAX_BARCODE_LENGTH = 50

    def fix_product_data(self, data: dict) -> dict:
        on_special = data.pop("on_special", None)
        data = super().fix_product_data(data)

        if len(data["barcode"]) > self.MAX_BARCODE_LENGTH:
            data["barcode"] = data["barcode"][: self.MAX_BARCODE_LENGTH]

        # One price column plus a DA/NE flag: on sale rows the published
        # price is the sale price, and the regular price is not published
        # (the same shape as Konzum and Pet centar since NN 132/2026).
        # Storing the price as both regular and special keeps sale rows in
        # the neutral NO_DISCOUNT state unless a reference contradicts the
        # claim (issue #37); the fake-sale check (#507) reads the flag.
        on_sale = on_special or data.get("special_sale_type")
        if on_sale and data.get("special_price") is None:
            data["special_price"] = data["price"]

        return data


if __name__ == "__main__":
    logging.basicConfig(level=logging.DEBUG)
    crawler = CentarTehnikeCrawler()
    stores = crawler.get_all_products(datetime.date.today())
    print(stores[0])
    print(stores[0].items[0])
