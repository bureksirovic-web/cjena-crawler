import csv
import datetime
import logging
import re
from csv import DictReader
from typing import Generator, Optional
from urllib.parse import quote, unquote, urljoin

from bs4 import BeautifulSoup

from crawler.store.models import Product, Store

from .base import BaseCrawler, CrawlerBlocked

logger = logging.getLogger(__name__)


class InstarCrawler(BaseCrawler):
    """
    Crawler for Instar informatika webshop prices.

    Instar publishes one national webshop CSV per day on the price list page
    at https://www.instar-informatika.hr/Cjenik/, keeping roughly the last 30
    days. The file name encodes the company OIB, the sales channel, the
    registered address, the goods list and the publication date, e.g.
    "64308723629,INTERNET_TRGOVINA,Andrije_Kacica_Miosica_22C_10410_Velika_Gorica,0001,ROBA,21,20261207_0730.csv".
    The file name itself is comma-separated; the CSV inside is semicolon
    separated, UTF-8 with BOM.

    Every row carries the NN 101/2026 fields: name, code, brand, unit, unit
    price, price, the sale flag (PosebniOblikProdaje, DA/NE) with its name
    (NazivPosebnogOblika), the anchor price (SidrenaCijena) with its own date
    (DatumSidreneCijene), the barcode and the availability (Dostupnost).

    The export occasionally breaks a record in two: a bare line feed lands
    inside the row and the continuation starts with the delimiter. Those
    records are rejoined before parsing (see read_csv).
    """

    CHAIN = "instar"
    BASE_URL = "https://www.instar-informatika.hr"
    INDEX_URL = f"{BASE_URL}/Cjenik/"
    REQUEST_DELAY = 2.0  # be polite: at least 2s between requests

    # The date and time at the end of the file name: "...,20261207_0730.csv"
    # (the file name is comma-separated, so the date follows a comma)
    FILE_DATE_PATTERN = re.compile(
        r"[_,](?P<year>\d{4})(?P<month>\d{2})(?P<day>\d{2})_\d{4}\.csv$"
    )

    # "<OIB>,<channel>,<address>,<number>,<list>,<sequence>,<date>_<time>.csv";
    # only the webshop goods list (INTERNET_TRGOVINA / ROBA) is published.
    FILE_PATTERN = re.compile(
        r"^(?P<oib>\d+),(?P<channel>INTERNET_TRGOVINA),(?P<address>[^,]+),"
        r"(?P<number>\d+),(?P<list>ROBA),(?P<sequence>\d+),"
        r"\d{8}_\d{4}\.csv$"
    )

    # Street, ZIP and city at the end of the address part:
    # "Andrije_Kacica_Miosica_22C_10410_Velika_Gorica"
    ADDRESS_PATTERN = re.compile(
        r"^(?P<street>.+) (?P<zipcode>\d{5}) (?P<city>[A-ZŠĐČĆŽ][\w\s-]+)$"
    )

    PRICE_MAP = {
        "price": ("MaloprodajnaCijena", False),
        "unit_price": ("CijenaJedinice", False),
        "anchor_price": ("SidrenaCijena", False),
    }

    FIELD_MAP = {
        "product": ("Naziv", False),
        "product_id": ("Sifra", True),
        "brand": ("Marka", False),
        "quantity": ("", False),  # not published
        "unit": ("JedinicaMjere", False),
        "barcode": ("Barkod", False),
        "category": ("", False),  # not published
        "special_sale_type": ("NazivPosebnogOblika", False),
        # The anchor price date is published per row, not in the header
        "anchor_price_date": ("DatumSidreneCijene", False),
    }

    # PosebniOblikProdaje is a DA/NE flag; the sale name comes from
    # NazivPosebnogOblika. On sale rows the published price is the sale price
    # and the regular price is not published separately (like Bipa), so the
    # flag turns into special_price in fix_product_data.
    BOOL_MAP = {
        "on_special": ("PosebniOblikProdaje", False),
        "available": ("Dostupnost", False),
    }

    REQUIRED_COLUMNS = [
        "Naziv",
        "Sifra",
        "Marka",
        "JedinicaMjere",
        "MaloprodajnaCijena",
        "CijenaJedinice",
        "SidrenaCijena",
        "Barkod",
        "PosebniOblikProdaje",
        "Dostupnost",
    ]

    # Not required by NN 101/2026, so the chain may drop them when it switches.
    OPTIONAL_COLUMNS = [
        "NazivPosebnogOblika",
        "DatumSidreneCijene",
    ]

    # The header states no anchor date; each row has one in
    # DatumSidreneCijene, which parse_anchor_date reads per row.
    ANCHOR_PRICE_DATE = None

    def __init__(self):
        super().__init__()
        self._extra_fields_logged = False

    def parse_store_from_filename(self, filename: str) -> Optional[Store]:
        """
        Extract the webshop store from the file name.

        Args:
            filename: Name of the CSV file with store information

        Returns:
            Store object with parsed store information, or None if parsing fails
        """
        filename = unquote(filename).rsplit("/", 1)[-1]
        logger.debug(f"Parsing store information from filename: {filename}")

        m = self.FILE_PATTERN.match(filename)
        if not m:
            logger.warning(f"Filename doesn't match expected pattern: {filename}")
            return None

        address = m["address"].replace("_", " ")
        am = self.ADDRESS_PATTERN.match(address)
        if not am:
            logger.warning(f"Address doesn't match expected pattern: {address}")
            return None

        store = Store(
            chain=self.CHAIN,
            store_id=m["oib"],
            name=f"Instar {am['city'].title()}",
            store_type="webshop",
            city=am["city"].title(),
            street_address=am["street"].strip(),
            zipcode=am["zipcode"],
            items=[],
        )

        logger.info(
            f"Parsed store: {store.name}, {store.store_type}, {store.city}, "
            f"{store.street_address}, {store.zipcode}"
        )
        return store

    def fix_product_data(self, data: dict) -> dict:
        on_special = data.pop("on_special", None)
        data = super().fix_product_data(data)

        # One price column plus a DA/NE flag: on sale rows the published price
        # is the sale price, and the regular price is not published.
        if on_special:
            data["special_price"] = data["price"]

        return data

    def parse_csv_row(self, row: dict) -> Product:
        # A row with more fields than the header puts the extras under the
        # None key (csv's restkey), which super() can't lowercase. Drop them
        # rather than lose the whole row.
        if None in row:
            if not self._extra_fields_logged:
                self._extra_fields_logged = True
                logger.warning(
                    f"{self.CHAIN}: row has more fields than the header, "
                    "dropping the extras"
                )
            row = {k: v for k, v in row.items() if k is not None}
        return super().parse_csv_row(row)

    def keep_row(self, row: dict[str, str]) -> bool:
        # Rows with no price at all carry nothing to publish; skipping them
        # here keeps them out of the per-row error log in parse_csv.
        price = (row.get("MaloprodajnaCijena") or "").strip()
        unit_price = (row.get("CijenaJedinice") or "").strip()
        anchor = (row.get("SidrenaCijena") or "").strip()
        if not price and not unit_price and not anchor:
            return False
        return True

    def _count_fields(self, line: str, delimiter: str) -> int:
        return len(next(csv.reader([line], delimiter=delimiter)))

    def read_csv(self, text: str, delimiter: str = ","):
        """
        Read the CSV, rejoining records the export broke in two.

        A bare line feed occasionally lands inside a row, and the continuation
        starts with the delimiter, so joining the two raw lines restores the
        original record. A short line followed by something that is not a
        continuation is left as it is: DictReader fills the missing fields
        with None and parse_csv_row handles those.
        """
        lines = text.splitlines()
        if not lines:
            return super().read_csv(text, delimiter=delimiter)

        n_fields = self._count_fields(lines[0], delimiter)
        repaired = [lines[0]]

        buf = ""
        for line in lines[1:]:
            if not buf and not line.startswith(delimiter):
                buf = line
            elif buf and line.startswith(delimiter):
                # Continuation of the broken record
                buf += line
            else:
                # A short line not followed by a continuation: keep it as it
                # is and start a new record
                repaired.append(buf)
                buf = line

            if self._count_fields(buf, delimiter) >= n_fields:
                repaired.append(buf)
                buf = ""

        if buf:
            repaired.append(buf)

        return DictReader(repaired, delimiter=delimiter)

    def date_from_csv_filename(self, filename: str) -> Optional[datetime.date]:
        """Extract the date embedded in a CSV filename, if present."""
        m = self.FILE_DATE_PATTERN.search(filename)
        if not m:
            return None
        try:
            return datetime.date(int(m["year"]), int(m["month"]), int(m["day"]))
        except ValueError:
            return None

    def get_file_url(self, date: datetime.date) -> str:
        """
        Return the URL of the day's webshop CSV from the index page.

        The index links every file still online, for roughly the last 30
        days. If the day has several files, the highest sequence number wins.
        """
        content = self.fetch_text(self.INDEX_URL)
        soup = BeautifulSoup(content, "html.parser")

        best: tuple[int, str] | None = None
        available: set[datetime.date] = set()

        for link in soup.select('a[href$=".csv"]'):
            # Hrefs are percent-encoded; normalize the encoding
            href = quote(unquote(str(link["href"])))
            url = urljoin(self.INDEX_URL, href)
            filename = unquote(url).rsplit("/", 1)[-1]

            file_date = self.date_from_csv_filename(filename)
            if file_date is None:
                logger.debug(f"No date found in CSV link, skipping: {url}")
                continue
            available.add(file_date)

            m = self.FILE_PATTERN.match(filename)
            if not m:
                logger.warning(f"Skipping {filename}: unexpected file name")
                continue
            if file_date != date:
                continue

            sequence = int(m["sequence"])
            if best is None or sequence > best[0]:
                best = (sequence, url)

        if best is None:
            raise ValueError(
                f"No price list found for {date} "
                f"(available: {[d.isoformat() for d in sorted(available)]})"
            )

        logger.info(f"Found price list for {date}: {best[1]}")
        return best[1]

    def get_store_prices(self, url: str) -> Optional[Store]:
        """
        Download and parse the day's CSV price list.

        Returns the store with its products, or None if the store info can't
        be parsed from the filename, the download fails, or the CSV can't be
        parsed.

        Raises:
            CrawlerBlocked: Upstream is refusing our requests.
        """
        store = self.parse_store_from_filename(url)
        if not store:
            logger.warning("Skipping CSV due to store parsing failure")
            return None

        try:
            text = self.fetch_text(url, encodings=["utf-8-sig", "windows-1250"])
        except CrawlerBlocked:
            raise
        except Exception as e:
            logger.error(f"Failed to download {url}: {e}", exc_info=True)
            return None

        headers = text.splitlines()[0] if text else ""
        if "\t" in headers:
            delimiter = "\t"
        elif ";" in headers:
            delimiter = ";"
        elif "," in headers:
            delimiter = ","
        else:
            logger.warning("Unknown delimiter in CSV; ignoring")
            return None

        try:
            store.items = self.parse_csv(text, delimiter=delimiter)
        except Exception as e:
            logger.error(f"Failed to parse {url}: {e}", exc_info=True)
            return None

        return store

    def iter_stores(self, date: datetime.date) -> Generator[Store, None, None]:
        """
        Fetch Instar's webshop price list and yield its one store.

        Args:
            date: The date for which to fetch the price list

        Yields:
            A single Store with the webshop's products.

        Raises:
            ValueError: If no price list is published for the date
        """
        url = self.get_file_url(date)
        store = self.get_store_prices(url)
        if store:
            yield store

    def get_all_products(self, date: datetime.date) -> list[Store]:
        """
        Main method to fetch and parse all products from Instar's price list.

        Args:
            date: The date for which to fetch the price list

        Returns:
            List with the single webshop Store, each containing its products.

        Raises:
            ValueError: If no price list is found or none can be parsed
        """
        stores = list(self.iter_stores(date))
        if not stores:
            raise ValueError(f"No valid price list found for {date}")
        return stores


if __name__ == "__main__":
    logging.basicConfig(level=logging.DEBUG)
    crawler = InstarCrawler()
    stores = crawler.get_all_products(datetime.date.today())
    print(stores[0])
    print(stores[0].items[0])
