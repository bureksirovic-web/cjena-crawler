import datetime
import logging
import re
from urllib.parse import parse_qs, urlsplit

from bs4 import BeautifulSoup

from crawler.store.models import Store

from .base import BaseCrawler, CrawlerBlocked

logger = logging.getLogger(__name__)


class LjekarneSrceCrawler(BaseCrawler):
    """
    Crawler for Ljekarne Srce (Osijek pharmacy chain) prices.

    Ljekarne Srce publishes daily price lists as CSV downloads on
    https://ljekarne-srce.hr/cjenici-u-csv-formatu/, one file per store
    per day plus a services file for some stores. NN 101/2026 requires
    pharmacies to publish daily price lists of non-prescription goods;
    the site serves the published files directly (a WordPress
    admin-post.php download endpoint), so no product pages are scraped.

    The index page is a table: one row per (store, file type, date).
    Each row carries the store name and address in spans
    (.objava-csv-cjenika-naziv / .objava-csv-cjenika-adresa) and one
    download link whose text is the file name, e.g.
    "51944919663_CENTAR_TRG-A-STARCEVICA-7-31000-OSIJEK_001_ROBA_001_
    20261207_0830.CSV" (OIB, address slug, store number, file type,
    export counter, date, time). The page keeps roughly the last six
    days per store; the wanted date is matched against the file name.

    Only the goods files (vrsta=ROBA) are read. The services files
    (vrsta=USLUGA) publish a different, four-column shape without a
    product code ("TERENSKI RAD", "TESTIRANJE ..."); like Prima Pharme,
    Pevex, Mueller and Tisak, the chain's services lists are not
    product lists and are skipped.

    The CSV is UTF-8 (no BOM), CRLF, ";" delimiter, dot decimal prices.
    Columns: naziv, sifra, marka, neto_kolicina, jedinica_mjere,
    maloprodajna_cijena, poseban_oblik_prodaje,
    cijena_za_jedinicu_mjere, barkod, ean_barkod, bazna_cijena.
    "bazna_cijena" is the NN 132/2026 base (anchor) price; the header
    states no reference date, so ANCHOR_PRICE_DATE stays None.
    "poseban_oblik_prodaje" is the NN 101/2026 sale flag (DA/NE shape);
    the column exists but the chain publishes it empty so far. No
    availability column is published. "ean_barkod" duplicates "barkod"
    wherever both are present, so only "barkod" is mapped.

    Rows with a price of 0 are not for sale (the chain publishes them
    without a price); they are skipped, the same way Prima Pharme skips
    bundled free items.
    """

    CHAIN = "ljekarne_srce"
    BASE_URL = "https://ljekarne-srce.hr"
    INDEX_URL = f"{BASE_URL}/cjenici-u-csv-formatu/"

    # Polite to the retailer: at least two seconds between requests.
    REQUEST_DELAY = 2.0

    # The file name ends with "_YYYYMMDD_HHMM.CSV"; the date selects the
    # daily file for a store.
    FILE_DATE_PATTERN = re.compile(r"_(\d{8})_\d{4}\.CSV$", re.IGNORECASE)
    # The address slug in the file name carries the postcode, e.g.
    # "..._31000-OSIJEK_..."; the page itself does not state it.
    FILE_ZIPCODE_PATTERN = re.compile(r"-(\d{5})-")

    PRICE_MAP = {
        "price": ("maloprodajna_cijena", False),
        "unit_price": ("cijena_za_jedinicu_mjere", False),
        "anchor_price": ("bazna_cijena", False),
    }

    FIELD_MAP = {
        "product": ("naziv", True),
        "product_id": ("sifra", True),
        "brand": ("marka", False),
        "quantity": ("neto_kolicina", False),
        "unit": ("jedinica_mjere", False),
        "barcode": ("barkod", False),
        "category": ("", False),  # not published
    }

    # "poseban_oblik_prodaje" is the NN 101/2026 sale flag (DA/NE); it
    # feeds the fake-sale check (#507). The chain publishes no
    # availability column today, so #509 has nothing to read yet; the
    # flag column is optional so a change there does not abandon files.
    BOOL_MAP = {
        "on_special": ("poseban_oblik_prodaje", False),
    }

    REQUIRED_COLUMNS = [
        "naziv",
        "sifra",
        "marka",
        "maloprodajna_cijena",
        "cijena_za_jedinicu_mjere",
        "bazna_cijena",
        "barkod",
    ]

    # Not required by NN 101/2026, so the chain may drop them when it
    # switches; a warning beats abandoning the file.
    OPTIONAL_COLUMNS = [
        "neto_kolicina",
        "jedinica_mjere",
        "poseban_oblik_prodaje",
        "ean_barkod",
    ]

    def get_index(self, date: datetime.date) -> list[tuple[str, Store]]:
        """
        Return (download URL, store) pairs for the date's goods files.

        The store metadata (name, address, postcode) comes from the index
        page row, not from the file name: the page states the address in
        full ("Trg Ante Starčevića 7, Osijek"), the file name only a
        diacritic-free slug. The store number (filijala) is the store ID.

        Raises:
            ValueError: If no goods file for the date is linked.
        """
        day = f"{date:%Y%m%d}"
        content = self.fetch_text(self.INDEX_URL)
        soup = BeautifulSoup(content, "html.parser")

        entries: list[tuple[str, Store]] = []
        available: set[str] = set()

        for row in soup.select("tr"):
            link = row.select_one("a.objava-csv-cjenika-link")
            if link is None or not link.has_attr("href"):
                continue

            href = str(link["href"])
            query = parse_qs(urlsplit(href).query)
            vrsta = (query.get("vrsta") or [""])[0]
            if vrsta != "ROBA":
                # The services file ("USLUGA") is not a product list.
                continue

            filename = link.get_text(strip=True)
            m = self.FILE_DATE_PATTERN.search(filename)
            if m is None:
                logger.warning(f"Skipping {filename}: no date in file name")
                continue
            file_day = m.group(1)
            available.add(file_day)
            if file_day != day:
                continue

            store = self._store_from_row(
                row, (query.get("filijala") or [""])[0], filename
            )
            if store is None:
                continue
            entries.append((href, store))

        if not entries:
            raise ValueError(
                f"No price list found for {date} "
                f"(available: {sorted(available, reverse=True)})"
            )

        logger.info(f"Found {len(entries)} Ljekarne Srce price list(s) for {date}")
        return entries

    def _store_from_row(self, row, filijala: str, filename: str) -> Store | None:
        """
        Build the store from its index-page row.

        Args:
            row: The table row holding the download link.
            filijala: The store number from the link query.
            filename: The file name from the link text; only the postcode
                is taken from it.

        Returns:
            Store without products, or None when the row carries no name.
        """
        name_el = row.select_one(".objava-csv-cjenika-naziv")
        if name_el is None:
            logger.warning(f"Store row has no name, skipping: {filename}")
            return None

        address_el = row.select_one(".objava-csv-cjenika-adresa")
        address = address_el.get_text(strip=True) if address_el else ""
        # "Trg Ante Starčevića 7, Osijek" -> street, city
        street, _, city = address.rpartition(",")
        if not street:
            street, city = "", address

        zipcode_m = self.FILE_ZIPCODE_PATTERN.search(filename)
        zipcode = zipcode_m.group(1) if zipcode_m else ""

        return Store(
            chain=self.CHAIN,
            store_id=filijala,
            name=name_el.get_text(strip=True),
            store_type="pharmacy",
            city=city.strip(),
            street_address=street.strip(),
            zipcode=zipcode,
        )

    def iter_stores(self, date: datetime.date):
        """
        Yield the chain's stores for the date, each one when it is complete.

        Raises:
            CrawlerBlocked: Upstream is refusing our requests.
        """
        try:
            entries = self.get_index(date)
        except ValueError as e:
            # No file for the date is a normal gap, not a format break.
            logger.info(f"No Ljekarne Srce price list for {date}: {e}")
            return

        for url, store in entries:
            try:
                # UTF-8 without BOM today; utf-8-sig also reads a BOM if
                # the chain ever adds one.
                text = self.fetch_text(url, encodings=["utf-8-sig"])
            except CrawlerBlocked:
                raise
            except Exception as e:
                logger.error(f"Failed to download {url}: {e}", exc_info=True)
                continue

            # NN 101/2026 fixes the CSV delimiter to ";". A file that
            # changed it fails loudly in check_columns rather than
            # parsing as one column.
            store.items = self.parse_csv(text, delimiter=";")
            logger.info(f"Ljekarne Srce {store.name}: {len(store.items)} products")
            yield store

    def get_all_products(self, date: datetime.date) -> list[Store]:
        """All stores for the date, for tests and __main__ blocks."""
        return list(self.iter_stores(date))

    def keep_row(self, row: dict[str, str]) -> bool:
        # Rows the chain publishes without a price (0.00) are not for
        # sale; skipping them keeps them out of the per-row error log.
        if self.parse_price(row.get("maloprodajna_cijena"), required=False) == 0:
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
        # The chain publishes the flag empty so far, so this branch is
        # armed but dormant.
        if on_special and data.get("special_price") is None:
            data["special_price"] = data["price"]

        return data


if __name__ == "__main__":
    logging.basicConfig(level=logging.DEBUG)
    crawler = LjekarneSrceCrawler()
    stores = crawler.get_all_products(datetime.date.today())
    print(stores[0])
    print(stores[0].items[0])
