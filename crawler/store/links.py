import datetime
import json
import logging
import re
from typing import Optional
from urllib.parse import unquote

from crawler.store.models import Store

from .base import BaseCrawler, CrawlerBlocked
from .cities import _city_map, _key

logger = logging.getLogger(__name__)


class LinksCrawler(BaseCrawler):
    """
    Crawler for Links store prices.

    Links publishes its price lists through the store-explorer platform: the
    portal page (www.links.hr/hr/cjenici, app.store-explorer.com/cjenici/links)
    links to a JSON manifest at cjenici.store-explorer.com/links/manifest.json.
    The manifest is the authoritative file list: one entry per store per date
    (18 stores, including the webshop), each with the URL of that store's CSV
    for that date, and it keeps roughly the last 18 days.

    The CSV files are NN 101/2026 price lists: UTF-8 with BOM, ";" delimiter,
    CRLF line endings, one row per product. The store identity is encoded in
    the filename, e.g.
    "32614011568_prodavaonica_Glamocka 1 Zagreb_1_CJENIK-ROBE_19_07.12.2026_0258.csv":
    company OIB, store type, street address, store code, the constant
    "CJENIK-ROBE", a sequence number, the date and the time. The OIB prefix
    and the "CJENIK-ROBE" marker were added on 2026-11-25 and 2026-12-02;
    older files are "<type>_<address>_<code>_<seq>_<date>_<time>.csv".

    Links publishes the same goods list ("CJENIK-ROBE") for every store: as of
    2026-12-07 all 18 store files for a date are byte-identical. The chain
    does not publish an availability column, so `available` stays None; the
    sale flag is the free-text "Posebni oblik prodaje" column (a promotion
    name, not a DA/NE flag) and the anchor price is the undated "Bazna cijena"
    column (NN 132/2026), mapped without a date for the same reason as INA.
    """

    CHAIN = "links"
    BASE_URL = "https://cjenici.store-explorer.com"
    MANIFEST_URL = f"{BASE_URL}/links/manifest.json"

    # 18 stores per date on one host; two seconds between requests keeps the
    # crawl well inside "polite" for the manifest host.
    REQUEST_DELAY = 2.0

    # The tail of every filename: <seq>_<dd.mm.yyyy>_<hhmm>.csv
    DATE_TOKEN = re.compile(r"^\d{2}\.\d{2}\.\d{4}$")
    TIME_TOKEN = re.compile(r"^\d{4}$")
    SEQ_TOKEN = re.compile(r"^\d+$")
    OIB_TOKEN = re.compile(r"^\d{11}$")

    # Added on 2026-12-02, between the store code and the sequence number.
    LIST_MARKER = "CJENIK-ROBE"

    # The store types the chain publishes. Anything else is not a store list.
    STORE_TYPES = frozenset({"prodavaonica", "webshop"})

    PRICE_MAP = {
        "price": ("Maloprodajna cijena", False),
        "unit_price": ("Cijena za jedinicu mjere", False),
        "anchor_price": ("Bazna cijena", False),
    }

    FIELD_MAP = {
        "product": ("Naziv proizvoda", True),
        "product_id": ("Šifra proizvoda", True),
        "brand": ("Robna marka", False),
        "quantity": ("Neto količina", False),
        "unit": ("Jedinica mjere", False),
        "barcode": ("Barkod", False),
        # The chain publishes no category.
        "category": ("", False),
        # A free-text promotion name ("Karcher promo 07.08. - 31.12."), not a
        # DA/NE flag: rows on sale keep their regular price in the price
        # column and carry the anchor price above it.
        "special_sale_type": ("Posebni oblik prodaje", False),
    }

    # The chain publishes no availability column, so BOOL_MAP is empty and
    # `available` stays None for every row: absence must not be read as
    # "unavailable" (see models.Product).

    REQUIRED_COLUMNS = [
        "Naziv proizvoda",
        "Šifra proizvoda",
        "Robna marka",
        "Jedinica mjere",
        "Maloprodajna cijena",
        # NN 101/2026 sale flag; E2 #507 (fake-sale check) reads it.
        "Posebni oblik prodaje",
        "Barkod",
        # NN 132/2026 anchor price; E2 #507 compares it with the price.
        "Bazna cijena",
    ]

    # Not required by NN 101/2026, so the chain may drop them when it switches.
    # "Neto količina" and "Cijena za jedinicu mjere" are published empty in the
    # files checked on 2026-12-07; the unit price falls back to the price.
    OPTIONAL_COLUMNS = [
        "Neto količina",
        "Cijena za jedinicu mjere",
    ]

    # The "Bazna cijena" header states no date (NN 132/2026 renamed the column
    # and dropped the date), and no row carries its own date, so the date is
    # left empty rather than guessed. Same as INA and KTC.
    ANCHOR_PRICE_DATE = None

    def get_pricelists(self, date: datetime.date) -> list[dict]:
        """
        Return the manifest entries for the given date.

        The manifest is the authoritative file list; its "date" values are
        ISO dates. Raises ValueError when the manifest holds no files for the
        date, naming the dates it does hold.
        """
        content = self.fetch_text(self.MANIFEST_URL)
        manifest = json.loads(content)
        entries = manifest.get("pricelists") or []

        wanted = [e for e in entries if e.get("date") == date.isoformat()]
        if not wanted:
            available = sorted({e.get("date", "") for e in entries})
            raise ValueError(
                f"No Links price list for {date} (manifest has: {available})"
            )

        logger.info(f"Found {len(wanted)} Links price lists for {date}")
        return wanted

    def parse_store(self, entry: dict) -> Optional[Store]:
        """
        Build the store from a manifest entry's filename and location name.

        The filename encodes the store type, street address and store code;
        the manifest's locationName is the store's display name. Returns None
        when the filename doesn't match the expected structure, so a format
        change skips the store loudly instead of mislabeling it.
        """
        url = entry.get("url", "")
        filename = unquote(url).rsplit("/", 1)[-1]
        if not filename.endswith(".csv"):
            logger.warning(f"Skipping non-CSV Links file: {filename}")
            return None

        tokens = filename[: -len(".csv")].split("_")
        # <...>_<code>[_<CJENIK-ROBE>]<seq>_<dd.mm.yyyy>_<hhmm>
        if len(tokens) < 5:
            logger.warning(f"Filename doesn't match expected pattern: {filename}")
            return None
        if not (
            self.SEQ_TOKEN.match(tokens[-3])
            and self.DATE_TOKEN.match(tokens[-2])
            and self.TIME_TOKEN.match(tokens[-1])
        ):
            logger.warning(f"Filename doesn't match expected pattern: {filename}")
            return None

        code_index = -5 if tokens[-4] == self.LIST_MARKER else -4
        store_code = tokens[code_index]
        if store_code == self.LIST_MARKER or not store_code:
            logger.warning(f"Filename doesn't match expected pattern: {filename}")
            return None

        if self.OIB_TOKEN.match(tokens[0]):
            # OIB prefix, added on 2026-11-25
            store_type = tokens[1]
            address_tokens = tokens[2:code_index]
        else:
            store_type = tokens[0]
            address_tokens = tokens[1:code_index]

        if store_type.lower() not in self.STORE_TYPES:
            logger.warning(
                f"Unknown Links store type {store_type!r} in {filename}; skipping"
            )
            return None

        address = " ".join(address_tokens)
        city = ""
        street_address = address
        # The address ends with the city on some stores ("... 8 Slavonski
        # Brod") and not on others ("Put Brodarice 6"). Take the longest
        # trailing run of tokens that is a known city; keep the rest as the
        # street address.
        words = address.split()
        for count in (3, 2, 1):
            if len(words) <= count:
                continue
            candidate = " ".join(words[-count:])
            canonical = _city_map().get(_key(candidate))
            if canonical:
                city = canonical
                street_address = " ".join(words[:-count])
                break

        location = entry.get("locationName", "")
        store = Store(
            chain=self.CHAIN,
            store_id=store_code,
            name=f"Links {location}".strip(),
            store_type=store_type.lower(),
            city=city,
            street_address=street_address,
            zipcode="",
            items=[],
        )

        logger.info(
            f"Parsed store: {store.name}, {store.store_type}, {store.city}, "
            f"{store.street_address}"
        )
        return store

    def get_store_prices(self, entry: dict) -> Optional[Store]:
        """
        Download and parse one store's CSV price list.

        Returns the store with its products, or None if the store info can't
        be parsed from the filename, the download fails, or the CSV can't be
        parsed.

        Raises:
            CrawlerBlocked: Upstream is refusing our requests.
        """
        store = self.parse_store(entry)
        if not store:
            logger.warning(
                f"Skipping CSV {entry.get('url')} due to store parsing failure"
            )
            return None

        try:
            text = self.fetch_text(
                entry["url"], encodings=["utf-8-sig", "windows-1250"]
            )
        except CrawlerBlocked:
            raise
        except Exception as e:
            logger.error(f"Failed to download {entry['url']}: {e}", exc_info=True)
            return None

        headers = text.splitlines()[0] if text else ""
        if "\t" in headers:
            delimiter = "\t"
        elif ";" in headers:
            delimiter = ";"
        elif "," in headers:
            delimiter = ","
        else:
            logger.warning(f"Unknown delimiter in CSV: {entry['url']}; ignoring")
            return None

        try:
            store.items = self.parse_csv(text, delimiter=delimiter)
        except Exception as e:
            logger.error(f"Failed to parse {entry['url']}: {e}", exc_info=True)
            return None

        return store

    def iter_stores(self, date: datetime.date):
        """
        Fetch the Links manifest and yield each store's price list, one at a
        time. A store that fails to download or parse is logged and skipped;
        the other stores are kept.

        Raises:
            CrawlerBlocked: Upstream is refusing our requests; the stores
                yielded before it are kept by crawl_chain.
            ValueError: The manifest holds no files for the date.
        """
        for entry in self.get_pricelists(date):
            try:
                store = self.get_store_prices(entry)
            except CrawlerBlocked:
                raise
            except Exception as e:
                logger.error(
                    f"Error processing Links store {entry.get('locationName')!r}: {e}",
                    exc_info=True,
                )
                continue
            if store:
                yield store

    def get_all_products(self, date: datetime.date) -> list[Store]:
        """All stores for the date, for tests and the __main__ block."""
        return list(self.iter_stores(date))


if __name__ == "__main__":
    logging.basicConfig(level=logging.DEBUG)
    crawler = LinksCrawler()
    stores = crawler.get_all_products(datetime.date.today())
    print(stores[0])
    print(stores[0].items[0])
