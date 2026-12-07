import datetime
import logging
import re
from typing import Optional
from urllib.parse import quote, unquote, urljoin

from bs4 import BeautifulSoup

from crawler.store.models import Store

from .base import BaseCrawler, CrawlerBlocked

logger = logging.getLogger(__name__)


class HgspotCrawler(BaseCrawler):
    """
    Crawler for HGSpot store prices.

    HGSpot publishes daily CSV price lists on its price list page at
    www.hgspot.hr/cjenik, which has two views: "poslovnice" (one file per
    store, plus a service centre) and "webshop" (the online store). The page
    keeps roughly the last 30 days and accepts a ?date=YYYY-MM-DD parameter;
    a date outside the archive silently falls back to the newest file, so the
    date is taken from the file names and checked against the requested one.

    Since 2026-11-25 (NN 132/2026) the files have the columns
    NAZIV PROIZVODA; ŠIFRA; MARKA; MPC; AKCIJA; BARKOD; BAZNA CIJENA,
    separated by ";", UTF-8 with BOM, CRLF line endings, all fields quoted.
    The file names encode the company OIB, the point-of-sale type, the street
    and number, the ZIP code, the city and the date and time, e.g.
    "65553879500_PRODAVAONICA_Avenija_Dubrava_35_10040_Zagreb_-_Dubrava_
    PJ_Zagreb_-_Dubrava_ROBA_1_20261207_1045.csv".

    Until 2026-11-24 the files had the NN 101/2026 columns
    ŠIFRA; BARKOD; NAZIV PROIZVODA; MARKA; CIJENA; AKCIJA; SIDRENA CIJENA,
    and the file names carried only the city, e.g.
    "HGSPOT - Osijek - 20-11-2026 10-45.csv". Both formats are accepted.

    The chain publishes no unit, no unit price, no quantity, no category and
    no availability, so those fields stay empty and `available` stays None
    (issues #507 and #509 depend on what the chain actually publishes).
    """

    CHAIN = "hgspot"
    BASE_URL = "https://www.hgspot.hr"
    INDEX_URL = f"{BASE_URL}/cjenik"

    # Be polite to the retailer: the chain is a small one and the index plus
    # the per-store files all come from the same host.
    REQUEST_DELAY = 2.0

    # New file names (since 2026-11-25):
    # 65553879500_PRODAVAONICA_Avenija_Dubrava_35_10040_Zagreb_-_Dubrava_
    # PJ_Zagreb_-_Dubrava_ROBA_1_20261207_1045.csv
    NEW_FILE_PATTERN = re.compile(
        r"^(?P<oib>\d{11})_"
        r"(?P<type>PRODAVAONICA|SERVIS|WEB_PRODAJA)_"
        r"(?P<street>.+?)_"
        r"(?P<number>\d+)_"
        r"(?P<zipcode>\d{5})_"
        r"(?P<city>.+?)_"
        r"PJ_(?P<pj>.+?)_"
        r"ROBA_\d+_"
        r"(?P<year>\d{4})(?P<month>\d{2})(?P<day>\d{2})_"
        r"\d{4}\.csv$"
    )

    # Old file names (until 2026-11-24): "HGSPOT - Osijek - 20-11-2026 10-45.csv"
    OLD_FILE_PATTERN = re.compile(
        r"^HGSPOT - (?P<place>.+?) - "
        r"(?P<day>\d{2})-(?P<month>\d{2})-(?P<year>\d{4}) "
        r"\d{2}-\d{2}\.csv$"
    )

    # The file types in the new names, mapped to the store type and the
    # store identity. The service centre and the web shop have one file each
    # and keep their fixed identity; stores are identified by their city.
    STORE_TYPES = {
        "PRODAVAONICA": "prodavaonica",
        "SERVIS": "servis",
        "WEB_PRODAJA": "webshop",
    }
    FIXED_IDENTITIES = {
        "SERVIS": ("servis", "HGSpot Servis"),
        "WEB_PRODAJA": ("webshop", "HGSpot Webshop"),
    }

    PRICE_MAP = {
        # "MPC" since 2026-11-25 (NN 132/2026), "CIJENA" before.
        "price": (["MPC", "CIJENA"], True),
        # Not published by the chain; fix_product_data copies the price into it.
        "unit_price": ("", False),
        # Not published; mirrored from the price on AKCIJA rows below.
        "special_price": ("", False),
        # Not published by the chain.
        "best_price_30": ("", False),
        # "BAZNA CIJENA" since 2026-11-25 (NN 132/2026), "SIDRENA CIJENA"
        # before. The headers state no date.
        "anchor_price": (["BAZNA CIJENA", "SIDRENA CIJENA"], False),
    }

    FIELD_MAP = {
        "product": ("NAZIV PROIZVODA", True),
        "product_id": ("ŠIFRA", True),
        "brand": ("MARKA", False),
        # Not published by the chain.
        "quantity": ("", False),
        "unit": ("", False),
        "barcode": ("BARKOD", False),
        # Not published by the chain.
        "category": ("", False),
    }

    # AKCIJA is the sale flag (DA/NE). There is no separate special price and
    # no name for the form of sale, so special_sale_type is left unmapped.
    BOOL_MAP = {
        "on_special": ("AKCIJA", False),
    }

    # Without the AKCIJA flag, sale prices would pass as regular prices.
    REQUIRED_COLUMNS = [
        ["MPC", "CIJENA"],
        ["BAZNA CIJENA", "SIDRENA CIJENA"],
        "NAZIV PROIZVODA",
        "ŠIFRA",
        "MARKA",
        "AKCIJA",
        "BARKOD",
    ]

    # The chain publishes no other columns; NN 101/2026 also asks for the unit
    # and the unit price, which HGSpot leaves out. If it adds them, they are
    # read from the maps above once the columns are declared here.
    OPTIONAL_COLUMNS: list = []

    # The "BAZNA CIJENA" / "SIDRENA CIJENA" headers state no date. NN 132/2026
    # sets the reference date per product category: 2.5.2025 for food, drink,
    # cosmetics, cleaning and household goods, and 10.9.2026 for everything
    # else. HGSpot sells electronics and computer goods, so "ostala roba"
    # applies; the same date Gavranović, another tech chain, publishes in its
    # column headers.
    ANCHOR_PRICE_DATE = datetime.date(2026, 9, 10)

    def fix_product_data(self, data: dict) -> dict:
        on_special = data.pop("on_special", None)
        data = super().fix_product_data(data)

        # The chain publishes one price column plus the AKCIJA flag, without a
        # separate sale price. On sale rows the published price is the sale
        # price, so mirror it into special_price to keep the "on sale" signal
        # (the same shape as Konzum and Tisak, issue #37). The regular price
        # before the sale is not published.
        if on_special and data.get("special_price") is None:
            data["special_price"] = data["price"]

        return data

    def store_identity(self, file_type: str, location: str) -> tuple[str, str, str]:
        """
        The store type, store ID and store name for a file.

        The service centre and the web shop have one file each and keep a
        fixed identity. Stores are identified by the PJ field of the file
        name, the chain's label for the location: the chain publishes no
        store codes, and the PJ label is the part of the file name that stays
        the same across the 2026-11-24 name change (it matches the city the
        old names carried, e.g. "Split_-_Sucidar" for "Split Sućidar").

        Args:
            file_type: One of the STORE_TYPES keys.
            location: The PJ field, with underscores instead of spaces.

        Returns:
            Tuple of (store_type, store_id, store_name)
        """
        store_type = self.STORE_TYPES[file_type]

        fixed = self.FIXED_IDENTITIES.get(file_type)
        if fixed:
            return store_type, *fixed

        location = location.replace("_", " ")
        return store_type, self.slug(location), f"HGSpot {location}"

    @staticmethod
    def slug(text: str) -> str:
        """Lowercase, diacritic-free identifier for a store or city."""
        text = BaseCrawler.strip_diacritics(text).lower()
        return re.sub(r"[^a-z0-9]+", "_", text).strip("_")

    def parse_store_from_filename(self, filename: str) -> Optional[Store]:
        """
        Build the store from a file name, or None if it matches no pattern.

        Args:
            filename: Base name of the CSV file.

        Returns:
            Store with its identity and empty items, or None.
        """
        m = self.NEW_FILE_PATTERN.match(filename)
        if m:
            street = m["street"].replace("_", " ")
            city = m["city"].replace("_", " ")
            store_type, store_id, name = self.store_identity(m["type"], m["pj"])
            return Store(
                chain=self.CHAIN,
                store_id=store_id,
                name=name,
                store_type=store_type,
                city=city,
                street_address=f"{street} {m['number']}",
                zipcode=m["zipcode"],
                items=[],
            )

        m = self.OLD_FILE_PATTERN.match(filename)
        if m:
            place = m["place"]
            if place.lower() == "webshop":
                store_type, store_id, name, city = (
                    "webshop",
                    "webshop",
                    "HGSpot Webshop",
                    "",
                )
            elif place.lower() == "servis":
                store_type, store_id, name, city = (
                    "servis",
                    "servis",
                    "HGSpot Servis",
                    "",
                )
            else:
                store_type = "prodavaonica"
                store_id = self.slug(place)
                name = f"HGSpot {place}"
                city = place
            return Store(
                chain=self.CHAIN,
                store_id=store_id,
                name=name,
                store_type=store_type,
                city=city,
                street_address="",
                zipcode="",
                items=[],
            )

        logger.warning(f"File name doesn't match any known pattern: {filename}")
        return None

    def date_from_filename(self, filename: str) -> Optional[datetime.date]:
        """Extract the date embedded in a file name, if present.

        A full URL is accepted; only its last path component is matched.
        """
        filename = unquote(filename).rsplit("/", 1)[-1]
        m = self.NEW_FILE_PATTERN.search(filename)
        if m:
            return self._safe_date(m)
        m = self.OLD_FILE_PATTERN.search(filename)
        if m:
            return self._safe_date(m)
        return None

    @staticmethod
    def _safe_date(m: re.Match) -> Optional[datetime.date]:
        try:
            return datetime.date(int(m["year"]), int(m["month"]), int(m["day"]))
        except ValueError:
            return None

    def get_index(self, date: datetime.date) -> list[str]:
        """
        Return the URLs of all CSV files for the given date.

        The price list page links the files of the two views separately, for
        roughly the last 30 days. A date outside the archive silently falls
        back to the newest file, so the date in the file names is checked
        against the requested one.

        Raises:
            ValueError: If no file for the date is published.
        """
        urls: list[str] = []
        seen: set[str] = set()
        available: set[datetime.date] = set()

        for view in ("poslovnice", "webshop"):
            index_url = f"{self.INDEX_URL}?view={view}&date={date:%Y-%m-%d}"
            content = self.fetch_text(index_url)
            soup = BeautifulSoup(content, "html.parser")

            for link in soup.select('a[href$=".csv"]'):
                # Hrefs contain raw spaces and diacritics; normalize the
                # encoding, as Lidl does. The safe characters keep absolute
                # URLs absolute, so urljoin doesn't treat them as relative.
                href = quote(unquote(str(link["href"])), safe=":/")
                url = urljoin(self.INDEX_URL, href)
                if url in seen:
                    continue
                seen.add(url)

                file_date = self.date_from_filename(unquote(href))
                if file_date is None:
                    logger.debug(f"No date found in CSV link, skipping: {url}")
                    continue

                available.add(file_date)
                if file_date == date:
                    urls.append(url)

        if not urls:
            # A date outside the archive falls back to the newest file, so
            # many undated or wrong-date links mean the format or the archive
            # changed again.
            raise ValueError(
                f"No price list found for {date} "
                f"(available: {[d.isoformat() for d in sorted(available)]})"
            )

        logger.info(f"Found {len(urls)} price lists for {date}")
        return urls

    def get_store_prices(self, url: str) -> Optional[Store]:
        """
        Download and parse a single store's CSV price list.

        Returns the store with its products, or None if the store info can't
        be parsed from the file name, the download fails, or the CSV can't be
        parsed.

        Raises:
            CrawlerBlocked: Upstream is refusing our requests.
        """
        filename = unquote(url).rsplit("/", 1)[-1]
        store = self.parse_store_from_filename(filename)
        if not store:
            logger.warning(f"Skipping CSV {filename} due to store parsing failure")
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
            logger.warning(f"Unknown delimiter in CSV: {filename}; ignoring")
            return None

        try:
            store.items = self.parse_csv(text, delimiter=delimiter)
        except Exception as e:
            logger.error(f"Failed to parse {url}: {e}", exc_info=True)
            return None

        return store

    def iter_stores(self, date: datetime.date):
        """
        Yield the chain's stores for the date, one at a time.

        A file that fails to download or parse is logged and skipped; the
        other stores are kept. A block ends the chain, as CrawlerBlocked
        documents.
        """
        for url in self.get_index(date):
            try:
                store = self.get_store_prices(url)
            except CrawlerBlocked:
                raise
            except Exception as e:
                logger.error(f"Error processing {url}: {e}", exc_info=True)
                continue
            if store:
                yield store


if __name__ == "__main__":
    logging.basicConfig(level=logging.DEBUG)
    crawler = HgspotCrawler()
    stores = crawler.get_all_products(datetime.date.today())
    print(f"Found {len(stores)} stores")
    for store in stores:
        print(f"  {store.name} ({store.store_id}): {len(store.items)} products")
    if stores and stores[0].items:
        print(f"  Sample product: {stores[0].items[0]}")
