import datetime
import logging
import re
from typing import Optional
from urllib.parse import unquote, urljoin

from bs4 import BeautifulSoup

from crawler.store.models import Store

from .base import BaseCrawler, CrawlerBlocked

logger = logging.getLogger(__name__)


class PrimaPharmeCrawler(BaseCrawler):
    """
    Crawler for Prima Pharme (Prima Farmacia, webshop) prices.

    Prima Farmacia publishes one products CSV per day on the price list
    page https://ljekarne-prima-farmacia.hr/cjenik-proizvoda/, keeping
    roughly the last six days as direct links (older dates are behind
    ?archive_page=N pagination). NN 101/2026 requires pharmacies to
    publish daily price lists of non-prescription goods; the site serves
    the published files directly, so no product pages are scraped.

    The page links two files per export counter, "proizvodi-..." (the
    products list, the only one this crawler reads) and "usluge-..." (a
    services list). The file names carry the store's address and the
    export date and time, e.g.
    "proizvodi-webshop-hrvatskih-velikana-19-21276-vrgorac-web-59-20261207T011617.csv";
    the links point at hashed directories under /upload_data/. The
    address in the file name is the chain's registered seat (Hrvatskih
    velikana 19, 21276 Vrgorac, OIB 55199637900): the webshop is the
    chain's only store and serves the whole country. The address is
    parsed from the file name rather than hardcoded, so a second store
    location would be picked up if the chain ever publishes one.

    The CSV uses the NN 132/2026 shape: UTF-8 with BOM, ";" delimiter,
    one price column plus a DA/NE sale flag and the name of the special
    form of sale ("Snižena cijena"), without a separate sale price
    column. The anchor price column "sidrena_cijena" states no reference
    date, so ANCHOR_PRICE_DATE stays None rather than guessing one.

    Rows with a price of 0 are free items the chain bundles with a
    purchase ("GRATIS", "poklon pri kupnji"); they are not for sale and
    are skipped, the same way Bipa skips testers and coupons.
    """

    CHAIN = "prima_pharme"
    BASE_URL = "https://ljekarne-prima-farmacia.hr"
    INDEX_URL = f"{BASE_URL}/cjenik-proizvoda/"

    # Polite to the retailer: at least two seconds between requests.
    REQUEST_DELAY = 2.0

    # The page shows six files per page; older dates are behind pagination.
    # Three pages reach back 18 days, plenty for daily and catch-up runs.
    MAX_INDEX_PAGES = 3

    # proizvodi-webshop-hrvatskih-velikana-19-21276-vrgorac-web-59-20261207T011617.csv
    # The number before the date is an export counter; the date and time
    # after it identify the daily file. The street name may contain
    # hyphens, so the address parts are matched from the end backwards.
    FILE_PATTERN = re.compile(
        r"^proizvodi-webshop-"
        r"(?P<street>.+)-(?P<number>\d+)"
        r"-(?P<zipcode>\d{5})-(?P<city>[a-zšđčćž]+)"
        r"-web-(?P<counter>\d+)-(?P<date>\d{8})T(?P<time>\d{6})\.csv$"
    )
    # Fallback when the address part does not match: the date still picks
    # the file, the store keeps empty details rather than losing the prices.
    DATE_PATTERN = re.compile(r"-(\d{8})T(\d{6})\.csv$")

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
    # fixes 2.5.2025 for cosmetics and household goods and 10.9.2026 for
    # the rest, but the chain's compliance with those dates is not
    # verifiable from the file, so the date stays empty rather than
    # guessed (see base.BaseCrawler.ANCHOR_PRICE_DATE).

    def __init__(self):
        super().__init__()
        self._skipped_zero_price = 0

    def parse_store_from_filename(self, filename: str) -> Optional[Store]:
        """
        Build the store from the address encoded in the CSV file name.

        Args:
            filename: Name of the CSV file, e.g.
                "proizvodi-webshop-hrvatskih-velikana-19-21276-vrgorac-web-59-20261207T011617.csv"

        Returns:
            Store with the address parts from the file name, or None when
            the file name does not match at all.
        """
        m = self.FILE_PATTERN.match(filename)
        if m is None:
            logger.warning(
                f"File name has no parseable address, using empty store "
                f"details: {filename}"
            )
            return None

        street = m["street"].replace("-", " ").title()
        number = m["number"]
        city = m["city"].title()
        zipcode = m["zipcode"]

        # The address slug identifies the location; the export counter
        # changes daily, so it is not part of the store ID.
        store_id = f"{m['street']}-{number}-{zipcode}-{m['city']}"

        return Store(
            chain=self.CHAIN,
            store_id=store_id,
            name=f"Prima Farmacia {city}",
            store_type="webshop",
            city=city,
            street_address=f"{street} {number}",
            zipcode=zipcode,
        )

    def get_index(self, date: datetime.date) -> list[str]:
        """
        Return the URLs of the products CSV files for the given date.

        The price list page links the daily CSVs directly, products and
        services lists alike; only the "proizvodi-" files are read. The
        date is taken from the file name. When several products files
        exist for the date, the latest export wins. Older dates are
        behind ?archive_page=N pagination, which is walked up to
        MAX_INDEX_PAGES deep.

        Raises:
            ValueError: If no products file for the date is linked.
        """
        day = f"{date:%Y%m%d}"
        best: dict[str, tuple[str, str]] = {}  # store_id -> (export_time, url)
        available: set[str] = set()

        for page in range(1, self.MAX_INDEX_PAGES + 1):
            url = (
                self.INDEX_URL if page == 1 else f"{self.INDEX_URL}?archive_page={page}"
            )
            content = self.fetch_text(url)
            soup = BeautifulSoup(content, "html.parser")

            page_dates: set[str] = set()
            for link in soup.select('a[href$=".csv"]'):
                href = urljoin(url, str(link["href"]))
                filename = unquote(href.rsplit("/", 1)[-1])
                if not filename.startswith("proizvodi-"):
                    # The services list ("usluge-...") is not a product list
                    continue
                m = self.DATE_PATTERN.search(filename)
                if m is None:
                    logger.warning(f"Skipping {filename}: unexpected file name")
                    continue

                file_day, export_time = m.groups()
                page_dates.add(file_day)
                available.add(file_day)
                if file_day != day:
                    continue

                store = self.parse_store_from_filename(filename)
                store_id = store.store_id if store else filename
                # A later export for the same day and store replaces the
                # earlier one.
                if store_id not in best or export_time > best[store_id][0]:
                    best[store_id] = (export_time, href)

            # Pages go back in time. Stop when this page is entirely older
            # than the wanted date (the date would be on an earlier page),
            # or when the page straddles the date and the date is not on
            # it — found, or genuinely not published. A found date needs no
            # further page: later pages only hold older dates.
            if not page_dates:
                break
            if max(page_dates) < day:
                break
            if min(page_dates) < day:
                break
            if best:
                break

        if not best:
            raise ValueError(
                f"No price list found for {date} "
                f"(available: {sorted(available, reverse=True)})"
            )

        logger.info(f"Found {len(best)} Prima Pharme products list(s) for {date}")
        return [url for _, url in best.values()]

    def iter_stores(self, date: datetime.date):
        """
        Yield the chain's stores for the date, each one when it is complete.

        Raises:
            CrawlerBlocked: Upstream is refusing our requests.
        """
        try:
            urls = self.get_index(date)
        except ValueError as e:
            # No file for the date is a normal gap, not a format break.
            logger.info(f"No Prima Pharme price list for {date}: {e}")
            return

        for url in urls:
            try:
                text = self.fetch_text(url, encodings=["utf-8-sig"])
            except CrawlerBlocked:
                raise
            except Exception as e:
                logger.error(f"Failed to download {url}: {e}", exc_info=True)
                continue

            filename = unquote(url.rsplit("/", 1)[-1])
            store = self.parse_store_from_filename(filename)
            if store is None:
                # The date still selects the file; keep the prices with
                # empty store details rather than losing the day.
                store = Store(
                    chain=self.CHAIN,
                    store_id="webshop",
                    name="Prima Farmacia webshop",
                    store_type="webshop",
                    city="",
                    street_address="",
                )

            # NN 132/2026 fixes the CSV delimiter to ";". A file that
            # changed it fails loudly in check_columns rather than
            # parsing as one column.
            store.items = self.parse_csv(text, delimiter=";")
            logger.info(f"Prima Pharme {store.name}: {len(store.items)} products")
            yield store

        if self._skipped_zero_price:
            logger.info(
                f"Prima Pharme: skipped {self._skipped_zero_price} row(s) "
                "with price 0 (free items bundled with a purchase)"
            )

    def get_all_products(self, date: datetime.date) -> list[Store]:
        """All stores for the date, for tests and __main__ blocks."""
        return list(self.iter_stores(date))

    def keep_row(self, row: dict[str, str]) -> bool:
        # Free items the chain bundles with a purchase ("GRATIS",
        # "poklon pri kupnji") carry price 0 and are not for sale.
        if self.parse_price(row.get("maloprodajna_cijena"), required=False) == 0:
            self._skipped_zero_price += 1
            return False
        return True

    def fix_product_data(self, data: dict) -> dict:
        on_special = data.pop("on_special", None)
        data = super().fix_product_data(data)

        # One price column plus a DA/NE flag: on sale rows the published
        # price is the sale price, and the regular price is not published.
        # Storing the price as both regular and special keeps sale rows in
        # the neutral NO_DISCOUNT state unless a reference contradicts the
        # claim (issue #37); the fake-sale check (#507) reads the flag.
        on_sale = on_special or data.get("special_sale_type")
        if on_sale and data.get("special_price") is None:
            data["special_price"] = data["price"]

        return data


if __name__ == "__main__":
    logging.basicConfig(level=logging.DEBUG)
    crawler = PrimaPharmeCrawler()
    stores = crawler.get_all_products(datetime.date.today())
    print(stores[0])
    print(stores[0].items[0])
