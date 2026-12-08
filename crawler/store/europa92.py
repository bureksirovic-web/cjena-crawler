import datetime
import logging
import re
from collections import Counter
from typing import Generator
from urllib.parse import parse_qs, urljoin, urlsplit

from bs4 import BeautifulSoup

from crawler.store.cities import normalize_city
from crawler.store.models import Store

from .base import BaseCrawler, CrawlerBlocked

logger = logging.getLogger(__name__)


class Europa92Crawler(BaseCrawler):
    """
    Crawler for Europa 92 (fashion) store prices.

    Europa 92 publishes one CSV per store per day on the public price-list
    directory https://objavacjenika.biz/Europa92 (verified reachable
    2026-12-08, HTTP 200). The directory page lists the last 13 days; each
    row links the store's file download:

        /Europa92/cjenik.csv?prod=<store id>&datum=<YYYY-MM-DD>&tip=roba|usluga

    Only published files are read; product pages are never scraped.

    The page carries one row per store per tip. The "roba" (goods) files
    are the price lists; the "usluga" (services) twin has 4 columns and a
    handful of rows (delivery fee, gift cards, loyalty discount) and is
    skipped, as in Emmezeta and Intersport.

    The roba CSVs are UTF-8 with BOM, ";" delimited, CRLF, 11 columns:

        Naziv;Sifra;Marka;NetoKolicina;JM;Cijena;Prilika;CijenaJediniceMjere;Barkod;EANBarkod;BaznaCijena

    Semantics decided from the real files (measured 2026-12-08 on two
    complete stores of 2026-12-07, 12,422 and 22,636 rows) and repo
    convention:

    * The current price is "Cijena".
    * The sale flag is "Prilika", mapped to on_special; it is empty on
      every measured row, but when set the published price is the sale
      price and it is mirrored into special_price to keep the "on sale"
      signal for the fake-sale checks (issue #507), as in Emmezeta.
    * The anchor price is "BaznaCijena" (NN 101/2026): on sale rows it is
      the pre-sale regular price (above Cijena on ~11% of the measured
      rows), on the others it equals the current price. No column states
      its date, so ANCHOR_PRICE_DATE stays None rather than guessing.
    * Availability is not published: `available` stays None and is never
      read as "unavailable" (NN 101/2026, issue #509).
    * "CijenaJediniceMjere" (unit price) is published empty on every
      measured row; the base fallback unit_price = price applies.
    * "Barkod" and "EANBarkod" carry the same value on every measured
      row; Barkod is the primary, EANBarkod an alternative spelling.
    * Artifact rows (loyalty cards, gift bags, display mannequins)
      publish a 0,00 price with no unit price (5 of 12,422 and 7 of
      22,636 rows); keep_row drops them before they can log a warning
      per row (Intersport pattern). The 22,636-row file also carries 3
      malformed rows: two with an empty Naziv and nothing else (empty
      price column, dropped by keep_row) and one with an empty Sifra at
      a real price, which the required-field check drops with its log
      line; and one 9-field row missing the last two columns, which
      parses without an anchor price.

    Store identity: the "prod" parameter is the store id, stable across
    all 13 days listed on 2026-12-08. The page also publishes each
    store's name and the file name, which carries the address
    (OIB_Prodavaonica_<address>_<code>_<tip>_<batch>_<date>_<time>.csv);
    the city and street are parsed from it. The chain publishes no
    coordinates; they stay None (issue #93).
    """

    CHAIN = "europa92"
    BASE_URL = "https://objavacjenika.biz"
    INDEX_URL = "https://objavacjenika.biz/Europa92"

    # The file-name tail is <code>_<tip>_<batch>_<YYYYMMDD>_<HHMM>.csv;
    # the code is "POSL<n>" for physical stores and the bare store id for
    # the webshop and a few others (measured 2026-12-08 on all 40 stores).
    CODE_TOKEN = re.compile(r"(?:POSL)?\d+")

    # Politeness: at most one request per ~1 s towards the directory host.
    REQUEST_DELAY = 1.0

    PRICE_MAP = {
        "price": ("Cijena", False),
        "unit_price": ("CijenaJediniceMjere", False),
        # The NN 101/2026 anchor column, published on every measured row.
        "anchor_price": ("BaznaCijena", False),
    }

    FIELD_MAP = {
        "product": ("Naziv", True),
        "product_id": ("Sifra", True),
        # The brand is empty on many rows, but the column is published.
        "brand": ("Marka", False),
        # "NetoKolicina" is published empty on every measured row.
        "quantity": ("NetoKolicina", False),
        "unit": ("JM", False),
        # Barkod and EANBarkod carry the same value on every measured
        # row; Barkod is the primary, EANBarkod the alternative spelling
        # used if the chain ever drops Barkod.
        "barcode": (["Barkod", "EANBarkod"], False),
        # The chain publishes no category.
        "category": ("", False),
    }

    # Empty on every measured row; a DA/1/true token would set it. There
    # is no separate special price and no name for the sale.
    BOOL_MAP = {
        "on_special": ("Prilika", False),
    }

    # Without the anchor and the sale flag, sale prices would pass as
    # regular prices and the NN reference would be lost.
    REQUIRED_COLUMNS = [
        "Naziv",
        "Sifra",
        "Marka",
        "JM",
        "Cijena",
        "Prilika",
        "Barkod",
        "BaznaCijena",
    ]

    # The chain may drop these; parsing continues without them.
    OPTIONAL_COLUMNS = [
        "NetoKolicina",
        "CijenaJediniceMjere",
        "EANBarkod",
    ]

    # No column states the date of the anchor price.
    ANCHOR_PRICE_DATE = None

    def __init__(self):
        super().__init__()
        self._skipped_no_price = 0

    def get_store_files(self, date: datetime.date) -> dict[str, tuple[str, str, str]]:
        """
        Find the goods CSV of each store for the date on the directory page.

        The usluga (services) files do not match tip=roba and are skipped;
        the page keeps 13 days of files, so the datum parameter filters
        them. A store listed twice for the same day keeps its first entry.

        Args:
            date: The date of the price lists

        Returns:
            Store id -> (download URL, store name, file name)

        Raises:
            ValueError: If the date has no price lists on the page
        """
        content = self.fetch_text(self.INDEX_URL)
        soup = BeautifulSoup(content, "html.parser")

        expected = date.isoformat()
        files: dict[str, tuple[str, str, str]] = {}
        listed_per_date: Counter[str] = Counter()

        for row in soup.select("div.row"):
            prod_el = row.select_one("div.prod")
            tip_el = row.select_one("div.tip")
            link_el = row.select_one("a.dl[href]")
            if prod_el is None or tip_el is None or link_el is None:
                continue

            tip = tip_el.get_text(strip=True)
            href = str(link_el["href"])
            params = parse_qs(urlsplit(href).query)
            file_date = params.get("datum", [""])[0]

            if tip == "roba":
                listed_per_date[file_date] += 1

            if tip != "roba" or file_date != expected:
                continue

            store_id = prod_el.get_text(strip=True)
            if store_id in files:
                logger.info(
                    f"Europa 92 store {store_id} listed twice for {date}; "
                    "keeping the first entry"
                )
                continue

            naziv_el = row.select_one("div.naziv")
            file_el = row.select_one("div.file")
            files[store_id] = (
                urljoin(self.INDEX_URL, href),
                naziv_el.get_text(strip=True) if naziv_el else "",
                file_el.get_text(strip=True) if file_el else "",
            )

        if not files:
            listed = sorted(day for day in listed_per_date if day)
            raise ValueError(
                f"No Europa 92 price list for {date} (page lists: {listed})"
            )

        # The page caps its listing ("Prikazano prvih 1000 cjenika; ima ih
        # još"), so the oldest day on it can be partial: 2026-11-25 listed
        # 20 of the 40 stores on 2026-12-08. Warn when the requested date
        # is short of the fullest date on the page.
        if soup.find("p", class_="note") and listed_per_date:
            fullest = max(listed_per_date.values())
            if len(files) < fullest:
                logger.warning(
                    f"Europa 92: the directory page is truncated; only "
                    f"{len(files)} of {fullest} stores are listed for {date}"
                )

        return files

    def parse_address(self, filename: str) -> tuple[str, str]:
        """
        City and street from a published file name, or ("", "").

        The file name format is
        OIB_Prodavaonica_<address tokens>_<code>_<tip>_<batch>_<date>_<time>.csv
        (measured 2026-12-08 on all 40 stores). The city is the first
        address token; when the last address token is a number it is the
        street number and the tokens between are the street. The
        multi-word cities in the files ("Sveti Križ Začretje",
        "Slavonski Brod", "Sesvetski Kraljevec") carry no street token.
        """
        name = filename.strip()
        if name.endswith(".csv"):
            name = name[:-4]
        toks = name.split("_")
        if (
            len(toks) < 8
            or toks[1] != "Prodavaonica"
            or toks[-4] not in ("ROBA", "USLUGA")
            or not toks[-2].isdigit()
            or not toks[-1].isdigit()
            or not self.CODE_TOKEN.fullmatch(toks[-5])
        ):
            logger.warning(f"Europa 92: unexpected file name format: {filename!r}")
            return "", ""

        addr = [tok.strip() for tok in toks[2:-5] if tok.strip()]
        if not addr:
            return "", ""

        if addr[-1].isdigit():
            city = normalize_city(addr[0])
            street = " ".join(addr[1:])
        else:
            city = normalize_city(" ".join(addr))
            street = ""
        return city, street

    def build_store(self, store_id: str, name: str, filename: str) -> Store:
        """
        Build the Store a file's rows belong to.

        The store id is the "prod" parameter, the name the page's naziv.
        The city and street come from the published file name; the chain
        publishes no coordinates, so they stay None (issue #93).
        """
        city, street = self.parse_address(filename)
        return Store(
            chain=self.CHAIN,
            store_id=store_id,
            name=name,
            store_type="webshop" if name.strip().lower() == "webshop" else "store",
            city=city,
            street_address=street,
            zipcode="",
        )

    def keep_row(self, row: dict[str, str]) -> bool:
        """Drop rows the chain publishes without a usable price.

        The 2026-12-07 files carry loyalty cards, gift bags and display
        mannequins at 0,00 € with no unit price (5 of 12,422 and 7 of
        22,636 rows), and 2 malformed rows whose price column is empty;
        without this they would fail the price parse and log a warning
        per row.
        """
        lowered = {key.strip().lower(): value for key, value in row.items() if key}
        price = self.parse_price(lowered.get("cijena"), required=False)
        unit_price = self.parse_price(
            lowered.get("cijenajedinicemjere"), required=False
        )
        if price is None and unit_price is None:
            self._skipped_no_price += 1
            return False
        # A 0 price with no unit price cannot be salvaged by
        # fix_product_data.
        if price == 0 and unit_price is None:
            self._skipped_no_price += 1
            return False
        return True

    def fix_product_data(self, data: dict) -> dict:
        on_special = data.pop("on_special", None)
        data = super().fix_product_data(data)

        # One price column plus a sale flag: on sale rows the published
        # price is the sale price, and BaznaCijena the regular price.
        # Mirror the sale price into special_price to keep the "on sale"
        # signal for the fake-sale checks (issue #507), as in Emmezeta.
        if on_special:
            data["special_price"] = data["price"]

        return data

    def iter_stores(self, date: datetime.date) -> Generator[Store, None, None]:
        files = self.get_store_files(date)

        def sort_key(store_id: str) -> tuple[int, int, str]:
            return (0, int(store_id), "") if store_id.isdigit() else (1, 0, store_id)

        for store_id in sorted(files, key=sort_key):
            url, name, filename = files[store_id]
            try:
                content = self.fetch_text(url, encodings=["utf-8-sig", "utf-8"])
                products = self.parse_csv(content, delimiter=";")
            except CrawlerBlocked:
                raise
            except Exception as e:
                logger.error(
                    f"Error processing Europa 92 store {store_id}: {e}",
                    exc_info=True,
                )
                continue

            store = self.build_store(store_id, name, filename)
            store.items = products
            yield store

        if self._skipped_no_price:
            logger.info(
                f"Europa 92: skipped {self._skipped_no_price} rows without a "
                "usable price (0-priced artifacts, malformed rows)"
            )


if __name__ == "__main__":
    logging.basicConfig(level=logging.DEBUG)
    crawler = Europa92Crawler()
    stores = crawler.get_all_products(datetime.date.today())
    print(stores[0])
    print(stores[0].items[0])
