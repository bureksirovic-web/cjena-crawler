"""
Adapter for Ljekarne Prima Pharme (primapharme.hr).

The chain publishes daily price lists under NN 101/2026 at
https://primapharme.hr/sidrene_cijene/. The index page links each branch's
current list through a "?prikazi=<file>" view link; the XML file itself is
served at the plain path https://primapharme.hr/sidrene_cijene/<file>.

File names come in two forms, both matched by FILE_PATTERN (the same shape
the gljz adapter publishes):

    <oib>_Ljekarna_<name>_<number>_Roba_001_<yyyymmdd>_<hhmm>.xml
    Ljekarna_<name>_<number>_001_<yyyymmdd>_<hhmmss>.xml

The OIB prefix and the "Roba" segment are absent from the older form, whose
time has six digits instead of four. Files ending in "_Usluge.xml" are
service lists, not goods, and are excluded by the pattern.

The XML is a <Cjenik> root with one <Artikl> per product. Measured on the
Put Brodarice 6 file of 2026-12-11 (8,734 articles): NazivArtikla,
SifraArtikla, Marka, MaloprodajnaCijena, PosebanOblikProdaje, Barkod,
SidrenaCijena and DatumSidreneCijene are present on every row;
JedinicaMjere and CijenaZaJedinicuMjere only on some; EanBarkod on 5,239 of
8,734 rows (never present but empty - it is either there or absent).

Barkod frequently carries a leading-zero 14-digit variant of the EAN in
EanBarkod; EanBarkod wins when present, and rows without a valid barcode get
the chain:product_id fallback (USE_CHAIN_ID_FOR_INVALID_GTIN).

The index page carries no store addresses beyond the file names, so city and
postal code are resolved from CENSUS_LOCATIONS below, keyed by branch number.
"""

import datetime
import logging
import re
from io import BytesIO
from typing import Generator, Optional
from urllib.parse import quote, unquote

from lxml import etree  # type: ignore

from crawler.store.models import Store

from .base import BaseCrawler, CrawlerBlocked

logger = logging.getLogger(__name__)

# Branch locations verified against the pharmacy census of 2026-12-11
# (87 primapharme.hr rows in the census file): each entry below is the one
# census row whose address matches the branch's file-name slug exactly and
# whose town matches the city the file name publishes. Branches not listed
# here have no census match - their spelling differs from the census
# (e.g. "B. Kašića 10" vs "Bartola Kašića 10") - so they keep the city the
# file name publishes and an empty postal code; nothing is guessed.
CENSUS_LOCATIONS: dict[str, tuple[str, str]] = {
    "10": ("Split", "21000"),  # Put Brodarice 6
    "40": ("Knin", "23400"),  # Kralja Tomislava 9
    "90": ("Gračac", "23440"),  # Nikole Tesle 23
    "100": ("Split", "21000"),  # Kralja Zvonimira 35
    "120": ("Čabar", "51306"),  # I.G.Kovačića 9
    "140": ("Ravna Gora", "51314"),  # Vatrogasna 21
    "160": ("Rijeka", "51000"),  # Riva boduli 1
    "170": ("Split", "21000"),  # Jobova 28
    "180": ("Dubrovnik", "20000"),  # Put Republike 12
    "190": ("Dubrava", "10342"),  # Avenija Dubrava 49
    "200": ("Split", "21000"),  # Kamila Tončića 4
    "230": ("Koška", "31224"),  # Matije Gupca 1
    "250": ("Gruda", "20215"),  # Gruda 47
    "300": ("Rijeka", "51000"),  # Kumičićeva 13
    "330": ("Zagreb", "10000"),  # B.Bušića 20
    "350": ("Zagreb", "10000"),  # Nova Ves 17
    "360": ("Josipdol", "47303"),  # Senjska 5
    "380": ("Gradec", "10345"),  # Gradec 13
    "400": ("Zagreb", "10000"),  # Pakoštanska 5
    "410": ("Sinj", "21230"),  # Put ferate 9
    "430": ("Mače", "49251"),  # Mače 81
    "460": ("Rakov Potok", "10436"),  # Karlovačka cesta 122
    "470": ("Zagreb", "10000"),  # Nehajska 16
    "480": ("Rijeka", "51000"),  # Cvetkov trg 1
    "510": ("Šibenik", "22000"),  # Trg Ivana Pavla II 2
    "520": ("Zagreb", "10000"),  # Kišpatićeva 12
    "610": ("Okrug Gornji", "21223"),  # 30.Svibnja 1
    "630": ("Županja", "32270"),  # Trg kralja Tomislava 16
    "660": ("Zagreb", "10000"),  # Korčulanska 2
    "680": ("Opatija", "51410"),  # Maršala Tita 77
    "700": ("Osijek", "31000"),  # Matije Gupca 1
    "710": ("Osijek", "31000"),  # Županijska 44
    "740": ("Sisak", "44000"),  # Franje Lovrića 20
    "770": ("Pula", "52100"),  # Marulićeva 9
    "780": ("Split", "21000"),  # Velebitska 123
    "800": ("Medulin", "52203"),  # Kamik 24
    "810": ("Rijeka", "51000"),  # Osječka 39
    "820": ("Bibinje", "23205"),  # Trg Tome Bulića 5
    "830": ("Čakovec", "40000"),  # I.G.Kovačića 20
    "840": ("Pula", "52100"),  # Flanatička 14
    "870": ("Zadar", "23000"),  # Molatska 8
    "880": ("Solin", "21210"),  # ULICA SVETOG DUJMA 9
    "890": ("Virovitica", "33000"),  # Sajmište 2
}


class PrimapharmeCrawler(BaseCrawler):
    """
    Crawler for Ljekarne Prima Pharme (primapharme.hr), 83 branches.

    The chain publishes each branch's daily goods list as an XML file linked
    from the index page. The crawler downloads the index once, keeps the
    latest file per branch for the requested date, and fetches those files
    one at a time, yielding each store as it is parsed.
    """

    CHAIN = "primapharme"
    BASE_URL = "https://primapharme.hr"
    INDEX_URL = f"{BASE_URL}/sidrene_cijene/"
    REQUEST_DELAY = 1.0  # be polite: at least 1s between requests

    # "<oib>_Ljekarna_<name>_<number>_Roba_001_<yyyymmdd>_<hhmm>.xml". The
    # OIB prefix and the "Roba" segment are absent from the older form, whose
    # time has six digits instead of four. Service lists end in
    # "_Usluge.xml" and are excluded by the pattern.
    FILE_PATTERN = re.compile(
        r"^(?:(?P<oib>\d+)_)?Ljekarna_(?P<name>.+)_(?P<number>\d+)"
        r"(?:_Roba)?_001_(?P<date>\d{8})_(?P<time>\d{4,6})\.xml$"
    )

    PRICE_MAP = {
        "price": ("MaloprodajnaCijena", False),
        "unit_price": ("CijenaZaJedinicuMjere", False),
        "anchor_price": ("SidrenaCijena", False),
    }

    FIELD_MAP = {
        "product": ("NazivArtikla", True),
        "product_id": ("SifraArtikla", True),
        "brand": ("Marka", False),
        "quantity": ("", False),  # not published
        "unit": ("JedinicaMjere", False),
        # EanBarkod wins over Barkod, which carries a leading-zero variant;
        # a row without a valid barcode gets the chain SKU fallback.
        "barcode": (["EanBarkod", "Barkod"], False),
        "category": ("", False),  # not published
        "special_sale_type": ("PosebanOblikProdajeNaziv", False),
        # The anchor price date is published per row, not in a header
        "anchor_price_date": ("DatumSidreneCijene", False),
    }

    # PosebanOblikProdaje is a DA/NE flag; the chain names the special form
    # of sale in PosebanOblikProdajeNaziv ("Popust u periodu") on sale rows.
    # On sale rows the published price is the sale price, so the flag turns
    # into special_price in fix_product_data (like Instar). Availability is
    # not published.
    BOOL_MAP = {
        "on_special": ("PosebanOblikProdaje", False),
    }

    REQUIRED_COLUMNS = [
        "MaloprodajnaCijena",
        "SidrenaCijena",
        "NazivArtikla",
        "SifraArtikla",
        "Marka",
        "Barkod",
        "PosebanOblikProdaje",
    ]

    # Not required by NN 101/2026, so the chain may drop them when it
    # switches. The unit tags are row-optional in this format: many articles
    # carry no JedinicaMjere / CijenaZaJedinicuMjere, and the rows without
    # them are per-piece goods where the base unit_price = price fallback is
    # the right value. EanBarkod is absent on rows without a barcode.
    # PosebanOblikProdajeNaziv stays out of this list: it is present only on
    # sale rows, so a file whose first article is not on sale lacks it by
    # design, and a per-file warning would be noise.
    OPTIONAL_COLUMNS = [
        "JedinicaMjere",
        "CijenaZaJedinicuMjere",
        "EanBarkod",
        "DatumSidreneCijene",
    ]

    # No header states an anchor date; each row carries one in
    # DatumSidreneCijene, which parse_anchor_date reads per row.
    ANCHOR_PRICE_DATE = None

    # The feed's Barkod column holds pharmacy-internal codes on some rows;
    # export the chain SKU when there is no valid GTIN.
    USE_CHAIN_ID_FOR_INVALID_GTIN = True

    @staticmethod
    def parse_price(price_str: str | None, required: bool = True):
        # Unit prices are published as "2.02 €/kom"; keep the numeric part.
        if price_str and "/" in price_str:
            price_str = price_str.split("/", 1)[0]
        return BaseCrawler.parse_price(price_str, required=required)

    def fix_product_data(self, data: dict) -> dict:
        on_special = data.pop("on_special", None)
        data = super().fix_product_data(data)

        # One price column plus a DA/NE flag: on sale rows the published price
        # is the sale price, and the regular price is not published.
        if on_special:
            data["special_price"] = data["price"]

        return data

    def parse_store_from_filename(self, url: str) -> Optional[Store]:
        """
        Extract the pharmacy store from the file name.

        Args:
            url: URL of the store's XML price list

        Returns:
            Store object with parsed store information, or None if parsing
            fails
        """
        filename = unquote(url.rsplit("/", 1)[-1])
        m = self.FILE_PATTERN.match(filename)
        if not m:
            logger.warning(f"Filename doesn't match expected pattern: {filename}")
            return None

        # The address part uses "-" as a separator; the trailing alphabetic
        # tokens are the city when the address carries one, e.g.
        # "Put-Brodarice-6" (no city) or "Trg-Tome-Bulića-5-Bibinje".
        name = m["name"].replace("_", " ").strip()
        parts = [part for part in name.split("-") if part]
        city_tokens: list[str] = []
        while (
            parts
            and len(city_tokens) < 3
            and not any(character.isdigit() for character in parts[-1])
            and any(character.isalpha() for character in parts[-1])
        ):
            city_tokens.insert(0, parts.pop())
        street_address = " ".join(parts)

        # City and postal code from the census-verified map when the branch
        # is listed; otherwise the city the file name publishes, with no
        # postal code rather than a guessed one.
        location = CENSUS_LOCATIONS.get(m["number"])
        if location is not None:
            city, zipcode = location
        else:
            city, zipcode = " ".join(city_tokens), ""

        store = Store(
            chain=self.CHAIN,
            store_id=m["number"],
            name=f"Ljekarna Prima Pharme {m['number']}",
            store_type="pharmacy",
            city=city,
            street_address=street_address,
            zipcode=zipcode,
            items=[],
        )

        logger.info(
            f"Parsed store: {store.name}, {store.store_type}, {store.city}, "
            f"{store.street_address}"
        )
        return store

    @staticmethod
    def _normalize_time(time: str) -> str:
        """Normalize a zero-padded HHMM or HHMMSS time to HHMMSS."""
        return time.ljust(6, "0") if len(time) == 4 else time

    def parse_index(self, html: str, date: datetime.date) -> list[str]:
        """
        Find the day's file for each branch on the index page.

        The index links the current files through "?prikazi=<file>" view
        links; the files themselves are served at the plain path. A branch
        with several files for the date keeps the one published last;
        branches without a file for the date are simply absent.

        Links that do not name a file of this chain - traversal paths,
        foreign hosts, absolute URLs - are rejected before anything is
        fetched.

        Raises:
            ValueError: If no file for the date is linked at all
        """
        best: dict[str, tuple[str, str]] = {}  # branch number -> (time, url)
        available: set[datetime.date] = set()

        for href in re.findall(r'href="\?prikazi=([^"]+)"', html):
            # Reject traversal and foreign-host links: the value must be a
            # bare file name, not a path or a URL.
            decoded = unquote(href)
            if (
                not decoded
                or "/" in decoded
                or "\\" in decoded
                or ":" in decoded
                or ".." in decoded
            ):
                logger.debug(f"Skipping link, not a plain file name: {href}")
                continue

            m = self.FILE_PATTERN.match(decoded)
            if not m:
                logger.debug(f"Skipping link, filename did not match pattern: {href}")
                continue

            try:
                file_date = datetime.date(
                    int(m["date"][:4]), int(m["date"][4:6]), int(m["date"][6:])
                )
            except ValueError:
                logger.debug(f"Skipping link, invalid date in file name: {href}")
                continue
            available.add(file_date)

            if file_date != date:
                continue

            number = m["number"]
            previous = best.get(number)
            # Times are zero-padded HHMM (old form: HHMMSS); normalize to a
            # full HHMMSS timestamp (four digits = HHMM00) so the two forms
            # sort correctly against each other AND a same-minute pair with
            # different seconds does not keep the earlier-published link.
            if previous is None or self._normalize_time(
                m["time"]
            ) > self._normalize_time(previous[0]):
                best[number] = (m["time"], self.INDEX_URL + quote(decoded, safe="-._"))

        if not best:
            raise ValueError(
                f"No price list found for {date} "
                f"(available: {[d.isoformat() for d in sorted(available)]})"
            )

        urls = [url for _time, url in best.values()]
        logger.info(f"Found {len(urls)} price lists for {date}")
        return urls

    def parse_xml(self, content: bytes, store: Store) -> Optional[Store]:
        """
        Parse one store's XML price list into the store object.

        Args:
            content: XML content as bytes
            store: Store object to fill with products

        Returns:
            The store with its products, or None if parsing fails
        """
        try:
            root = etree.fromstring(content)

            product_elems = root.xpath("//Artikl")
            self.check_xml_columns(product_elems)

            products = []
            for product_elem in product_elems:
                try:
                    products.append(self.parse_xml_product(product_elem))
                except Exception as e:
                    logger.warning(
                        f"Failed to parse product: {etree.tostring(product_elem)}: {e}",
                        exc_info=True,
                    )
                    continue

            store.items = products
            logger.debug(f"Parsed {len(products)} products for store {store.name}")
            return store

        except Exception as e:
            logger.error(f"Failed to parse XML: {e}", exc_info=True)
            return None

    def fetch_xml(self, url: str) -> bytes:
        """Download an XML file and return its raw bytes."""
        buffer = BytesIO()
        self.fetch_binary(url, buffer)
        return buffer.getvalue()

    def iter_stores(self, date: datetime.date) -> Generator[Store, None, None]:
        """
        Fetch the day's price lists and yield the stores one at a time.

        Args:
            date: The date for which to fetch the price lists

        Yields:
            Store objects, each with its products.

        Raises:
            ValueError: If the index page links no file for the date
            CrawlerBlocked: Upstream is refusing our requests
            httpx.HTTPError: If the index page cannot be downloaded
        """
        html = self.fetch_text(self.INDEX_URL)
        urls = self.parse_index(html, date)

        for url in urls:
            store = self.parse_store_from_filename(url)
            if not store:
                logger.warning(f"Skipping {url} due to store parsing failure")
                continue

            # A store that fails after the retries is skipped, not the chain
            try:
                content = self.fetch_xml(url)
            except CrawlerBlocked:
                raise
            except Exception as e:
                logger.error(f"Error downloading {url}: {e}", exc_info=True)
                continue

            parsed = self.parse_xml(content, store)
            if parsed:
                yield parsed


if __name__ == "__main__":
    logging.basicConfig(level=logging.DEBUG)
    crawler = PrimapharmeCrawler()
    stores = crawler.get_all_products(datetime.date.today())
    print(stores[0])
    print(stores[0].items[0])
