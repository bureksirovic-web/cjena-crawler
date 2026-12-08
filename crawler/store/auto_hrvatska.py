import csv
import datetime
import logging
import re
from io import StringIO
from typing import Generator, Optional
from urllib.parse import unquote, urljoin

from bs4 import BeautifulSoup

from crawler.store.models import Store

from .base import BaseCrawler, CrawlerBlocked

logger = logging.getLogger(__name__)


class AutoHrvatskaCrawler(BaseCrawler):
    """
    Crawler for Auto Hrvatska price lists (car dealer, category "auto").

    Auto Hrvatska publishes its price lists as plain CSV files on its
    download subdomain, listed at https://wc.autohrvatska.hr/CjeniciZaWeb/
    (linked from https://www.autohrvatska.hr/cjenici.aspx). Only published
    files are read; product pages are never scraped.

    The daily-updated lists (NN 101/2026) are the ones measured on
    2026-12-08 in these folders:

    - "Cjenik rabljenih vozila" — used vehicles for all sales locations
      ("ZA_SVA_PRODAJNA_MJESTA"), one file per day;
    - "Cjenik vozila i rezervnih dijelova Rijeka" — two file series per day
      for the Rijeka showroom ("Bujanovo 6"): new vehicles (ČAVLE_71) and
      goods/parts (ČAVLE_74).

    The remaining folders (service labor rates, DFSK/EBRO/FORTHING new
    vehicles, the one-off top-level files) are published irregularly, not
    daily, and are out of scope for now (see the lane report).

    The daily files carry NO header row. Their 11 ";"-separated columns are
    the NN 132/2026 shape in the order the chain's own headered export and
    the sibling chain Tokić document (same export system; the file names
    share the "OIB_..._ROBA_<seq>_<date>_<time>.csv" pattern):

        naziv robe;šifra robe;marka robe;neto količina;jedinica mjere;
        maloprodajna cijena;poseban oblik prodaje;cijena za jedinicu mjere;
        barkod;ean barkod;bazna cijena

    Measured on the 2026-11-27 and 2026-12-07 used-vehicle files (470 rows
    each) and the 2026-12-07 Rijeka files: "neto količina" is always "1",
    "jedinica mjere" is "KOM" (vehicles) or "GAR" (goods), the sale flag
    "poseban oblik prodaje" is always "NE", "barkod" is always empty, "ean
    barkod" carries valid EAN-13 codes on some rows, and the three price
    columns ("maloprodajna cijena", "cijena za jedinicu mjere", "bazna
    cijena") are equal on every row that publishes a price. Rows without a
    price (158 of 470 used-vehicle rows: "price on request" vehicles) are
    skipped by the base row handling. No availability column is published,
    so Product.available stays None.
    """

    CHAIN = "auto_hrvatska"
    BASE_URL = "https://wc.autohrvatska.hr"
    INDEX_URL = f"{BASE_URL}/CjeniciZaWeb/"

    # The chain republishes the whole directory on every run; be polite.
    REQUEST_DELAY = 2.0

    # The folders whose files are published daily (measured 2026-12-08:
    # consecutive-day files in both; the service and DFSK folders are not).
    DAILY_FOLDERS = (
        "Cjenik rabljenih vozila",
        "Cjenik vozila i rezervnih dijelova Rijeka",
    )

    # 23035642859_ZA_SVA_PRODAJNA_MJESTA_ROBA_19_20261207_060054.csv
    # 23035642859_PRODAVAONICA_Bujanovo 6_51219_ČAVLE_71_ROBA_19_20261207_060003.csv
    # The time part is 4 digits in the older files and 6 in the newer ones.
    FILE_PATTERN = re.compile(
        r"^(?P<oib>\d{11})_(?P<rest>.+)_ROBA_(?P<seq>\d+)_"
        r"(?P<date>\d{8})_(?P<time>\d{4,6})\.csv$"
    )

    # The positional column layout of the headerless daily files, in the
    # published order (see the class docstring). The names are the chain's
    # own: its headered EBRO export and Tokić's headered files use them.
    COLUMNS = (
        "naziv robe",
        "šifra robe",
        "marka robe",
        "neto količina",
        "jedinica mjere",
        "maloprodajna cijena",
        "poseban oblik prodaje",
        "cijena za jedinicu mjere",
        "barkod",
        "ean barkod",
        "bazna cijena",
    )

    PRICE_MAP = {
        "price": ("maloprodajna cijena", False),
        "unit_price": ("cijena za jedinicu mjere", False),
        "anchor_price": ("bazna cijena", False),
    }

    FIELD_MAP = {
        "product": ("naziv robe", True),
        "product_id": ("šifra robe", True),
        "brand": ("marka robe", False),
        "quantity": ("neto količina", False),
        "unit": ("jedinica mjere", True),
        # "barkod" is published empty; "ean barkod" carries the barcode.
        "barcode": (("ean barkod", "barkod"), False),
        # Not published by Auto Hrvatska.
        "category": ("", False),
    }

    # The DA/NE sale flag (NN 101/2026); it feeds the fake-sale check (#507).
    BOOL_MAP = {
        "on_special": ("poseban oblik prodaje", False),
    }

    REQUIRED_COLUMNS = [
        "naziv robe",
        "šifra robe",
        "jedinica mjere",
        "maloprodajna cijena",
        "cijena za jedinicu mjere",
        "bazna cijena",
        ("ean barkod", "barkod"),
    ]

    OPTIONAL_COLUMNS = [
        "poseban oblik prodaje",
        "neto količina",
        "marka robe",
    ]

    def fix_product_data(self, data: dict) -> dict:
        on_special = data.pop("on_special", None)
        data = super().fix_product_data(data)

        # One price column plus a DA/NE flag: on sale rows the published
        # price is the sale price, and the regular price is not published
        # (the same shape as Tokić since NN 132/2026). Storing the price as
        # both regular and special keeps sale rows in the neutral
        # NO_DISCOUNT state unless a reference contradicts the claim
        # (issue #37); the fake-sale check (#507) reads the flag.
        if on_special and data.get("special_price") is None:
            data["special_price"] = data["price"]

        return data

    def parse_file(self, text: str) -> list:
        """
        Parse a headerless daily price-list file into Product objects.

        The files carry no header row; the columns are positional (see
        :attr:`COLUMNS`). A file that grew a header must publish exactly the
        expected names, otherwise it is a breaking format change and the
        file is abandoned.

        Raises:
            ValueError: If the file is empty, its first data row does not
                carry the expected number of columns, or a header row does
                not match :attr:`COLUMNS`.
        """
        self.check_columns(self.COLUMNS)

        lines = [line for line in text.splitlines() if line.strip()]
        if not lines:
            raise ValueError("Price list file is empty")

        first = [field.strip().lower() for field in lines[0].split(";")]
        if first == list(self.COLUMNS):
            # The chain added the header its own export already uses.
            lines = lines[1:]
            if not lines:
                raise ValueError("Price list file has a header but no rows")
        elif "naziv robe" in first:
            # A header that changed shape is a breaking format change.
            raise ValueError(
                f"Unexpected header {lines[0]!r}; expected {self.COLUMNS}"
            )

        products = []
        n_skipped_no_price = 0
        for index, line in enumerate(lines):
            fields = _split_row(line)
            if index == 0 and len(fields) != len(self.COLUMNS):
                # The format changed; abandon the file instead of guessing.
                raise ValueError(
                    f"Expected {len(self.COLUMNS)} columns, got "
                    f"{len(fields)} in the first data row: {line!r}"
                )
            if len(fields) != len(self.COLUMNS):
                logger.warning(
                    f"{self.CHAIN}: skipping row with {len(fields)} "
                    f"columns instead of {len(self.COLUMNS)}: {line!r}"
                )
                continue

            # Rows with no price in any of the three price columns are
            # "price on request" entries (158 of 470 rows measured on
            # 2026-12-08); skip them without a per-row error log.
            price_indexes = (5, 7, 10)  # price, unit price, base price
            if not any(fields[i].strip() for i in price_indexes):
                n_skipped_no_price += 1
                continue

            try:
                products.append(self.parse_csv_row(dict(zip(self.COLUMNS, fields))))
            except Exception:
                logger.exception(f"Failed to parse row: {line}")
                continue

        if n_skipped_no_price:
            logger.info(
                f"{self.CHAIN}: skipped {n_skipped_no_price} row(s) "
                "without a published price"
            )
        logger.debug(f"Parsed {len(products)} products")
        return products

    def date_and_time_from_name(self, filename: str) -> Optional[tuple]:
        """
        Extract the publication date and time from a file name.

        Returns:
            Tuple of (date, time) or None when the name does not match.
        """
        m = self.FILE_PATTERN.match(filename)
        if m is None:
            return None
        try:
            parsed = datetime.date(
                int(m["date"][:4]), int(m["date"][4:6]), int(m["date"][6:])
            )
        except ValueError:
            return None
        return parsed, m["time"]

    def make_store(self, folder: str, rest: str) -> Store:
        """
        Build the Store identity for one published file from published text.

        Nothing is invented: the name comes from the folder's published name
        and the file name's tokens; address details stay empty when the file
        does not carry them.

        Args:
            folder: The published folder name (e.g. "Cjenik rabljenih vozila").
            rest: The middle part of the file name (the "rest" group of
                :attr:`FILE_PATTERN`).
        """
        if folder == "Cjenik rabljenih vozila":
            # "ZA_SVA_PRODAJNA_MJESTA": one national list covering all
            # sales locations, published on the web.
            return Store(
                chain=self.CHAIN,
                store_id="sva_prodajna_mjesta",
                name="Auto Hrvatska – rabljena vozila (sva prodajna mjesta)",
                store_type="webshop",
                city="",
                street_address="",
                zipcode="",
                items=[],
            )

        if folder == "Cjenik vozila i rezervnih dijelova Rijeka":
            # "PRODAVAONICA_Bujanovo 6_51219_ČAVLE_71": the showroom token
            # and the series token (ČAVLE_71 new vehicles, ČAVLE_74 goods).
            tokens = rest.split("_")
            if tokens[0] == "PRODAVAONICA" and len(tokens) >= 5:
                showroom = tokens[1]
                series = "_".join(
                    part.lower() for part in tokens[-2:]
                )
                series = self.strip_diacritics(series)
                return Store(
                    chain=self.CHAIN,
                    store_id=series,
                    name=f"Auto Hrvatska – prodavaonica {showroom}, Rijeka",
                    store_type="poslovnica",
                    # The city is published in the folder name; the "51219"
                    # token's meaning is not published, so no ZIP is mapped.
                    city="Rijeka",
                    street_address=showroom,
                    zipcode="",
                    items=[],
                )

        # Unknown shape: keep the prices under the published folder name
        # rather than losing them.
        store_id = self.strip_diacritics(rest).lower().replace(" ", "_")
        return Store(
            chain=self.CHAIN,
            store_id=store_id,
            name=f"Auto Hrvatska – {folder}",
            store_type="poslovnica",
            city="",
            street_address="",
            zipcode="",
            items=[],
        )

    def get_index(self, date: datetime.date) -> list[tuple[str, Store]]:
        """
        Return the published CSV URLs for the given date, each with its
        store metadata.

        The directory index is scanned for the daily folders; within a
        folder, files whose name carries the date are collected and, when
        several series publish for the same date, each series contributes
        its latest file (by the time in the name).

        Raises:
            ValueError: If no file for the date is published.
        """
        content = self.fetch_text(self.INDEX_URL)
        soup = BeautifulSoup(content, "html.parser")

        folder_urls: dict[str, str] = {}
        for link in soup.select("a[href]"):
            href = str(link["href"])
            if not href.endswith("/") or href == "/":
                continue
            path = unquote(urljoin(self.INDEX_URL, href))
            for folder in self.DAILY_FOLDERS:
                if path.rstrip("/").endswith(folder):
                    folder_urls[folder] = urljoin(self.INDEX_URL, href)

        missing = [f for f in self.DAILY_FOLDERS if f not in folder_urls]
        if missing:
            logger.warning(
                f"{self.CHAIN}: daily folder(s) not in the index, skipping: "
                f"{missing}"
            )

        results: list[tuple[str, Store]] = []
        available: set[datetime.date] = set()

        for folder in self.DAILY_FOLDERS:
            url = folder_urls.get(folder)
            if url is None:
                continue

            listing = self.fetch_text(url)
            listing_soup = BeautifulSoup(listing, "html.parser")

            # series key -> (time, url); the latest export of a series wins.
            best: dict[str, tuple[str, str]] = {}
            for link in listing_soup.select('a[href$=".csv"]'):
                href = str(link["href"])
                file_name = unquote(href.split("?", 1)[0]).rsplit("/", 1)[-1]
                m = self.FILE_PATTERN.match(file_name)
                if m is None:
                    logger.warning(
                        f"{self.CHAIN}: unexpected file name {file_name!r}"
                    )
                    continue
                dt = self.date_and_time_from_name(file_name)
                if dt is None:
                    continue
                file_date, file_time = dt
                available.add(file_date)
                if file_date != date:
                    continue
                series = m["rest"]
                current = best.get(series)
                if current is None or file_time > current[0]:
                    best[series] = (file_time, urljoin(url, href))

            for series, (_time, file_url) in sorted(best.items()):
                results.append((file_url, self.make_store(folder, series)))

        if not results:
            raise ValueError(
                f"No price list found for {date} "
                f"(available: {[d.isoformat() for d in sorted(available)]})"
            )

        logger.info(f"Found {len(results)} price lists for {date}")
        return results

    def get_store_prices(self, url: str, store: Store) -> Optional[Store]:
        """
        Download and parse one price-list file.

        Returns the store with its products, or None if the download or the
        parsing fails.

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

        try:
            store.items = self.parse_file(text)
        except Exception as e:
            logger.error(f"Failed to parse {url}: {e}", exc_info=True)
            return None

        return store

    def iter_stores(self, date: datetime.date) -> Generator[Store, None, None]:
        try:
            entries = self.get_index(date)
        except CrawlerBlocked as e:
            logger.error(f"Stopping the Auto Hrvatska crawl: {e}")
            return

        for url, store in entries:
            try:
                parsed = self.get_store_prices(url, store)
            except CrawlerBlocked as e:
                logger.error(f"Stopping the Auto Hrvatska crawl: {e}")
                return
            if parsed:
                yield parsed

    def get_all_products(self, date: datetime.date) -> list[Store]:
        """
        Main method to fetch and parse the price lists for the date.

        Raises:
            ValueError: If no price list is found for the date.
        """
        stores = list(self.iter_stores(date))
        if not stores:
            raise ValueError(f"No valid price list found for {date}")
        return stores


def _split_row(line: str) -> list[str]:
    """Split one ";"-separated row.

    The published files carry no quotes (measured 2026-12-08), so a plain
    split is exact; the csv module is used so that a quoted semicolon in a
    future file still parses.
    """
    return next(csv.reader(StringIO(line), delimiter=";"))


if __name__ == "__main__":
    logging.basicConfig(level=logging.DEBUG)
    crawler = AutoHrvatskaCrawler()
    stores = crawler.get_all_products(datetime.date.today())
    for store in stores:
        print(store, len(store.items))