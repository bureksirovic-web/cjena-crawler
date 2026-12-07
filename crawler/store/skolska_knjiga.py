import datetime
import json
import logging
import re
from urllib.parse import quote

from crawler.store.models import Store

from .base import BaseCrawler, CrawlerBlocked

logger = logging.getLogger(__name__)

# The manifest address of a physical store, e.g. "Masarykova 28, 10000
# Zagreb": street, then postal code, then city.
ADDRESS_RE = re.compile(r"^(?P<street>.+?),\s*(?P<zip>\d{5})\s+(?P<city>.+)$")


class SkolskaKnjigaCrawler(BaseCrawler):
    """
    Crawler for Školska knjiga price lists (issue #536).

    The shop page https://shop.skolskaknjiga.hr/cjenici/ states the chain
    publishes its price lists in machine-readable CSV form under NN
    101/2026, every working day by 8:00 for the current day, kept 30 days.
    The page itself loads the list through JavaScript; the files are served
    from https://webshopskripta.skolskaknjiga.hr/cjenici/ with a
    "manifest.json" alongside it listing every published file with its
    date, sales location, kind and size (measured 2026-12-08).

    File names look like
    "38967655335#PRODAVAONICA#Masarykova_28_10000_Zagreb#P222#ROBA#26330#20261126_0301.csv":
    OIB, kind of sales location (PRODAVAONICA = bookstore,
    PRODAJA_PUTEM_INTERNETA = webshop), address, location code, kind of
    list (ROBA = goods, USLUGA = services), storage number, publication
    date and time. The USLUGA file is the services list (delivery costs),
    identical for every sales location and not products, so it is skipped.

    Each ROBA file is UTF-8 with BOM, semicolon-separated, 11 columns
    (measured on the full 2026-12-07 and 2026-11-26 files):
    Naziv artikla, Šifra artikla, Marka, Neto količina, Jedinica mjere,
    MP cijena, Akcija, Cijena za jedinicu mj., Barkod, EAN barkod, Bazna
    cijena. "MP cijena" is the retail price; on rows where "Akcija" is
    "Da" that price is the sale price and "Bazna cijena" the regular one,
    which doubles as the anchor price (NN 101/2026); no anchor date is
    stated anywhere in the file, so ANCHOR_PRICE_DATE stays None.

    "Marka", "Neto količina" and "Cijena za jedinicu mj." columns exist
    but were empty in every row of both measured files; they are mapped
    row-optional rather than dropped, in case a later file fills them.
    "Barkod" and "EAN barkod" carry the same value in every row measured;
    the first present column wins, and rows without one get the chain-ID
    fallback. There is NO availability column and NO name-of-sale column,
    so available and special_sale_type stay None rather than invented.

    Every sales location publishes its own ROBA file; measured on
    2026-12-07 the 31 files are near-identical (one national catalogue),
    but each is parsed and kept as the store it belongs to.
    """

    CHAIN = "skolska_knjiga"
    BASE_URL = "https://shop.skolskaknjiga.hr/cjenici"
    # The page reads its list from the manifest on the file host; the files
    # themselves sit under the same host, one subdirectory per date.
    MANIFEST_URL = "https://webshopskripta.skolskaknjiga.hr/cjenici/manifest.json"
    FILES_URL = "https://webshopskripta.skolskaknjiga.hr/cjenici"

    # 31 files per day plus the manifest; plain nginx, no WAF (measured
    # 2026-12-08: default httpx UA gets HTTP 200), but be polite.
    REQUEST_DELAY = 1.0

    PRICE_MAP = {
        "price": ("MP cijena", False),
        "unit_price": ("Cijena za jedinicu mj.", False),
        "anchor_price": ("Bazna cijena", False),
    }

    FIELD_MAP = {
        "product": ("Naziv artikla", True),
        "product_id": ("Šifra artikla", True),
        # Column present but empty in every measured row; kept row-optional.
        "brand": ("Marka", False),
        "quantity": ("Neto količina", False),
        "unit": ("Jedinica mjere", False),
        # Both columns carry the same value in every row measured; the
        # first present one wins. Row-optional: 1,703 of 23,058 rows in the
        # 2026-12-07 file have neither, and get the chain-ID fallback.
        "barcode": (("Barkod", "EAN barkod"), False),
        # Not published by Školska knjiga.
        "category": ("", False),
    }

    # "Akcija" is Da/Ne; on sale rows the published price is the sale price
    # (see the class docstring). There is no availability column (measured
    # 2026-12-08): available stays None instead of being read as
    # "unavailable".
    BOOL_MAP = {
        "on_special": ("Akcija", False),
    }

    # Name, code, unit, price, the sale flag and the anchor price are what
    # NN 101/2026 depends on, and all are published today; a file missing
    # one is a breaking format change.
    REQUIRED_COLUMNS = [
        "Naziv artikla",
        "Šifra artikla",
        "Jedinica mjere",
        "MP cijena",
        ("Barkod", "EAN barkod"),
        "Akcija",
        "Bazna cijena",
    ]

    # Not required by NN 101/2026, or empty/variable in the measured files.
    OPTIONAL_COLUMNS = [
        "Marka",
        "Neto količina",
        "Cijena za jedinicu mj.",
        "EAN barkod",
    ]

    ONLINE_LOCATION = "PRODAJA_PUTEM_INTERNETA"

    def fix_product_data(self, data: dict) -> dict:
        on_special = data.pop("on_special", None)
        data = super().fix_product_data(data)

        # One price column plus a Da/Ne flag: on sale rows the published
        # price is the sale price, and the regular price is not published
        # (the anchor price is, and stays the anchor).
        if on_special:
            data["special_price"] = data["price"]

        return data

    def get_index(self, date: datetime.date) -> list[dict]:
        """
        Return the manifest entries of the goods (ROBA) files published for
        the given date.

        The services (USLUGA) file is skipped: it lists delivery costs, is
        identical for every sales location and carries a different header.

        Raises:
            ValueError: If the date is not listed, or lists no ROBA file.
        """
        content = self.fetch_text(self.MANIFEST_URL)
        try:
            manifest = json.loads(content)
        except ValueError as e:
            raise ValueError(f"Malformed manifest at {self.MANIFEST_URL}: {e}") from e

        days = manifest.get("days", [])
        day = next((d for d in days if d.get("date") == date.isoformat()), None)
        if day is None:
            available = ", ".join(d.get("date", "?") for d in days)
            raise ValueError(
                f"No Školska knjiga price lists listed for {date} "
                f"(available: {available})"
            )

        # The date lives on the day object, not on the file entry; annotate
        # each entry so build/file_url can reconstruct the download URL.
        entries = [
            {**f, "date": day.get("date", "")}
            for f in day.get("files", [])
            if f.get("kind") == "ROBA"
        ]
        if not entries:
            raise ValueError(f"Školska knjiga manifest lists no ROBA file for {date}")

        logger.info(f"Found {len(entries)} Školska knjiga price list(s) for {date}")
        return entries

    def file_url(self, entry: dict) -> str:
        """The download URL of a manifest entry; "#" must be percent-encoded."""
        return f"{self.FILES_URL}/{entry['date']}/{quote(str(entry['name']), safe='')}"

    def build_store(self, entry: dict) -> Store:
        """
        Build the Store a manifest entry describes.

        Location code, branch name and address are used exactly as the
        manifest publishes them; the kind of sales location comes from the
        second field of the file name.
        """
        name_parts = str(entry.get("name", "")).split("#")
        online = len(name_parts) > 1 and name_parts[1] == self.ONLINE_LOCATION

        street, zipcode, city = "", "", ""
        address = str(entry.get("address", ""))
        m = ADDRESS_RE.match(address)
        if m:
            street, zipcode, city = m["street"], m["zip"], m["city"]
        elif address:
            street = address

        return Store(
            chain=self.CHAIN,
            store_id=str(entry.get("code", "")),
            name=str(entry.get("branch", "")),
            store_type="webshop" if online else "store",
            city=city,
            street_address=street,
            zipcode=zipcode,
        )

    def get_store_prices(self, entry: dict) -> Store | None:
        """
        Download and parse one price list CSV.

        Returns the store with its products, or None if the download or the
        CSV cannot be parsed.

        Raises:
            CrawlerBlocked: Upstream is refusing our requests.
        """
        url = self.file_url(entry)
        try:
            text = self.fetch_text(url, encodings=["utf-8-sig", "utf-8"])
        except CrawlerBlocked:
            raise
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

        store = self.build_store(entry)
        store.items = products
        return store

    def iter_stores(self, date: datetime.date):
        try:
            entries = self.get_index(date)
        except CrawlerBlocked as e:
            logger.error(f"Stopping the Školska knjiga crawl: {e}")
            return
        except Exception as e:
            logger.error(f"Stopping the Školska knjiga crawl: {e}", exc_info=True)
            return

        for entry in entries:
            try:
                store = self.get_store_prices(entry)
            except CrawlerBlocked as e:
                logger.error(f"Stopping the Školska knjiga crawl: {e}")
                return
            except Exception as e:
                logger.error(f"Failed {entry.get('name')}: {e}", exc_info=True)
                continue
            if store:
                yield store

    def get_all_products(self, date: datetime.date) -> list[Store]:
        """
        Main method to fetch and parse all price lists for the date.

        Args:
            date: The date for which to fetch the price lists

        Returns:
            List with one Store per published file, each with its products.
        """
        stores = list(self.iter_stores(date))
        if not stores:
            raise ValueError(f"No valid price list found for {date}")
        return stores


if __name__ == "__main__":
    logging.basicConfig(level=logging.DEBUG)
    crawler = SkolskaKnjigaCrawler()
    stores = crawler.get_all_products(datetime.date.today())
    for store in stores:
        print(store, len(store.items))
