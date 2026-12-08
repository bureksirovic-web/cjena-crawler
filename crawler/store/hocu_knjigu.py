import datetime
import logging
import re
from typing import Generator
from urllib.parse import urljoin

from bs4 import BeautifulSoup, Tag

from crawler.store.models import Store

from .base import BaseCrawler

logger = logging.getLogger(__name__)


class HocuKnjiguCrawler(BaseCrawler):
    """
    Crawler for Hoću knjigu (bookstore chain) price lists (issue #535).

    The chain publishes one CSV per store per day on its website, linked
    from https://hocuknjigu.hr/cjenici ("Preuzmite cjenike poslovnica i
    webshopa objavljene u posljednjih 30 dana"). The page groups the links
    into one <section aria-labelledby="day-YYYYMMDD"> per day; each section
    holds one block per store, headed by an <h3> like
    "PRODAVAONICA: AVENIJAVHOLJEVCA62, ZAGREBSLOBOŠTINA (P07)" and a single
    "Preuzmi CSV" link (measured 2026-12-08: 12 stores, ~22 days kept).
    The site is ungated: plain httpx with the default user agent gets
    HTTP 200 on the index and on the CSVs.

    Each CSV is UTF-8 without BOM, semicolon-separated, CRLF line endings,
    with 11 columns (measured on the full 2026-12-01 and 2026-12-07 files,
    ~80,000 rows each):

    Naziv proizvoda; Šifra artikla; Marka proizvoda; Jedinica mjere;
    Cijena za jedinicu mjere; Maloprodajna cijena; Posebni oblik prodaje;
    Naziv posebnog oblika prodaje; Dodatna / sidrena cijena; Barkod;
    Dostupnost

    "Maloprodajna cijena" is the price; "Cijena za jedinicu mjere" is the
    unit price (empty on every row of the measured files, kept as
    published). "Dodatna / sidrena cijena" is the anchor price under NN
    101/2026; the header states no date, so ANCHOR_PRICE_DATE stays None.
    "Posebni oblik prodaje" is a DA/NE flag with the sale's name in
    "Naziv posebnog oblika prodaje"; there is no separate special price,
    so on DA rows the published price IS the sale price (as in Pevex and
    Emmezeta). "Dostupnost" is dostupno/nedostupno.

    The first row of each file is a placeholder with a whitespace-only
    name (Šifra artikla 100000) and is skipped by keep_row: an unnamed row
    cannot be shown as a product.

    The CSV carries no store column; the store is identified by the <h3>
    heading of its block on the index page (store code in parentheses,
    e.g. "P07"), which also matches the code in the file name.
    """

    CHAIN = "hocu_knjigu"
    BASE_URL = "https://hocuknjigu.hr"
    INDEX_URL = f"{BASE_URL}/cjenici"

    # The files are ~8 MB each; be patient and polite.
    TIMEOUT = 120.0
    REQUEST_DELAY = 1.0

    PRICE_MAP = {
        "price": ("Maloprodajna cijena", False),
        "unit_price": ("Cijena za jedinicu mjere", False),
        # "Dodatna / sidrena cijena" is the anchor price; empty on a handful
        # of rows (9 of 79,763 on 2026-12-01), so row-optional.
        "anchor_price": ("Dodatna / sidrena cijena", False),
    }

    FIELD_MAP = {
        "product": ("Naziv proizvoda", True),
        "product_id": ("Šifra artikla", True),
        "brand": ("Marka proizvoda", False),
        "unit": ("Jedinica mjere", False),
        "barcode": ("Barkod", False),
        # Not published by Hoću knjigu.
        "category": ("", False),
        "quantity": ("", False),
        "special_sale_type": ("Naziv posebnog oblika prodaje", False),
    }

    # DA/NE; there is no separate special price (see the class docstring).
    BOOL_MAP = {
        "on_special": ("Posebni oblik prodaje", False),
        "available": ("Dostupnost", False),
    }

    # Without the flag, sale prices would pass as regular prices; the anchor
    # price is what issues #507/#509 depend on. A file missing one of these
    # is a breaking format change.
    REQUIRED_COLUMNS = [
        "Naziv proizvoda",
        "Šifra artikla",
        "Jedinica mjere",
        "Maloprodajna cijena",
        "Posebni oblik prodaje",
        "Dodatna / sidrena cijena",
        ("Barkod",),
        "Dostupnost",
    ]

    # Not required by NN 101/2026, or empty/variable in the measured files.
    OPTIONAL_COLUMNS = [
        "Marka proizvoda",
        "Cijena za jedinicu mjere",
        "Naziv posebnog oblika prodaje",
    ]

    # The header states no anchor date; leave it empty rather than guess.
    ANCHOR_PRICE_DATE = None

    # "PRODAVAONICA: AVENIJAVHOLJEVCA62, ZAGREBSLOBOŠTINA (P07)"
    STORE_HEADING = re.compile(
        r"^PRODAVAONICA:\s*(?P<name>.+?)\s*\((?P<code>[A-Z]\d{2})\)$"
    )

    def fix_product_data(self, data: dict) -> dict:
        on_special = data.pop("on_special", None)
        data = super().fix_product_data(data)

        # One price column plus a DA/NE flag: on sale rows the published
        # price is the sale price, and the regular price is not published.
        if on_special:
            data["special_price"] = data["price"]

        return data

    def keep_row(self, row: dict[str, str]) -> bool:
        # The placeholder row (Šifra artikla 100000) carries prices but a
        # whitespace-only name.
        return bool((row.get("Naziv proizvoda") or "").strip())

    def get_index(self, date: datetime.date) -> list[tuple[str, str, str]]:
        """
        Return (store code, store name, URL) for each store file of the date.

        The index page carries one <section> per day; the day is its
        aria-labelledby/id. Raises ValueError when the day is not listed.
        """
        content = self.fetch_text(self.INDEX_URL)
        soup = BeautifulSoup(content, "html.parser")

        day_id = f"day-{date.strftime('%Y%m%d')}"
        section = soup.find(attrs={"aria-labelledby": day_id})
        if not isinstance(section, Tag):
            days = sorted(
                str(s.get("aria-labelledby") or "").removeprefix("day-")
                for s in soup.select("section[aria-labelledby]")
            )
            raise ValueError(
                f"No Hoću knjigu price lists listed for {date} "
                f"(available: {', '.join(d for d in days if d)})"
            )

        entries: list[tuple[str, str, str]] = []
        for heading in section.find_all("h3"):
            m = self.STORE_HEADING.match(heading.get_text(" ", strip=True))
            link = heading.find_next("a", href=True)
            if m is None or not isinstance(link, Tag):
                logger.warning(
                    f"Skipping unrecognized store block {heading.get_text()!r}"
                )
                continue
            entries.append(
                (m["code"], m["name"], urljoin(self.INDEX_URL, str(link["href"])))
            )

        if not entries:
            raise ValueError(f"Hoću knjigu index lists no store files for {date}")

        logger.info(f"Found {len(entries)} Hoću knjigu price list(s) for {date}")
        return entries

    def build_store(self, code: str, name: str, url: str) -> Store:
        return Store(
            chain=self.CHAIN,
            store_id=code,
            name=f"Hocu knjigu {name}",
            store_type="store",
            city="",
            street_address="",
            zipcode="",
        )

    def get_store_prices(self, code: str, name: str, url: str) -> Store | None:
        """
        Download and parse one price list CSV.

        Returns the store with its products, or None if the download or the
        CSV cannot be parsed.
        """
        try:
            text = self.fetch_text(url, encodings=["utf-8-sig", "utf-8"])
        except Exception as e:
            logger.error(f"Failed to download {url}: {e}", exc_info=True)
            return None

        header = text.splitlines()[0] if text else ""
        if ";" in header:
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

        store = self.build_store(code, name, url)
        store.items = products
        return store

    def iter_stores(self, date: datetime.date) -> Generator[Store, None, None]:
        try:
            entries = self.get_index(date)
        except Exception as e:
            logger.error(f"Stopping the Hoću knjigu crawl: {e}")
            return

        for code, name, url in entries:
            try:
                store = self.get_store_prices(code, name, url)
            except Exception as e:
                logger.error(f"Failed {url}: {e}", exc_info=True)
                continue
            if store:
                yield store

    def get_all_products(self, date: datetime.date) -> list[Store]:
        """
        Main method to fetch and parse all price lists for the date.

        Args:
            date: The date for which to fetch the price lists

        Returns:
            List with one Store per file, each with its products.
        """
        stores = list(self.iter_stores(date))
        if not stores:
            raise ValueError(f"No valid price list found for {date}")
        return stores


if __name__ == "__main__":
    logging.basicConfig(level=logging.DEBUG)
    crawler = HocuKnjiguCrawler()
    stores = crawler.get_all_products(datetime.date.today())
    for store in stores:
        print(store, len(store.items))
