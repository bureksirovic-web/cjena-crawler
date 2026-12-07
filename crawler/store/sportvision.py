import datetime
import io
import logging
import re
from csv import DictReader
from typing import Any, Generator, Optional
from urllib.parse import quote, unquote, urljoin

from bs4 import BeautifulSoup

from crawler.store.models import Store

from .base import BaseCrawler, CrawlerBlocked
from .cities import normalize_city

logger = logging.getLogger(__name__)


class SportVisionCrawler(BaseCrawler):
    """
    Crawler for Sport Vision store prices.

    Sport Vision publishes one CSV per store per day on its price list page
    (www.sportvision.hr/digitalni-cjenici), keeping roughly the last three
    weeks (21 days). The date and the store information are both encoded in
    the CSV filename, e.g.
    "30098672140_maloprodaja_josipa-jovica-93-21000-split_8316_roba_21_20261207_0600.csv".

    Two file formats are published side by side:

    * The newer one (most stores) has lowercase snake_case headers, is UTF-8
      without a BOM, and uses CRLF line endings:
      "naziv;sifra;marka;maloprodajna_cijena;posebni_oblik_prodaje;
      naziv_posebnog_oblika_prodaje;cijena_posebnog_oblika_prodaje;
      najmanja_cijena_u_30_dana;sidrena_cijena;datum_sidrene_cijene;barkod;
      dostupnost".
    * The older one (the Bani 75 store only) has quoted Croatian headers, is
      UTF-8 with a BOM, and uses LF line endings:
      "Naziv proizvoda;Šifra proizvoda;...;Informacija o dostupnosti
      proizvoda".

    The newer format has no unit price and no 30-day-low column; the older one
    has both but publishes 0 for the 30-day low outside of sale periods.

    The older format writes a backslash-escaped quote inside product names
    (JavaScript-style `\\"` instead of the CSV doubling `""`), which shifts
    some rows' fields; those lines are repaired before parsing. See
    `_repair_old_format`.
    """

    CHAIN = "sportvision"
    BASE_URL = "https://www.sportvision.hr"
    INDEX_URL = f"{BASE_URL}/digitalni-cjenici"

    # Be polite: at least 2 s between requests to the same host.
    REQUEST_DELAY = 2.0

    # NN 101/2026 / NN 132/2026 fields. The newer format publishes no unit
    # price, no 30-day low, and no sale flag; the older format publishes all.
    # Column names differ between the two formats; both spellings are accepted
    # (the maps are matched case-insensitively).
    PRICE_MAP = {
        "price": (
            (
                "maloprodajna_cijena",
                "Trenutna maloprodajna cijena - MPC",
            ),
            True,
        ),
        "unit_price": (
            (
                "cijena_za_jedinicu_mjere",
                "Cijena za jedinicu mjere",
            ),
            False,
        ),
        "special_price": (
            (
                "cijena_posebnog_oblika_prodaje",
                "Cijena posebnog oblika prodaje",
            ),
            False,
        ),
        "best_price_30": (
            (
                "najmanja_cijena_u_30_dana",
                "Najmanja cijena 30 dana ako je u posebnom obliku prodaje",
            ),
            False,
        ),
        "anchor_price": (
            (
                "sidrena_cijena",
                "Sidrena cijena",
            ),
            False,
        ),
    }

    FIELD_MAP = {
        "product": (
            (
                "naziv",
                "Naziv proizvoda",
            ),
            True,
        ),
        "product_id": (
            (
                "sifra",
                "Šifra proizvoda",
            ),
            True,
        ),
        "brand": (
            (
                "marka",
                "Brend proizvoda",
            ),
            False,
        ),
        "barcode": (
            (
                "barkod",
                "Bar-kod",
            ),
            False,
        ),
        # The newer format names the sale; the older format only has the
        # DA/NE flag (mapped to on_special below).
        "special_sale_type": ("naziv_posebnog_oblika_prodaje", False),
        "anchor_price_date": (
            (
                "datum_sidrene_cijene",
                "Datum sidrene cijene",
            ),
            False,
        ),
    }

    # The sale flag and the availability flag are DA/NE booleans.
    BOOL_MAP = {
        "on_special": (
            (
                "posebni_oblik_prodaje",
                "Informacija da li je proizvod u posebnom obliku prodaje",
            ),
            False,
        ),
        "available": (
            (
                "dostupnost",
                "Informacija o dostupnosti proizvoda",
            ),
            False,
        ),
    }

    # The newer format is the one most stores publish; its columns are the
    # baseline. The older format's columns are accepted as alternates above.
    REQUIRED_COLUMNS = [
        ("maloprodajna_cijena", "Trenutna maloprodajna cijena - MPC"),
        ("naziv", "Naziv proizvoda"),
        ("sifra", "Šifra proizvoda"),
    ]

    # Not required by NN 101/2026, so the chain may drop them. Both format
    # spellings are listed so neither file format warns about the other's.
    OPTIONAL_COLUMNS = [
        ("marka", "Brend proizvoda"),
        ("barkod", "Bar-kod"),
        ("sidrena_cijena", "Sidrena cijena"),
        ("datum_sidrene_cijene", "Datum sidrene cijene"),
        (
            "posebni_oblik_prodaje",
            "Informacija da li je proizvod u posebnom obliku prodaje",
        ),
        ("cijena_posebnog_oblika_prodaje", "Cijena posebnog oblika prodaje"),
        (
            "najmanja_cijena_u_30_dana",
            "Najmanja cijena 30 dana ako je u posebnom obliku prodaje",
        ),
        ("dostupnost", "Informacija o dostupnosti proizvoda"),
    ]

    # The filename encodes the store: "<OIB>_maloprodaja_<address>_<store_id>_
    # roba_<N>_<YYYYMMDD>_<HHMM>.csv". The address is hyphen-separated and may
    # itself contain a store number that looks like part of the address (e.g.
    # "ivanecko-naselje-2-28"), and the store id is a separate token.
    FILENAME_PATTERN = re.compile(
        r"^\d+_maloprodaja_(?P<address>.+)_(?P<store_id>\d+)"
        r"_roba_\d+_(?P<date>\d{8})_\d{4}\.csv$"
    )

    # The older format writes `\"` inside quoted names instead of the CSV
    # doubling `""`. Replacing `\"` with `""` restores correct CSV quoting.
    _OLD_FORMAT_MARKER = "Naziv proizvoda"

    def parse_store_from_filename(self, filename: str) -> Optional[Store]:
        """
        Extract store information from the CSV filename.

        The address slug is hyphen-separated (the older format uses an
        underscore between the street and the city, e.g. "bani-75_10000_ZAGREB").
        The first 5-digit token is the postal code; the tokens before it form
        the street address (last token is the number), the tokens after it the
        city.

        Args:
            filename: Name of the CSV file with store information

        Returns:
            Store object with parsed store information, or None if parsing fails
        """
        filename = filename.rsplit("/", 1)[-1]
        logger.debug(f"Parsing store information from filename: {filename}")

        m = self.FILENAME_PATTERN.match(filename)
        if not m:
            logger.warning(f"Filename doesn't match expected pattern: {filename}")
            return None

        address_slug = m["address"]
        store_id = m["store_id"]

        # Split on both hyphens and underscores: the older format separates the
        # street from the city with an underscore ("bani-75_10000_ZAGREB").
        tokens = re.split(r"[-_]", address_slug)

        # The first 5-digit token is the postal code.
        zip_indexes = [i for i, t in enumerate(tokens) if re.fullmatch(r"\d{5}", t)]
        if not zip_indexes:
            logger.warning(f"No postal code in filename address: {filename}")
            return None
        zip_index = zip_indexes[0]
        zipcode = tokens[zip_index]

        # Street address: tokens before the postal code; the last is the number.
        street_tokens = tokens[:zip_index]
        if not street_tokens:
            logger.warning(f"No street address in filename: {filename}")
            return None
        number = street_tokens[-1]
        street = " ".join(street_tokens[:-1])

        # City: tokens after the postal code, stopping at a repeated postal code
        # (two stores repeat their address, e.g. "svilajska-ulica-31a-31000-
        # osijek-31000-osijek").
        city_tokens = []
        for token in tokens[zip_index + 1 :]:
            if re.fullmatch(r"\d{5}", token):
                break
            city_tokens.append(token)
        if not city_tokens:
            logger.warning(f"No city in filename: {filename}")
            return None
        city = " ".join(city_tokens)

        street_address = f"{street} {number}".strip()
        canonical_city = normalize_city(city)

        store = Store(
            chain=self.CHAIN,
            store_id=store_id,
            name=f"Sport Vision {canonical_city}",
            store_type="store",
            city=canonical_city,
            street_address=street_address.title(),
            zipcode=zipcode,
            items=[],
        )

        logger.info(
            f"Parsed store: {store.name}, {store.store_type}, {store.city}, "
            f"{store.street_address}, {store.zipcode}"
        )
        return store

    def read_csv(self, text: str, delimiter: str = ",") -> DictReader:
        """
        Read CSV, preserving product names that span multiple lines.

        The older format quotes product names that contain a line break, e.g.
        "10KG DUMBBELL SET\\n1PC DUMBBELL HANDLE". The base class splits the
        text into lines first, which concatenates those names; feeding the
        whole text to the csv module keeps the break, which
        `normalize_whitespace` later turns into a single space.
        """
        return DictReader(io.StringIO(text), delimiter=delimiter)

    def fix_product_data(self, data: dict[str, Any]) -> dict[str, Any]:
        """
        Clean and transform product data, Sport Vision specific.

        The chain publishes a DA/NE sale flag rather than a sale name. When a
        row is on sale and no sale price is published, the published price is
        the sale price, so it is mirrored into special_price (the same pattern
        as Mueller and Konzum, issue #37).

        The chain publishes no quantity, unit or category, so they are filled
        with empty strings (the Product model requires them).

        The older format's anchor date "01.01.1970" is a sentinel for "no
        anchor price" and is dropped.
        """
        on_special = data.pop("on_special", None)

        # Quantity, unit and category are not published by this chain.
        data["quantity"] = ""
        data["unit"] = ""
        data["category"] = ""

        data = super().fix_product_data(data)

        # A DA sale flag with no published sale price: the listed price is the
        # sale price, so mirror it (the same pattern as Mueller, issue #37).
        if on_special and data.get("special_price") is None:
            data["special_price"] = data["price"]

        # The older format's sentinel date for "no anchor price".
        if data.get("anchor_price_date") == "1970-01-01":
            data["anchor_price_date"] = None

        return data

    def _repair_old_format(self, content: str) -> str:
        """
        Repair the older format's backslash-escaped quotes.

        The older format (Bani 75 store) writes product names with a
        JavaScript-style `\\"` instead of the CSV doubling `""`. This shifts
        some rows' fields. Replacing `\\"` with `""` restores correct CSV
        quoting. Only applied when the marker is present.

        Args:
            content: Raw CSV content

        Returns:
            Repaired CSV content, or the original if the marker is absent
        """
        if self._OLD_FORMAT_MARKER not in content:
            return content
        return content.replace('\\"', '""')

    def get_index(self, date: datetime.date) -> list[str]:
        """
        Return the URLs of all per-store CSV files for the given date.

        The price list page links each store's CSV individually, for roughly
        the last three weeks. The date is taken from the CSV filename.

        Raises:
            ValueError: If no price lists are found for the date.
        """
        content = self.fetch_text(self.INDEX_URL, encodings=["utf-8"])
        soup = BeautifulSoup(content, "html.parser")

        urls: list[str] = []
        available: set[datetime.date] = set()
        seen: set[str] = set()

        for link in soup.select('a[href$=".csv"]'):
            # Hrefs are absolute URLs (may contain raw spaces or diacritics,
            # so percent-encode them); a relative href resolves against the
            # index URL. quote(safe=":/") keeps the scheme colon intact —
            # quoting it would turn the absolute URL into a relative path.
            href = str(link["href"])
            if href.startswith(("http://", "https://")):
                url = quote(href, safe=":/")
            else:
                url = urljoin(self.INDEX_URL, quote(unquote(href), safe=":/"))
            if url in seen:
                continue
            seen.add(url)

            csv_date = self.date_from_csv_filename(unquote(url))
            if csv_date is None:
                logger.debug(f"No date found in CSV link, skipping: {url}")
                continue

            available.add(csv_date)
            if csv_date == date:
                urls.append(url)

        if not urls:
            raise ValueError(
                f"No price list found for {date} "
                f"(available: {[d.isoformat() for d in sorted(available)]})"
            )

        logger.info(f"Found {len(urls)} store price lists for {date}")
        return urls

    def date_from_csv_filename(self, filename: str) -> Optional[datetime.date]:
        """Extract the date embedded in a CSV filename or URL, if present."""
        filename = filename.rsplit("/", 1)[-1]
        m = self.FILENAME_PATTERN.match(filename)
        if not m:
            return None
        try:
            return datetime.datetime.strptime(m["date"], "%Y%m%d").date()
        except ValueError:
            return None

    def get_store_prices(self, url: str) -> Optional[Store]:
        """
        Download and parse a single store's CSV price list.

        Returns the store with its products, or None if the store info can't be
        parsed from the filename, the download fails, or the CSV can't be parsed.

        Raises:
            CrawlerBlocked: Upstream is refusing our requests.
        """
        filename = unquote(url).rsplit("/", 1)[-1]
        store = self.parse_store_from_filename(filename)
        if not store:
            logger.warning(f"Skipping CSV {filename} due to store parsing failure")
            return None

        try:
            text = self.fetch_text(url, encodings=["utf-8-sig"])
        except CrawlerBlocked:
            raise
        except Exception as e:
            logger.error(f"Failed to download {url}: {e}", exc_info=True)
            return None

        text = self._repair_old_format(text)

        try:
            store.items = self.parse_csv(text, delimiter=";")
        except Exception as e:
            logger.error(f"Failed to parse {url}: {e}", exc_info=True)
            return None

        return store

    def iter_stores(self, date: datetime.date) -> Generator[Store, None, None]:
        """
        Yield the chain's stores for the date, one at a time.

        crawl_chain writes each store as it comes and drops it, so only about
        one store is kept in memory.
        """
        for url in self.get_index(date):
            try:
                store = self.get_store_prices(url)
            except CrawlerBlocked as e:
                logger.error(f"Stopping the Sport Vision crawl: {e}")
                break
            if store:
                yield store

    def get_all_products(self, date: datetime.date) -> list[Store]:
        """
        Main method to fetch and parse all products from Sport Vision's price lists.

        Args:
            date: The date for which to fetch the price list

        Returns:
            List of Store objects, each containing its products

        Raises:
            ValueError: If no price lists are found or none can be parsed
        """
        return list(self.iter_stores(date))


if __name__ == "__main__":
    logging.basicConfig(level=logging.DEBUG)
    crawler = SportVisionCrawler()
    stores = crawler.get_all_products(datetime.date.today())
    print(stores[0])
    print(stores[0].items[0])
