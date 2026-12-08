import datetime
import logging
import re
from typing import Generator, Optional
from urllib.parse import unquote, urljoin

from bs4 import BeautifulSoup

from crawler.store.models import Store

from .base import BaseCrawler, CrawlerBlocked

logger = logging.getLogger(__name__)

# Per-store price list file names. Two generations exist:
#   since 2026-12-02:  36998794856_prodavaonica_Lesnina_Globetka_BB_40000_Cakovec_KC_0001_20261207_203008.csv
#   until 2026-12-01: prodavaonica_Lesnina_Jablanova_19_31000_Osijek_KI_0001_20261117_155541.csv
# The company OIB prefix was added on 2026-12-02 together with the anchor
# column rename. The store type token is "webshop" for the online store and
# "prodavaonica" for the physical stores; the token before "_0001_" is the
# chain's own store code (KC, KV, ..., XL), unique per location.
#
# The two services lists (vehicle rental and services, negative OIB prefix,
# no store type token) carry a different header with no product identity, so
# the pattern below excludes them by requiring the store type token.
STORE_FILE_PATTERN = re.compile(
    r"^(?:(?P<oib>\d{11})_)?(?P<store_type>prodavaonica|webshop)_Lesnina_"
    r"(?P<address>.+)_(?P<code>[A-Za-z0-9]+)_0001_"
    r"(?P<date>\d{8})_(?P<time>\d{4,6})\.csv$"
)

ZIP_TOKEN_PATTERN = re.compile(r"^\d{5}$")


class LesninaXxxlCrawler(BaseCrawler):
    """
    Crawler for Lesnina XXXL price lists.

    Lesnina publishes one CSV per store per day under an ungated directory
    index at https://www.xxxlesnina.hr/cjenici/ (nginx autoindex; verified
    2026-12-08: 200 with any user agent, and the files themselves answer
    any UA on their correct paths). Two site quirks, both measured
    2026-12-08: a request for a price-list file name WITHOUT the /cjenici/
    directory falls through to the webshop SPA, which answers 200 with an
    HTML page instead of the file; and Cloudflare 403s non-browser clients
    on some site paths, so a browser UA is set and a 403 is retried as a
    rate limit rather than treated as a ban (Pevex convention). Each file
    covers one store; the file name carries the store type, address and the
    chain's store code. The index keeps a rolling window of roughly a month,
    and a store may be re-uploaded several times in one day (the latest
    upload wins).

    The CSVs are UTF-8 without BOM (the services lists have a BOM but are
    not ingested), semicolon-separated, with the NN 101/2026 header:

        Naziv proizvoda;Šifra;Marka;Jedinica mjere;
        Cijena za jedinicu mjere (ako je primjenjivo);Maloprodajna cijena;
        Poseban oblik prodaje (DA/NE);Naziv posebnog oblika prodaje;
        Bazna cijena;Barkod (ako ima);Dostupnost (dostupan ili nedostupan)

    The anchor price column was renamed on 2026-12-02, from "Sidrena cijena"
    to "Bazna cijena" (same values); both names are accepted. Neither header
    states a date for the anchor price, so anchor_price_date stays None.

    On sale rows (Poseban oblik prodaje = DA) the published Maloprodajna
    cijena is the sale price and the anchor price is the regular price;
    special_price is set to the published price, as in Pevex. The sale name
    ("Akcija" in every sale row measured) is published in Naziv posebnog
    oblika prodaje.

    Measured on the full 2026-12-07 store file (181,643 rows): every row has
    a price, a Šifra (unique within the file) and an availability flag; the
    unit column is present but empty in 99% of rows; 13,633 rows have an
    empty barcode (synthetic chain:code at output time) and 3,162 rows carry
    the all-zeros placeholder 0000000000000, which is kept as published (the
    importer documents all-zeros as a degenerate code, not restricted).

    The unit values are published as-is ("Kom", "KPU", "m²", "l", "KG",
    ...); chain_products.unit has no CHECK constraint, so they pass through
    to the database unchanged.
    """

    CHAIN = "lesnina_xxxl"
    BASE_URL = "https://www.xxxlesnina.hr"
    INDEX_URL = f"{BASE_URL}/cjenici/"

    # Cloudflare answers some site paths with a 403 challenge to non-browser
    # clients (measured 2026-12-08); the price-list files themselves accept
    # any UA. A browser UA is set anyway, and a 403 is retried as a rate
    # limit rather than treated as a ban.
    USER_AGENT = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    )

    # One request per store per day plus the index; keep requests apart.
    REQUEST_DELAY = 2.0

    # A Cloudflare challenge 403 is transient, not a ban: retry it like any
    # other rate limit (Pevex convention). A sustained 403 exhausts
    # MAX_RETRIES and fails the chain with the last status.
    BLOCKED_STATUS = frozenset()
    RETRY_STATUS = frozenset({408, 425, 429, 403})

    # The anchor column rename of 2026-12-02: "Sidrena cijena" until then,
    # "Bazna cijena" since. First present name wins.
    ANCHOR_COLUMN = ("Bazna cijena", "Sidrena cijena")

    PRICE_MAP = {
        "price": ("Maloprodajna cijena", True),
        "unit_price": ("Cijena za jedinicu mjere (ako je primjenjivo)", False),
        "anchor_price": (ANCHOR_COLUMN, False),
    }

    FIELD_MAP = {
        "product": ("Naziv proizvoda", True),
        "product_id": ("Šifra", True),
        # Empty in ~24% of the rows of both measured files.
        "brand": ("Marka", False),
        # Present in every measured file but empty in 99% of the rows of the
        # 2026-12-07 file; row-optional.
        "unit": ("Jedinica mjere", False),
        # Empty in ~8% of rows and the all-zeros placeholder in ~2%; both are
        # kept as published, an empty one becomes the synthetic chain:code.
        "barcode": ("Barkod (ako ima)", False),
        # Not published by Lesnina.
        "category": ("", False),
        "quantity": ("", False),
        "special_sale_type": ("Naziv posebnog oblika prodaje", False),
    }

    # DA/NE flag; there is no separate special price column (see the class
    # docstring), so fix_product_data sets special_price = price on DA rows.
    BOOL_MAP = {
        "on_special": ("Poseban oblik prodaje (DA/NE)", False),
        "available": ("Dostupnost (dostupan ili nedostupan)", False),
    }

    # The anchor price, the sale flag and the availability are what issues
    # #507/#509 depend on and are published in every measured file; a file
    # missing one is a breaking format change.
    REQUIRED_COLUMNS = [
        "Naziv proizvoda",
        "Šifra",
        "Maloprodajna cijena",
        ANCHOR_COLUMN,
        "Poseban oblik prodaje (DA/NE)",
        "Dostupnost (dostupan ili nedostupan)",
        "Barkod (ako ima)",
        "Jedinica mjere",
    ]

    # Not required by NN 101/2026, or empty in most rows.
    OPTIONAL_COLUMNS = [
        "Marka",
        "Cijena za jedinicu mjere (ako je primjenjivo)",
        "Naziv posebnog oblika prodaje",
    ]

    def __init__(self):
        super().__init__()
        self.client.headers.update(
            {
                "User-Agent": self.USER_AGENT,
                "Accept-Language": "hr,en;q=0.9",
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            }
        )

    def fix_product_data(self, data: dict) -> dict:
        on_special = data.pop("on_special", None)
        data = super().fix_product_data(data)

        # One price column plus the DA/NE flag: on sale rows the published
        # price is the sale price, and the regular price is the anchor price.
        if on_special:
            data["special_price"] = data["price"]

        return data

    def get_index(self, date: datetime.date) -> list[str]:
        """
        Return the URLs of the store price lists for the given date.

        The directory index links one file per store per day over a rolling
        window of roughly a month. A store re-uploaded several times in one
        day contributes only its latest file (by the time in its name).

        Raises:
            ValueError: If the index holds no file for the date.
        """
        content = self.fetch_text(self.INDEX_URL)
        soup = BeautifulSoup(content, "html.parser")

        # code -> (time, url); the latest upload per store wins.
        chosen: dict[str, tuple[str, str]] = {}
        available: set[datetime.date] = set()

        for link in soup.select('a[href$=".csv"]'):
            href = str(link["href"])
            filename = unquote(href.split("?", 1)[0]).rsplit("/", 1)[-1]

            m = STORE_FILE_PATTERN.match(filename)
            if not m:
                # The services lists and anything the pattern does not know.
                continue

            file_date = datetime.date(
                int(m["date"][:4]), int(m["date"][4:6]), int(m["date"][6:])
            )
            available.add(file_date)
            if file_date != date:
                continue

            code = m["code"]
            time = m["time"]
            if code not in chosen or time > chosen[code][0]:
                # The hrefs are relative to the index directory; urljoin
                # keeps the /cjenici/ path, which the site needs: a request
                # for the same file name without the directory falls through
                # to the webshop SPA, which answers 200 with an HTML page
                # instead of the file (measured 2026-12-08).
                chosen[code] = (time, urljoin(self.INDEX_URL, href))

        if not chosen:
            raise ValueError(
                f"No Lesnina price lists found for {date} "
                f"(available: {[d.isoformat() for d in sorted(available)]})"
            )

        logger.info(
            f"Found {len(chosen)} Lesnina price lists for {date}: {sorted(chosen)}"
        )
        return [chosen[code][1] for code in sorted(chosen)]

    @staticmethod
    def parse_store_info(filename: str) -> Optional[Store]:
        """
        Build the Store identity from a price list file name.

        The address tokens between "Lesnina" and the store code are split
        into street and city around the last five-digit token (the postal
        code); a name without one keeps the whole address as the street.

        Returns None for a name the pattern does not recognize.
        """
        m = STORE_FILE_PATTERN.match(filename)
        if not m:
            return None

        tokens = m["address"].split("_")
        zip_index = next(
            (
                i
                for i in range(len(tokens) - 1, -1, -1)
                if ZIP_TOKEN_PATTERN.match(tokens[i])
            ),
            None,
        )
        if zip_index is None:
            street = " ".join(tokens)
            zipcode = ""
            city = ""
        else:
            street = " ".join(tokens[:zip_index])
            zipcode = tokens[zip_index]
            city = " ".join(tokens[zip_index + 1 :])

        return Store(
            chain=LesninaXxxlCrawler.CHAIN,
            store_id=m["code"],
            name=f"Lesnina {street} {city}".strip(),
            store_type="webshop" if m["store_type"] == "webshop" else "store",
            city=city,
            street_address=street,
            zipcode=zipcode,
        )

    def get_store_prices(self, url: str) -> Optional[Store]:
        """
        Download and parse one store's price list.

        Returns the store with its products, or None if the download or the
        CSV cannot be parsed. The store identity comes from the file name;
        an unrecognized name falls back to an empty store of the URL's last
        path segment, so its prices are not lost.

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

        filename = unquote(url).rsplit("/", 1)[-1]
        store = self.parse_store_info(filename)
        if store is None:
            logger.error(f"Unrecognized Lesnina file name: {filename}")
            return None

        header = text.splitlines()[0] if text else ""
        if header.lstrip()[:1] == "<":
            # The site answers unknown paths with the webshop SPA page (200 +
            # HTML), so a wrong URL looks like a success until parsed.
            logger.warning(f"{url} returned HTML, not a price list; ignoring")
            return None
        if "\t" in header:
            delimiter = "\t"
        elif ";" in header:
            delimiter = ";"
        elif "," in header:
            delimiter = ","
        else:
            logger.warning(f"Unknown delimiter in CSV: {url}; ignoring")
            return None

        try:
            store.items = self.parse_csv(text, delimiter=delimiter)
        except Exception as e:
            logger.error(f"Failed to parse {url}: {e}", exc_info=True)
            return None

        return store

    def iter_stores(self, date: datetime.date) -> Generator[Store, None, None]:
        try:
            urls = self.get_index(date)
        except CrawlerBlocked as e:
            logger.error(f"Stopping the Lesnina crawl: {e}")
            return

        for url in urls:
            try:
                store = self.get_store_prices(url)
            except CrawlerBlocked as e:
                logger.error(f"Stopping the Lesnina crawl: {e}")
                return
            if store:
                yield store

    def get_all_products(self, date: datetime.date) -> list[Store]:
        """
        Main method to fetch and parse all store price lists for the date.

        Args:
            date: The date for which to fetch the price lists

        Returns:
            List of Store objects, one per store publishing that date.

        Raises:
            ValueError: If no price list is found or none can be parsed
        """
        stores = list(self.iter_stores(date))
        if not stores:
            raise ValueError(f"No valid price list found for {date}")
        return stores


if __name__ == "__main__":
    logging.basicConfig(level=logging.DEBUG)
    crawler = LesninaXxxlCrawler()
    stores = crawler.get_all_products(datetime.date.today())
    for store in stores:
        print(store, len(store.items))
