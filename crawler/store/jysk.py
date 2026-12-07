import csv
import datetime
import json
import logging
import re
import unicodedata
from decimal import Decimal, InvalidOperation
from functools import lru_cache
from pathlib import Path
from urllib.parse import quote

from crawler.store.models import Product, Store

from .base import BaseCrawler, CrawlerBlocked

logger = logging.getLogger(__name__)

# Croatian "D with stroke" does not decompose under NFD, so fold it explicitly
# before comparing city names (same rule as crawler/store/cities.py).
_DSTROKE = str.maketrans({"Đ": "D", "đ": "d", "Ð": "D", "ð": "d"})


def _fold(text: str) -> str:
    """Ascii-fold and lowercase a string for city comparison."""
    text = text.translate(_DSTROKE)
    return "".join(
        c for c in unicodedata.normalize("NFD", text) if unicodedata.category(c) != "Mn"
    ).lower()


@lru_cache(maxsize=1)
def _city_keys() -> frozenset[str]:
    """Folded keys of the canonical city names, for boundary detection.

    The chain's store names end with the city ("... 11 BJELOVAR"), but the
    city can be one or several words ("SLAVONSKI BROD") and the street can end
    with letters that are not part of the city ("... 171 A B C VARAŽDIN"). The
    enrichment city map is the only reliable way to tell where the city starts;
    without it the fallback below guesses from the trailing words.
    """
    path = Path(__file__).parents[2] / "enrichment" / "cities.csv"
    if not path.exists():
        logger.warning(
            "cities.csv not found at %s; city boundary falls back to a heuristic", path
        )
        return frozenset()

    keys = set()
    with open(path, encoding="utf-8") as f:
        for row in csv.DictReader(f):
            key = row.get("key", "").strip()
            if key:
                keys.add(_fold(key))
    return frozenset(keys)


class JyskCrawler(BaseCrawler):
    """
    Crawler for JYSK store prices.

    JYSK publishes one CSV per store per day, plus one for its webshop, as
    documented on https://jysk.hr/cjenik. That page embeds an iframe pointing
    at an S3-backed CloudFront distribution; the files are listed through the
    S3 ListObjectsV2 API and each day's folder holds a ``manifest.json`` that
    names every file with its store code and store name. Nothing here scrapes a
    product page: only the published price-list files are read (NN 101/2026).

    The files are UTF-8, semicolon-delimited, and carry the NN 101/2026 fields:
    name, code, brand, unit, unit price, retail price, an active promotional
    price (with the quantity it applies to), the anchor price, the barcode and
    an availability flag. Prices use "." as the decimal separator.
    """

    CHAIN = "jysk"
    BASE_URL = "https://jysk.hr"

    # The price lists are served from this S3 bucket through CloudFront; the
    # cjenik page embeds it as an iframe. Files live under files/prices/DD-MM-YYYY/.
    MANIFEST_HOST = "https://d3393agmoad42r.cloudfront.net"

    # Every file is on one CloudFront host, so pace it politely: the chain has
    # 74 lists a day and the law only requires daily publication, not speed.
    REQUEST_DELAY = 2.0

    # The promotional price column is "Aktivna i najniža promotivna cijena"
    # together with the quantity it applies to, "... (količina)". For the usual
    # single item the quantity is 1 and the column is the sale price; for a
    # multi-buy deal the quantity is 2 and the column is the price FOR that many
    # items, so the per-unit sale price is the column divided by the quantity.
    # The archive has no column for the quantity, so the per-unit price is what
    # gets stored (see adapter-jysk-report.md).
    PROMO_PRICE_COLUMN = "Aktivna i najniža promotivna cijena"
    PROMO_QTY_COLUMN = "Aktivna i najniža promotivna cijena (količina)"

    PRICE_MAP = {
        "price": ("Maloprodajna cijena", False),
        "unit_price": ("Jedinična cijena", False),
        "special_price": (PROMO_PRICE_COLUMN, False),
        "anchor_price": ("Sidrena cijena", False),
    }

    FIELD_MAP = {
        "product": ("Naziv artikla", True),
        "product_id": ("Kod artikla", True),
        "brand": ("Robna marka", False),
        # The files carry no separate quantity or category column; NN 101/2026
        # does not require them, so they stay empty rather than guessed.
        "quantity": ("", False),
        "unit": ("Mjerna jedinica", False),
        "barcode": ("Barkod", False),
        "category": ("", False),
    }

    # "Dostupnost" is the availability flag required by NN 101/2026; the values
    # are "dostupno"/"nedostupno", which BaseCrawler.parse_bool already knows.
    BOOL_MAP = {
        "available": ("Dostupnost", False),
    }

    REQUIRED_COLUMNS = [
        "Maloprodajna cijena",
        "Jedinična cijena",
        "Sidrena cijena",
        "Naziv artikla",
        "Kod artikla",
        "Robna marka",
        "Mjerna jedinica",
        "Barkod",
    ]

    # The promotional price and its quantity are not required by NN 101/2026,
    # so the chain may drop them; parsing continues without them.
    OPTIONAL_COLUMNS = [
        PROMO_PRICE_COLUMN,
        PROMO_QTY_COLUMN,
    ]

    # A city is one to four trailing words; longer runs are never a city.
    MAX_CITY_WORDS = 4

    # The files state no reference date for the anchor price, so none is
    # claimed (the petcentar, mueller and tisak precedent).
    ANCHOR_PRICE_DATE = None

    # JYSK prices cut-to-size and spare-part catalog rows at 0.01 kuna. Those
    # rows are always marked nedostupno and never appear in the webshop, so
    # they are placeholders, not products for sale.
    PLACEHOLDER_PRICE = Decimal("0.01")

    def get_manifest_url(self, date: datetime.date) -> str:
        """The manifest URL for the day's folder, e.g. files/prices/07-12-2026/."""
        return f"{self.MANIFEST_HOST}/files/prices/{date:%d-%m-%Y}/manifest.json"

    def file_url(self, key: str) -> str:
        """A download URL for an S3 object key from the manifest."""
        # The key's file name holds spaces and diacritics; encode each segment.
        return f"{self.MANIFEST_HOST}/" + "/".join(
            quote(part) for part in key.split("/")
        )

    def get_manifest(self, date: datetime.date) -> dict:
        """
        Download and decode the day's manifest.

        Raises:
            ValueError: If the manifest is missing or malformed. The chain has
                not published this date (yet), so the chain fails for it.
        """
        url = self.get_manifest_url(date)
        text = self.fetch_text(url)
        try:
            manifest = json.loads(text)
        except json.JSONDecodeError as e:
            raise ValueError(f"JYSK manifest at {url} is not valid JSON: {e}") from e

        files = manifest.get("files")
        if not isinstance(files, list) or not files:
            raise ValueError(f"JYSK manifest at {url} lists no price-list files")
        return manifest

    def split_address(self, address: str) -> tuple[str, str]:
        """
        Split a store name into (street address, city).

        The chain publishes the whole address in one field, ending with the
        city. The city is found by the longest trailing run of words that is a
        known city name; if none matches, the trailing uppercase words are used
        as a best-effort guess.
        """
        address = (address or "").strip()
        if not address:
            return "", ""

        words = address.split()
        keys = _city_keys()

        # Prefer the longest trailing run that is a known city.
        for n in range(min(self.MAX_CITY_WORDS, len(words)), 0, -1):
            candidate = " ".join(words[-n:])
            if _fold(candidate) in keys:
                return " ".join(words[:-n]), candidate

        # No known city: take the trailing uppercase words (length >= 2), so a
        # lone house number or a unit letter ("A", "B") ends the city.
        city_words: list[str] = []
        for word in reversed(words):
            if re.fullmatch(r"[A-ZČĆĐŠŽ]{2,}", word):
                city_words.append(word)
            else:
                break
        if city_words:
            city = " ".join(reversed(city_words))
            return " ".join(words[: len(words) - len(city_words)]), city

        # Last resort: the final word.
        return " ".join(words[:-1]), words[-1]

    def parse_store(self, entry: dict) -> Store | None:
        """
        Build a Store from one manifest entry.

        A store entry carries its code and name; the webshop entry carries
        neither, so it gets a fixed code and name. Returns None when the entry
        has no usable key.
        """
        key = entry.get("key")
        if not key:
            logger.warning("JYSK manifest entry without a key: %r", entry.get("name"))
            return None

        entry_type = (entry.get("type") or "").strip().lower()
        store_id = (entry.get("storeId") or "").strip()

        if entry_type == "webshop" or not store_id:
            # The webshop list has no store code or name in the manifest; the
            # number in its file name is an export counter that changes daily,
            # so it cannot identify the store.
            return Store(
                chain=self.CHAIN,
                store_id="webshop",
                name="JYSK webshop",
                store_type="webshop",
                city="",
                street_address="",
                zipcode="",
            )

        store_name = (entry.get("storeName") or "").strip()
        street_address, city = self.split_address(store_name)
        return Store(
            chain=self.CHAIN,
            store_id=store_id,
            name=f"JYSK {city}" if city else f"JYSK {store_id}",
            store_type="store",
            city=city,
            street_address=street_address,
            zipcode="",
        )

    def keep_row(self, row: dict[str, str]) -> bool:
        """
        Skip rows the chain publishes without a real price.

        JYSK lists spare parts and cut-to-size catalog rows two ways: with no
        price at all (hinges, fittings), or at the 0.01 kuna placeholder that
        always comes with nedostupno. Neither is a product to compare, so both
        are dropped before parsing instead of failing per row.
        """
        row = {(k or "").lower(): v for k, v in row.items()}
        price_cols = (
            "maloprodajna cijena",
            "jedinična cijena",
            self.PROMO_PRICE_COLUMN.lower(),
        )
        if not any((row.get(col) or "").strip() for col in price_cols):
            return False

        retail = (row.get("maloprodajna cijena") or "").strip()
        if retail:
            try:
                if Decimal(retail.replace(",", ".")) == self.PLACEHOLDER_PRICE:
                    return False
            except InvalidOperation:
                pass
        return True

    def parse_csv_row(self, row: dict) -> Product:
        """
        Parse one row, turning a multi-buy promotional price into a per-unit one.

        When the promotional quantity is more than one, the published
        promotional price is the total for that many items, so the per-unit
        sale price is the total divided by the quantity. A promotional price
        that is not below the retail price is not a sale and is left empty, so
        the fake-sale check downstream does not see a promotion that is not
        there. For a quantity of one (the common case) the price is stored as
        published.
        """
        promo = (row.get(self.PROMO_PRICE_COLUMN) or "").strip()
        retail = (row.get("Maloprodajna cijena") or "").strip()

        if promo:
            try:
                promo_dec = Decimal(promo.replace(",", "."))
            except InvalidOperation:
                promo_dec = None

            if promo_dec is not None:
                qty_raw = (row.get(self.PROMO_QTY_COLUMN) or "").strip()
                if qty_raw:
                    try:
                        qty = Decimal(qty_raw.replace(",", "."))
                    except InvalidOperation:
                        qty = None
                    if qty is not None and qty > 1:
                        promo_dec = promo_dec / qty

                if retail:
                    try:
                        retail_dec = Decimal(retail.replace(",", "."))
                    except InvalidOperation:
                        retail_dec = None
                    if retail_dec is not None and promo_dec >= retail_dec:
                        promo_dec = None

                row[self.PROMO_PRICE_COLUMN] = (
                    str(promo_dec) if promo_dec is not None else ""
                )

        return super().parse_csv_row(row)

    def get_store_prices(self, entry: dict) -> Store | None:
        """
        Download and parse one store's price list.

        Returns the store with its products, or None when the file cannot be
        downloaded or parsed. Raises CrawlerBlocked when upstream refuses us.
        """
        store = self.parse_store(entry)
        if store is None:
            return None

        url = self.file_url(entry["key"])
        try:
            text = self.fetch_text(url, encodings=["utf-8-sig"])
        except CrawlerBlocked:
            raise
        except Exception as e:
            logger.error(
                "Failed to download JYSK price list %s: %s", url, e, exc_info=True
            )
            return None

        # The files are semicolon-delimited; detect the delimiter from the
        # header so a future change is handled rather than mis-parsed.
        header = text.splitlines()[0] if text else ""
        if ";" in header:
            delimiter = ";"
        elif "\t" in header:
            delimiter = "\t"
        elif "," in header:
            delimiter = ","
        else:
            logger.warning(
                "Unknown delimiter in JYSK file %s; skipping", entry.get("name")
            )
            return None

        try:
            store.items = self.parse_csv(text, delimiter=delimiter)
        except Exception as e:
            logger.error(
                "Failed to parse JYSK price list %s: %s", url, e, exc_info=True
            )
            return None

        if not store.items:
            logger.warning("No products parsed from JYSK file %s", entry.get("name"))
            return None

        return store

    def iter_stores(self, date: datetime.date):
        """
        Yield the chain's stores for the date, one at a time.

        The manifest is fetched once, then each store's file is downloaded and
        parsed. A file that fails is logged and skipped; the stores already
        yielded are kept.
        """
        manifest = self.get_manifest(date)
        for entry in manifest["files"]:
            try:
                store = self.get_store_prices(entry)
            except CrawlerBlocked:
                raise
            except Exception as e:
                logger.error(
                    "Error processing JYSK store %r: %s",
                    entry.get("name"),
                    e,
                    exc_info=True,
                )
                continue
            if store:
                yield store


if __name__ == "__main__":
    logging.basicConfig(level=logging.DEBUG)
    crawler = JyskCrawler()
    stores = crawler.crawl(datetime.date.today())
    print(stores[0])
    print(stores[0].items[0])
