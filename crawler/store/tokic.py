import datetime
import logging
import re
from typing import Optional
from urllib.parse import urljoin

from bs4 import BeautifulSoup

from crawler.store.models import Store

from .base import BaseCrawler, CrawlerBlocked

logger = logging.getLogger(__name__)


class TokicCrawler(BaseCrawler):
    """
    Crawler for Tokić price lists (auto parts / DIY chain, category "auto").

    Tokić publishes one CSV per store per day on https://www.tokic.hr/cjenici/
    (NN 101/2026), keeping roughly the last 6 days. Each store is an
    accordion item on the page whose `data-name` carries the store label,
    address and city ("Poslovnica 2 - Slavonska av. 3, Zagreb", "Webshop",
    "Tokić alati - webshop"); the files live under
    /tok-data/uploads/cjenici/<YYYY-MM-DD>/<filename>.csv and the date is
    also encoded in the file name, e.g.
    "74867487620_SPECIJALIZIRANA_PRODAVAONICA_NEPREHRAMBENIH_PROIZVODA_
    SLAVONSKAAV3_10000ZAGREB_P002_ROBA_005_20261205_0630.csv".

    The CSVs are UTF-8 without BOM, CRLF, ";" delimiter, 11 columns (derived
    from the real files of 2026-12-07, not guessed):

        Naziv robe;Šifra robe;Marka robe;Neto količina;Jedinica mjere;
        Maloprodajna cijena;Poseban oblik prodaje;Cijena za jedinicu mjere;
        Barkod;EAN barkod;Bazna cijena

    This is the NN 132/2026 shape: one price column plus a DA/NE sale flag
    ("Poseban oblik prodaje"), no separate sale price or sale name, and an
    anchor price ("Bazna cijena") whose header states no reference date, so
    ANCHOR_PRICE_DATE stays None rather than guessed. "Barkod" is published
    empty; "EAN barkod" carries the barcode. No availability column is
    published, so Product.available stays None (absence is not "unavailable").

    Every store file carries the same ~124k-row catalogue; only the prices
    differ between stores (checked 2026-12-07: two files differ in 52 rows).
    """

    CHAIN = "tokic"
    BASE_URL = "https://www.tokic.hr"
    INDEX_URL = f"{BASE_URL}/cjenici/"

    # The files are ~9 MB each and the chain publishes 58 of them per day;
    # be polite to the retailer.
    REQUEST_DELAY = 2.0
    TIMEOUT = 120.0

    # /tok-data/uploads/cjenici/<YYYY-MM-DD>/<filename>.csv
    DATE_IN_PATH_PATTERN = re.compile(
        r"/cjenici/(?P<year>\d{4})-(?P<month>\d{2})-(?P<day>\d{2})/"
    )

    # 74867487620_SPECIJALIZIRANA_..._SLAVONSKAAV3_10000ZAGREB_P002_ROBA_005_20261205_0630.csv
    FILE_PATTERN = re.compile(
        r"^(?P<oib>\d{11})_(?P<rest>.+)_ROBA_(?P<seq>\d+)_(?P<day>\d{8})_(?P<time>\d{4})\.csv$"
    )

    # The store code is the last "_"-token of the file name's middle part,
    # e.g. "P002", "W01", "WEB"; stable per store across dates (checked
    # 2026-12-07 over all 348 published links).
    # The token before it carries the ZIP and city glued together, e.g.
    # "10360SESVETE" or plain "ZAGREB"; only used for the two webshop
    # entries, whose data-name carries no address.
    ZIPCITY_PATTERN = re.compile(r"^(?:(?P<zip>\d{5}))?(?P<city>[A-ZŠĐČĆŽ]+)$")

    # "Poslovnica 2 - Slavonska av. 3, Zagreb"
    STORE_LABEL_PATTERN = re.compile(
        r"^(?P<label>.+?)\s*-\s*(?P<address>.+),\s*(?P<city>[^,]+)$"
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
        # "Barkod" is published empty; "EAN barkod" carries the barcode.
        "barcode": (("ean barkod", "barkod"), False),
        "category": ("", False),  # not published
    }

    # "Poseban oblik prodaje" is the NN 101/2026 sale flag (DA/NE); it feeds
    # the fake-sale check (#507). No availability column is published, so
    # Product.available stays None (the stock search #509 treats absence as
    # "not published", never as "unavailable").
    BOOL_MAP = {
        "on_special": ("poseban oblik prodaje", False),
    }

    REQUIRED_COLUMNS = [
        "naziv robe",
        "šifra robe",
        "marka robe",
        "jedinica mjere",
        "maloprodajna cijena",
        "cijena za jedinicu mjere",
        "bazna cijena",
        ("ean barkod", "barkod"),
    ]

    # The sale flag and the quantity are published today, but a chain that
    # drops one still has usable prices; a warning beats abandoning the file.
    OPTIONAL_COLUMNS = [
        "poseban oblik prodaje",
        "neto količina",
    ]

    # "Bazna cijena" states no reference date in the header. NN 132/2026
    # fixes 10.9.2026 for non-food goods, but the chain's compliance with
    # that date is not verifiable from the file, so the date stays empty
    # rather than guessed (see base.BaseCrawler.ANCHOR_PRICE_DATE).

    def parse_store_label(self, data_name: str) -> tuple[str, str, str, str]:
        """
        Split an accordion item's `data-name` into store name, address and city.

        The published labels are "Poslovnica N - <address>, <city>", plus two
        online entries without an address: "Webshop" and "Tokić alati -
        webshop". An unrecognised label is kept with empty details (the base
        contract for unknown stores), so its prices are not lost.

        Returns:
            Tuple of (store name, street address, city, store type).
        """
        m = self.STORE_LABEL_PATTERN.match(data_name)
        if m:
            label = m["label"]
            return (
                f"Tokić {label}",
                m["address"].strip(),
                m["city"].strip(),
                "poslovnica",
            )

        if data_name == "Webshop":
            return "Tokić webshop", "", "", "webshop"
        if data_name == "Tokić alati - webshop":
            return "Tokić alati webshop", "", "", "webshop"

        logger.warning(
            f"{self.CHAIN}: unknown store label {data_name!r}, "
            "keeping the store with empty address details"
        )
        return f"Tokić {data_name}", "", "", ""

    def parse_file_name(self, filename: str) -> Optional[dict]:
        """
        Extract the store code and the ZIP/city token from a CSV file name.

        Returns:
            Dict with "store_id" and optionally "zip"/"city", or None when
            the file name does not match the published pattern.
        """
        m = self.FILE_PATTERN.match(filename)
        if not m:
            logger.warning(f"{self.CHAIN}: unexpected file name {filename!r}")
            return None

        tokens = m["rest"].split("_")
        info: dict[str, str] = {"store_id": tokens[-1]}

        # Only the two webshop entries need the ZIP/city from the file name;
        # the physical stores take theirs from the page label.
        if len(tokens) >= 2:
            zm = self.ZIPCITY_PATTERN.match(tokens[-2])
            if zm:
                if zm["zip"]:
                    info["zip"] = zm["zip"]
                info["city"] = zm["city"].title()

        return info

    def fix_product_data(self, data: dict) -> dict:
        on_special = data.pop("on_special", None)
        data = super().fix_product_data(data)

        # One price column plus a DA/NE flag: on sale rows the published
        # price is the sale price, and the regular price is not published
        # (the same shape as Centar tehnike and EKUPI since NN 132/2026).
        # Storing the price as both regular and special keeps sale rows in
        # the neutral NO_DISCOUNT state unless a reference contradicts the
        # claim (issue #37); the fake-sale check (#507) reads the flag.
        on_sale = on_special or data.get("special_sale_type")
        if on_sale and data.get("special_price") is None:
            data["special_price"] = data["price"]

        return data

    def get_index(self, date: datetime.date) -> list[tuple[str, Store]]:
        """
        Return the CSV URLs for the given date, each with its store metadata.

        The price list page lists every store as an accordion item; each
        item links one file per day for roughly the last 6 days. The date is
        taken from the URL path. When a store has more than one file for the
        date, the latest export (by the time in the file name) wins.

        Raises:
            ValueError: If no file for the date is linked.
        """
        content = self.fetch_text(self.INDEX_URL)
        soup = BeautifulSoup(content, "html.parser")

        results: list[tuple[str, Store]] = []
        available: set[datetime.date] = set()
        seen_stores: set[str] = set()

        for item in soup.select(".accordion-item[data-name]"):
            data_name = item["data-name"]
            name, address, city, store_type = self.parse_store_label(data_name)

            # The store code comes from the file names; take it from the
            # first link of the item (stable per store, checked 2026-12-07).
            links = item.select('a[href$=".csv"]')
            if not links:
                logger.warning(f"{self.CHAIN}: no price list linked for {data_name!r}")
                continue

            first = self.parse_file_name(links[0]["href"].rsplit("/", 1)[-1])
            if first is None:
                continue
            store_id = first["store_id"]

            # Keep the latest file of this store for the requested date.
            best: Optional[tuple[str, str]] = None  # (time, url)
            for link in links:
                url = urljoin(self.INDEX_URL, str(link["href"]))
                path_date = self.DATE_IN_PATH_PATTERN.search(url)
                if path_date is None:
                    logger.warning(f"{self.CHAIN}: no date in URL path, skipping {url}")
                    continue
                file_date = datetime.date(
                    int(path_date["year"]),
                    int(path_date["month"]),
                    int(path_date["day"]),
                )
                available.add(file_date)
                if file_date != date:
                    continue

                file_name = url.rsplit("/", 1)[-1]
                info = self.parse_file_name(file_name)
                if info is None:
                    continue
                fm = self.FILE_PATTERN.match(file_name)
                if best is None or fm["time"] > best[0]:
                    best = (fm["time"], url)

            if best is None:
                continue

            if store_id in seen_stores:
                logger.warning(
                    f"{self.CHAIN}: duplicate store id {store_id!r}, keeping the first"
                )
                continue
            seen_stores.add(store_id)

            store = Store(
                chain=self.CHAIN,
                store_id=store_id,
                name=name,
                store_type=store_type,
                # The page label carries the address and city of the physical
                # stores; the file name's ZIP/city token is the fallback and
                # the only source for the two webshop entries.
                city=city or first.get("city", ""),
                street_address=address,
                zipcode=first.get("zip", ""),
                items=[],
            )
            results.append((best[1], store))

        if not results:
            raise ValueError(
                f"No price list found for {date} "
                f"(available: {[d.isoformat() for d in sorted(available)]})"
            )

        logger.info(f"Found {len(results)} store price lists for {date}")
        return results

    def get_store_prices(self, url: str, store: Store) -> Optional[Store]:
        """
        Download and parse one store's CSV price list.

        Returns the store with its products, or None if the download or the
        parsing fails.

        Raises:
            CrawlerBlocked: Upstream is refusing our requests.
        """
        try:
            text = self.fetch_text(url, encodings=["utf-8-sig", "windows-1250"])
        except CrawlerBlocked:
            raise
        except Exception as e:
            logger.error(f"Failed to download {url}: {e}", exc_info=True)
            return None

        try:
            # NN 132/2026 fixes the CSV delimiter to ";". A file that changed
            # it fails loudly in check_columns rather than parsing as one column.
            store.items = self.parse_csv(text, delimiter=";")
        except Exception as e:
            logger.error(f"Failed to parse {url}: {e}", exc_info=True)
            return None

        return store

    def iter_stores(self, date: datetime.date):
        """
        Yield the chain's stores for the date, each one when it is complete.

        The index page is parsed once; the stores are then downloaded and
        parsed one at a time, so only one store is in memory at a time.
        """
        for url, store in self.get_index(date):
            try:
                parsed = self.get_store_prices(url, store)
            except CrawlerBlocked as e:
                logger.error(f"Stopping the Tokić crawl: {e}")
                break
            if parsed:
                yield parsed


if __name__ == "__main__":
    logging.basicConfig(level=logging.DEBUG)
    crawler = TokicCrawler()
    stores = crawler.get_all_products(datetime.date.today())
    print(stores[0])
    print(stores[0].items[0])
