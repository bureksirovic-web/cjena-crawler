import datetime
import logging
import re
from urllib.parse import urljoin

from bs4 import BeautifulSoup
from lxml import etree  # type: ignore

from crawler.store.models import Store

from .base import BaseCrawler

logger = logging.getLogger(__name__)


class EkupiCrawler(BaseCrawler):
    """
    Crawler for eKupi d.o.o. (national webshop).

    eKupi publishes its daily price list as a single XML file on
    www.ekupi.hr/hr/price-list-report, which keeps roughly the last 30 days
    as required by NN 101/2026 (now NN 132/2026). The page is server-rendered
    HTML with direct links to the files; the file names carry the company
    OIB, the webshop address, the store code (WEB01), a sequence number, and
    the date and time, e.g.
    "67567085531-ekupi-d.o.o-internetska-trgovina-Buzinski-prilaz-10-10010-Buzin-WEB01-CJENIK-ROBE-069-20261207-0700.xml".

    The XML has one <product> per row with lowercase snake_case tags:
    naziv, sifra, marka, jedinica_mjere, cijena_za_jedinicu_mjere, mpc,
    poseban_oblik_prodaje (DA/NE), naziv_posebnog_oblika_prodaje,
    sidrena_cijena, sidreni_datum, barkod, dostupnost (DOSTUPNO/NEDOSTUPNO).
    Prices use a decimal point. There is no separate sale price column: on
    rows flagged DA the published price is the sale price, so it is mirrored
    into special_price (the Konzum/Pet Centar pattern).

    The chain is a single webshop, not per-store lists; the store details
    come from the file name.
    """

    CHAIN = "ekupi"
    BASE_URL = "https://www.ekupi.hr"
    INDEX_URL = f"{BASE_URL}/hr/price-list-report"

    TIMEOUT = 120.0  # The file is ~28 MB
    REQUEST_DELAY = 2.0  # Be polite to the retailer

    # The date and time at the end of the file name: "...-20261207-0700.xml".
    DATE_PATTERN = re.compile(r"-(\d{8})-(\d{4})\.xml$")
    # The store code before the list type: "...-WEB01-CJENIK-ROBE-...".
    STORE_PATTERN = re.compile(r"-([A-Z0-9]+)-CJENIK-ROBE-\d{3}-")

    # Words describing the kind of sale in the file name, between the company
    # name and the address: "...-ekupi-d.o.o-internetska-trgovina-Buzinski-...".
    SCOPE_WORDS = frozenset({"internetska", "trgovina", "maloprodaja", "webshop"})

    PRICE_MAP = {
        "price": ("mpc", False),
        "unit_price": ("cijena_za_jedinicu_mjere", False),
        "anchor_price": ("sidrena_cijena", False),
    }

    FIELD_MAP = {
        "product": ("naziv", True),
        "product_id": ("sifra", True),
        "brand": ("marka", False),
        # Not published as separate tags; part of the name.
        "quantity": ("", False),
        "unit": ("jedinica_mjere", False),
        "barcode": ("barkod", False),
        "category": ("", False),
        "special_sale_type": ("naziv_posebnog_oblika_prodaje", False),
        # The anchor date is published per row.
        "anchor_price_date": ("sidreni_datum", False),
    }

    BOOL_MAP = {
        "available": ("dostupnost", False),
        # <poseban_oblik_prodaje> is a DA/NE flag; on DA rows the published
        # price is the sale price (mirrored in fix_product_data).
        "on_special": ("poseban_oblik_prodaje", False),
    }

    # The NN 101/2026 fields the file carries: name, code, brand, unit,
    # price, sale flag, anchor price, barcode and availability.
    REQUIRED_COLUMNS = [
        "naziv",
        "sifra",
        "marka",
        "jedinica_mjere",
        "mpc",
        "sidrena_cijena",
        "barkod",
        "dostupnost",
        "poseban_oblik_prodaje",
    ]

    # The unit price is required only "ako je primjenjivo" (NN 132/2026) and
    # is empty in most rows; the sale name and the anchor date are
    # supplementary. The chain may drop them.
    OPTIONAL_COLUMNS = [
        "cijena_za_jedinicu_mjere",
        "naziv_posebnog_oblika_prodaje",
        "sidreni_datum",
    ]

    # <sidrena_cijena> states no date; each row has one in <sidreni_datum>.
    ANCHOR_PRICE_DATE = None

    PRICE_TAGS = ("mpc", "cijena_za_jedinicu_mjere", "sidrena_cijena")

    def __init__(self):
        super().__init__()
        self._skipped_no_price = 0

    def keep_xml_row(self, elem) -> bool:
        """
        Decide whether an XML product element is a row to keep.

        Rows with no price at all (all three price tags empty) are not
        products for sale; skipping them keeps them out of the per-row error
        log. Named ``keep_xml_row`` rather than an override of ``keep_row``
        because the base filter takes a CSV row (``dict[str, str]``) while
        this one takes an lxml element (ty: invalid-method-override).
        """
        return any(self._xml_text(elem, [tag]).strip() for tag in self.PRICE_TAGS)

    def fix_product_data(self, data: dict) -> dict:
        """Mirror the sale price for rows flagged DA/NE."""
        on_special = data.pop("on_special", None)
        data = super().fix_product_data(data)

        # One price column plus a DA/NE flag and the name of the sale: on
        # flagged rows the published price is the sale price, and the regular
        # pre-promo price is not published. Mirroring it into special_price
        # keeps the "on sale" signal for the fake-sale check (issue #507).
        if on_special and data.get("special_price") is None:
            data["special_price"] = data["price"]

        return data

    def get_file_urls(self, date: datetime.date) -> list[str]:
        """
        Find the price list file(s) for the date on the index page.

        Args:
            date: The date of the price list

        Returns:
            URLs of the goods lists ("CJENIK-ROBE") for the date, newest
            sequence number first

        Raises:
            ValueError: If the index page has no file for the date
        """
        soup = BeautifulSoup(self.fetch_text(self.INDEX_URL), "html.parser")

        day = date.strftime("%Y%m%d")
        found: list[tuple[int, str]] = []
        for link in soup.select("a[href]"):
            href = str(link["href"])
            # The links carry a "?attachment=true" query string
            path = href.split("?", 1)[0]
            if ".xml" not in path or "CJENIK-ROBE" not in path:
                continue

            m = self.DATE_PATTERN.search(path)
            if not m or m.group(1) != day:
                continue

            seq = re.search(r"CJENIK-ROBE-(\d{3})-", path)
            if seq is None:
                logger.warning(f"Skipping {href}: no sequence number in the name")
                continue

            found.append((int(seq.group(1)), urljoin(self.INDEX_URL, href)))

        if not found:
            raise ValueError(f"No eKupi price list found for {date:%Y-%m-%d}")

        if len(found) > 1:
            logger.info(f"eKupi has {len(found)} files for {date}, taking the latest")

        found.sort(key=lambda item: item[0], reverse=True)
        return [url for _sequence, url in found]

    def parse_store(self, url: str) -> Store:
        """
        Build the webshop store from its price list file name.

        The file name is laid out as
        OIB-company-scope-street-number-zipcity-store-CJENIK-ROBE-seq-date-time:
        "67567085531-ekupi-d.o.o-internetska-trgovina-Buzinski-prilaz-10-10010-Buzin-WEB01-CJENIK-ROBE-069-20261207-0700.xml".
        The XML itself carries no store information.

        Args:
            url: URL of the price list file

        Returns:
            Store with the details published in the file name, or empty
            details when the name doesn't carry them
        """
        name = url.rsplit("/", 1)[-1].split("?")[0]

        store_match = self.STORE_PATTERN.search(name)
        store_id = store_match.group(1) if store_match else ""

        store = Store(
            chain=self.CHAIN,
            store_id=store_id,
            name=f"eKupi webshop {store_id}".strip(),
            store_type="webshop",
            city="",
            street_address="",
            zipcode="",
            items=[],
        )

        # The first exactly-five-digit token is the postal code; the city
        # follows it and the street number precedes it.
        tokens = name.removesuffix(".xml").split("-")
        zip_idx = next(
            (i for i, token in enumerate(tokens) if re.fullmatch(r"\d{5}", token)),
            None,
        )
        if zip_idx is None or zip_idx + 1 >= len(tokens) or zip_idx < 2:
            logger.warning(f"Could not parse the eKupi store address from {name}")
            return store

        store.zipcode = tokens[zip_idx]
        store.city = tokens[zip_idx + 1].capitalize()
        if not re.fullmatch(r"\d+", tokens[zip_idx - 1]):
            logger.warning(f"Could not parse the eKupi store address from {name}")
            return store

        # The street runs from the end of the company part (and any scope
        # words after it) to the street number.
        start = tokens.index("d.o.o") + 1 if "d.o.o" in tokens else 0
        while start < zip_idx - 1 and tokens[start].lower() in self.SCOPE_WORDS:
            start += 1
        store.street_address = " ".join(tokens[start:zip_idx])

        return store

    def parse_xml(self, content: str, url: str) -> Store:
        """
        Parse the XML price list into a Store with its products.

        Args:
            content: XML content as a string
            url: URL the content was downloaded from; the file name carries
                the store details

        Returns:
            Store object with parsed product information

        Raises:
            ValueError: If the XML structure is not the expected one
        """
        store = self.parse_store(url)

        # The declaration says UTF-8; lxml rejects a str that carries one,
        # so parse the bytes back.
        root = etree.fromstring(content.encode("utf-8"))

        product_elems = root.xpath("//product")
        self.check_xml_columns(product_elems)

        products = []
        for product_elem in product_elems:
            if not self.keep_xml_row(product_elem):
                self._skipped_no_price += 1
                continue
            try:
                products.append(self.parse_xml_product(product_elem))
            except Exception as e:
                logger.warning(
                    f"Failed to parse product: {etree.tostring(product_elem)}: {e}",
                    exc_info=True,
                )
                continue

        store.items = products
        if self._skipped_no_price:
            logger.info(f"eKupi: skipped {self._skipped_no_price} rows without a price")
        logger.debug(f"Parsed {len(products)} products for {store.name}")
        return store

    def iter_stores(self, date: datetime.date):
        """
        Fetch eKupi's price list and yield the webshop store.

        Args:
            date: The date for which to fetch the price list

        Yields:
            A single Store with its products.

        Raises:
            httpx.HTTPError: If the price list cannot be downloaded
            ValueError: If no file is published for the date
        """
        urls = self.get_file_urls(date)
        content = self.fetch_text(urls[0], encodings=["utf-8"])
        yield self.parse_xml(content, urls[0])


if __name__ == "__main__":
    logging.basicConfig(level=logging.DEBUG)
    crawler = EkupiCrawler()
    stores = crawler.crawl(datetime.date.today())
    print(stores[0])
    print(stores[0].items[0])
