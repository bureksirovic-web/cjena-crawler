"""
Batch adapters for the nine small pharmacies of issue #453.

One shared module, one base class (``SmallPharmacyCrawler``) and one
configured subclass per pharmacy, as the issue's guide asks. The nine
publish single, site-wide price lists (no per-branch files): one store
per chain, built from the 2026-12-11 pharmacy census, with coordinates
never invented (#93 precedent; geocoding and the staging load are
deferred to #464).

The chains publish three shapes, all covered by the base:

* The NN 132/2026 column set (naziv, sifra, marka, neto_kolicina,
  jedinica_mjere, maloprodajna_cijena, poseban(obli)…, barkod,
  ean_barkod, bazna_cijena) as CSV (Natura, Galešić) or XML
  (Biofarm, Elbi Medikal, Plantak). "bazna_cijena" is the NN anchor
  price; the header states no reference date, so ANCHOR_PRICE_DATE
  stays None.
* Dajković: a five-column CSV whose price and anchor column headers
  carry the reference date ("Cijena za jedinicu mjere na dan 12. 12.
  2026."), which changes between publications (the issue body already
  shows 11. 12. where the 2026-12-11 capture shows 12. 12.). The dated
  headers are matched by pattern and renamed to the stable NN names;
  the anchor date is taken from the header the chain publishes.
* Karlovac: a CSV with its own column names and a dated anchor column
  ("Cijena na 10.9.2026.") taken as ANCHOR_PRICE_DATE; Kemig4U: a
  SKU-variant CSV with its own availability vocabulary ("Na zalihi" /
  "Nema na zalihi") whose file is discovered from the chain's price-list
  index; Građevinska apoteka: an XML with its own schema, whose identity
  is the always-present ``id`` tag (not ``sku``, which is mostly empty).

Product identity (``product_id``): the published sifra/id/SKU. Where the
chain publishes it empty (measured: Elbi 777/778, Plantak 2920/7011,
Natura 23/51, Karlovac 141/2816 rows) the adapter falls back, in order,
to a valid EAN from the barcode columns and then to a content hash of
the row's identifying columns (name, brand, quantity, unit). The hash is
stable across price changes, so it never invents a new identity when a
price moves; rows the chain publishes indistinguishably (Elbi's two
differing-price duplicate pairs, Plantak's ANATOMSKE KLOMPE rows)
collapse to one product in the archive (ChainWriter keeps the first,
#65) — accepted loss, the chain's feed carries no better identity.

Barcode preference is value-based (the istarske pattern): a non-empty,
valid ``ean_barkod`` wins over ``barkod``; invalid barcodes are cleared
and the synthesized ``<chain>:<product_id>`` code takes their place
(USE_CHAIN_ID_FOR_INVALID_GTIN).

Politeness (the ticket's floor): REQUEST_DELAY 1.0 s between requests to
one host, and robots.txt fetched and honored per host, fail-closed (the
salus pattern). Every download goes through the robots gate.

Provenance (#581): each product carries the download URL (source_url),
the published file name (source_file) and the publication date the chain
publishes — the XML root's ``generated`` attribute, or a date in the
download URL/file name (Galešić, Karlovac, Kemig4U). Dajković and
Natura publish no date in the file itself; published_date stays None
rather than guessed.
"""

import csv
import datetime
import hashlib
import logging
import re
from io import BytesIO
from urllib.parse import urljoin, urlsplit
from urllib.robotparser import RobotFileParser

import httpx
from lxml import etree  # type: ignore

from common.barcodes import is_valid_ean
from crawler.store.models import Product, Store

from .base import BaseCrawler, CrawlerBlocked

logger = logging.getLogger(__name__)

# The base reads CSV without stripping a UTF-8 BOM, so the first column
# name of a BOM'd file would carry it and fail the column check. Four of
# the nine feeds publish one; utf-8-sig decoding strips it in production,
# and the fixture tests keep the published bytes, so read_csv strips it
# here as well.
BOM = "\ufeff"


class SmallPharmacyCrawler(BaseCrawler):
    """
    Shared base for the nine single-site pharmacy adapters (#453).

    Subclasses configure the chain code, the download URL (or the index
    discovery for Kemig4U), the column maps, the store metadata from the
    census, and the publication-date source. Coordinates are never
    invented (#93): every store carries lat/lon None until #464 geocodes
    them.
    """

    REQUEST_DELAY = 1.0
    """The ticket's floor: at least one second between requests (#453)."""

    USE_CHAIN_ID_FOR_INVALID_GTIN = True
    """These feeds mix GTINs and internal codes in the barcode columns."""

    USER_AGENT = (
        "Mozilla/5.0 (X11; Linux x86_64; rv:132.0) Gecko/20100101 Firefox/132.0"
    )
    """A browser UA: the base client's default UA is refused by some WAFs."""

    FORMAT = "csv"
    """The published file's shape: "csv" or "xml"."""

    FILE_URL = ""
    """The fixed download URL; empty when the file is discovered (#453)."""

    ALLOWED_HOSTS: frozenset[str] = frozenset()
    """The chain's own hosts, for download-URL validation (shibenik)."""

    # Store metadata from the 2026-12-11 census (pharmacies.csv). The
    # census name/owner/address fields are data, not prose; the Dajković
    # census name carries a typo ("Lljekarna") and the owner form is used
    # instead. Coordinates are never invented (#93); #464 geocodes.
    STORE_NAME = ""
    STORE_STREET = ""
    STORE_ZIPCODE = ""
    STORE_CITY = ""

    # The column (CSV header, after the header rewrite hook, or XML tag)
    # whose value keep_row / the XML row check validates as the price.
    PRICE_COLUMN = ""

    # The column (or tag) carrying the chain product identity, and the
    # identifying columns the content-hash fallback hashes, in order.
    PRODUCT_ID_COLUMN = ""
    HASH_FIELDS: list[str] = []

    def __init__(self):
        super().__init__()
        # The base client carries no User-Agent; these sites are run by
        # small shops whose WAFs refuse it (the cakovec pattern).
        self.client.headers["User-Agent"] = self.USER_AGENT
        # robots.txt per host: None means "checked, no rules" (a 404);
        # a RobotFileParser holds the parsed rules.
        self._robots: dict[str, RobotFileParser | None] = {}
        # The publication date parsed during Kemig4U's index discovery.
        self._discovered_published: datetime.date | None = None

    # --- robots.txt (RFC 9309), fail closed (the salus pattern) ----------

    def _load_robots(self, url: str) -> RobotFileParser | None:
        """
        Fetch and parse the robots.txt for the URL's host.

        Returns None when the site publishes no rules (a 404 robots.txt,
        RFC 9309's "no rules" posture). Fails closed on 403, 429, 5xx and
        network errors: a site that refuses or hides robots.txt gets no
        fetches until it answers.

        Raises:
            CrawlerBlocked: The robots.txt could not be read safely.
        """
        parsed = urlsplit(url)
        robots_url = f"{parsed.scheme}://{parsed.netloc}/robots.txt"
        try:
            text = self.fetch_text(robots_url, encodings=["utf-8-sig"])
        except CrawlerBlocked:
            # The base reads a 403 as a ban (BLOCKED_STATUS): fail closed.
            raise
        except httpx.HTTPStatusError as e:
            status = e.response.status_code
            # 403 and 429 join 5xx in the fail-closed set: a refusal or a
            # rate limit is not a "no rules" posture (the Talan/LEPEŠ
            # rule). Other 4xx means no rules (RFC 9309).
            if status in (403, 429) or status >= 500:
                self.blocked = True
                raise CrawlerBlocked(
                    f"{self.CHAIN}: robots.txt returned {status}"
                ) from e
            return None
        except httpx.HTTPError as e:
            self.blocked = True
            raise CrawlerBlocked(f"{self.CHAIN}: robots.txt unreachable") from e

        parser = RobotFileParser()
        parser.parse(text.splitlines())
        return parser

    def _robots_allows(self, url: str) -> bool:
        """Whether the host's robots.txt allows the URL (cached per host)."""
        host = urlsplit(url).netloc
        if host not in self._robots:
            self._robots[host] = self._load_robots(url)
        parser = self._robots[host]
        if parser is None:
            return True
        return parser.can_fetch("*", url)

    def fetch_polite(self, url: str, **kwargs) -> str:
        """
        Fetch a text URL after checking the host's robots.txt.

        Raises:
            CrawlerBlocked: robots.txt disallows the URL, or the robots.txt
                could not be read safely (fail closed).
        """
        if not self._robots_allows(url):
            self.blocked = True
            raise CrawlerBlocked(f"{self.CHAIN}: robots.txt disallows {url}")
        return self.fetch_text(url, **kwargs)

    def fetch_binary_polite(self, url: str) -> bytes:
        """
        Fetch a binary URL (XML) after checking the host's robots.txt.

        The XML declarations in these feeds carry an encoding, which
        lxml's fromstring rejects on a str, so the bytes are downloaded
        as-is (the istarske pattern).

        Raises:
            CrawlerBlocked: robots.txt disallows the URL, or the robots.txt
                could not be read safely (fail closed).
        """
        if not self._robots_allows(url):
            self.blocked = True
            raise CrawlerBlocked(f"{self.CHAIN}: robots.txt disallows {url}")
        buffer = BytesIO()
        self.fetch_binary(url, buffer)
        return buffer.getvalue()

    # --- download URL validation (the shibenik pattern) ------------------

    def _is_chain_url(self, url: str) -> bool:
        """
        True when the URL is HTTPS on the chain's own exact host, with
        no userinfo and no port other than the default HTTPS port (443).

        A userinfo (`user[:pass]@`) or a non-default port would make the
        crawler connect to an unexpected service even on the chain's own
        host; `:443` is the default HTTPS port and stays accepted, as does
        no port at all. A malformed port is rejected (it is not the
        default port).
        """
        parts = urlsplit(url)
        host = (parts.hostname or "").lower()
        if parts.scheme != "https" or host not in self.ALLOWED_HOSTS:
            return False
        if parts.username is not None or parts.password is not None:
            return False
        try:
            port = parts.port
        except ValueError:  # a malformed port is not the default port
            return False
        return port in (None, 443)

    # --- CSV reading ------------------------------------------------------

    def read_csv(self, text: str, delimiter: str = ","):
        """
        Read the CSV, stripping a UTF-8 BOM before the header.

        The base leaves the BOM on the first column name, which would
        fail the column check; the fixture tests keep the published bytes
        (BOM included) on purpose.
        """
        if text.startswith(BOM):
            text = text[len(BOM) :]
        return csv.DictReader(text.splitlines(), delimiter=delimiter)

    # --- row filtering ----------------------------------------------------

    def keep_row(self, row: dict[str, str]) -> bool:
        """
        A row is kept only if it carries a valid positive price.

        Rows with a price of 0 or below are not for sale; a missing or
        malformed price is rejected here (the vukovic/Zadar pattern), so
        no product is ever emitted without a valid price. The Dajković
        unnamed zero-price row (sifra 1555) lands here.
        """
        try:
            price = self.parse_price(row.get(self.PRICE_COLUMN), required=True)
        except (ValueError, TypeError):
            return False
        return price is not None and price > 0

    # --- product identity and barcode preference --------------------------

    def _content_hash(self, values: list[str]) -> str:
        """
        A stable identity for rows the chain publishes without a code.

        Hashes the row's identifying columns (HASH_FIELDS), so the id
        survives a price change (a price change must not mint a new
        identity) and is stable across files. Truncated to 16 hex chars:
        the longest chain code ("gradjevinska_apoteka", 20 chars) plus
        ":" plus 16 stays within the 50-char barcode limit (#719,
        MAX_BARCODE_LENGTH).
        """
        joined = "|".join(values)
        return hashlib.sha256(joined.encode("utf-8")).hexdigest()[:16]

    BARCODE_COLUMNS: list[str] = ["ean_barkod", "barkod"]
    """The barcode columns the product-id fallback tries, in order."""

    def parse_csv_row(self, row: dict) -> Product:
        """
        Parse one CSV row, applying the barcode preference and the
        product-id fallback before the base's required-field checks.
        """
        # Drop the restkey entry (None) a ragged row would add; DictReader
        # hands it over unlowered (the istarske pattern).
        #
        # Case-insensitivity is two-sided, so mixed-case source headers
        # (Kemig4U "Proizvod", Karlovac Švarca "Maloprodajna cijena") still
        # match: BaseCrawler.parse_csv_row lowercases the row keys again AND
        # compiles the FIELD_MAP/PRICE_MAP lookup keys lowercase itself
        # (base.py _names_and_keys), so both sides are lowered here. Measured
        # on the 2026-12-12 captures: all 1113 kemig4u rows and all 2816
        # karlovac_svarca rows keep their name and price (the pin is
        # tests/test_small_pharmacies.py::test_mixed_case_headers_map_product_fields).
        row = {k.lower(): v for k, v in row.items() if k is not None}

        # Barcode preference: a valid ean_barkod wins over barkod.
        ean = (row.get("ean_barkod") or "").replace('"', "").replace("'", "").strip()
        if ean and is_valid_ean(ean):
            row["barkod"] = ean

        # Product-id fallback: published sifra, else a valid EAN, else a
        # content hash of the identifying columns. The row keys are
        # lowercased above, so the column references are too.
        product_id = (row.get(self.PRODUCT_ID_COLUMN.lower()) or "").strip()
        if not product_id:
            product_id = self._fallback_product_id_csv(row)
            row[self.PRODUCT_ID_COLUMN.lower()] = product_id

        return super().parse_csv_row(row)

    def _fallback_product_id_csv(self, row: dict) -> str:
        """The product-id fallback for CSV rows (see parse_csv_row)."""
        for column in self.BARCODE_COLUMNS:
            value = (row.get(column) or "").replace('"', "").replace("'", "").strip()
            if value and is_valid_ean(value):
                return value
        return self._content_hash([row.get(field) or "" for field in self.HASH_FIELDS])

    def parse_xml_product(self, elem) -> Product:
        """
        Parse one XML product, applying the barcode preference and the
        product-id fallback by rewriting the element's tags in place
        (the istarske pattern) before the base's checks.
        """
        ean = (elem.findtext("ean_barkod") or "").strip()
        if ean and is_valid_ean(ean):
            for barkod_elem in elem.xpath("barkod"):
                barkod_elem.text = ean

        product_id = (elem.findtext(self.PRODUCT_ID_COLUMN) or "").strip()
        if not product_id:
            product_id = self._fallback_product_id_xml(elem)
            for id_elem in elem.xpath(self.PRODUCT_ID_COLUMN):
                id_elem.text = product_id

        return super().parse_xml_product(elem)

    def _fallback_product_id_xml(self, elem) -> str:
        """The product-id fallback for XML products (see parse_xml_product)."""
        for tag in self.BARCODE_COLUMNS:
            value = (elem.findtext(tag) or "").strip()
            if value and is_valid_ean(value):
                return value
        return self._content_hash(
            [(elem.findtext(field) or "").strip() for field in self.HASH_FIELDS]
        )

    def _xml_row_has_price(self, elem) -> bool:
        """
        Whether an XML row carries a positive price (the CSV keep_row
        rule, applied to XML rows, which the base filters per-row by
        parse failure alone). Rows without one are skipped and counted,
        not parsed into per-row error-log noise.
        """
        try:
            price = self.parse_price(
                self._xml_text(elem, [self.PRICE_COLUMN]), required=False
            )
        except (ValueError, TypeError):
            return False
        return price is not None and price > 0

    # --- XML parsing -------------------------------------------------------

    def parse_xml_content(self, content: bytes) -> list[Product]:
        """
        Parse the chain's XML price list (the istarske pattern): validate
        the tag structure on the first product element, then parse each
        product, dropping and logging the rows that fail.

        The publication date is taken from the root's ``generated``
        attribute when the chain publishes it (#581; never guessed).
        """
        root = etree.fromstring(content)
        elements = root.xpath("//proizvod")
        self.check_xml_columns(elements)

        published = self._published_from_root(root)

        products = []
        n_skipped = 0
        for element in elements:
            if not self._xml_row_has_price(element):
                n_skipped += 1
                continue
            try:
                product = self.parse_xml_product(element)
            except Exception:
                logger.warning(f"{self.CHAIN}: dropping unparsable product row")
                continue
            if published is not None:
                product.published_date = published
            products.append(product)

        if n_skipped:
            logger.info(
                f"{self.CHAIN}: skipped {n_skipped} rows without a positive price"
            )
        return products

    def _published_from_root(self, root) -> datetime.date | None:
        """
        The publication date the chain publishes in the XML root's
        ``generated`` attribute (the #581 provenance source), or None.
        """
        generated = root.attrib.get("generated", "")
        if not generated:
            return None
        try:
            return datetime.datetime.fromisoformat(generated).date()
        except ValueError:
            logger.warning(
                f"{self.CHAIN}: unparsable generated attribute {generated!r}"
            )
            return None

    # --- provenance (#581) --------------------------------------------------

    def published_date(self, url: str) -> datetime.date | None:
        """
        The publication date the chain publishes for the download, or
        None when the file carries none (Dajković, Natura). Taken from
        the URL or file name the chain publishes, never guessed.
        """
        return None

    def _attach_provenance(self, products: list[Product], url: str) -> None:
        """Stamp the download URL, file name and publication date (#581)."""
        published = self.published_date(url)
        source_file = urlsplit(url).path.rsplit("/", 1)[-1]
        for product in products:
            product.source_url = url
            product.source_file = source_file
            if product.published_date is None:
                product.published_date = published

    # --- the crawl ---------------------------------------------------------

    def download_url(self) -> str:
        """
        The URL to download the price list from. Fixed for eight of the
        nine chains; Kemig4U overrides it with index discovery.
        """
        if not self.FILE_URL:
            raise NotImplementedError(
                f"{type(self).__name__} must set FILE_URL or override download_url"
            )
        return self.FILE_URL

    def _build_store(self) -> Store:
        """
        The chain's single store, from the census metadata. Coordinates
        are never invented (#93); #464 geocodes them. The store id is
        the chain code (the Biofarm dedupe ruling: the census count of 2
        is not a store count).
        """
        return Store(
            chain=self.CHAIN,
            store_id=self.CHAIN,
            name=self.STORE_NAME,
            store_type="pharmacy",
            city=self.STORE_CITY,
            street_address=self.STORE_STREET,
            zipcode=self.STORE_ZIPCODE,
        )

    def iter_stores(self, date: datetime.date):
        """
        Yield the chain's single store for the date, when it is complete.

        The date argument is ignored: these are site-wide price lists,
        not per-branch files. A download or parse failure marks the
        chain incomplete (the cakovec pattern); the file parsing to no
        products does too — an empty list is a format break, not a gap.

        Raises:
            CrawlerBlocked: Upstream is refusing our requests, the file
                failed to download or to parse, or it parsed empty
                (chain incomplete).
        """
        url = self.download_url()

        if self.FORMAT == "xml":
            try:
                content = self.fetch_binary_polite(url)
            except CrawlerBlocked:
                raise
            except Exception as e:
                logger.error(f"Failed to download {url}: {e}", exc_info=True)
                self.blocked = True
                raise CrawlerBlocked(
                    f"{self.CHAIN}: {url} failed to download; chain incomplete"
                ) from e
            try:
                products = self.parse_xml_content(content)
            except CrawlerBlocked:
                raise
            except Exception as e:
                logger.error(f"Failed to parse {url}: {e}", exc_info=True)
                self.blocked = True
                raise CrawlerBlocked(
                    f"{self.CHAIN}: {url} failed to parse; chain incomplete"
                ) from e
        else:
            try:
                text = self.fetch_polite(url, encodings=["utf-8-sig"])
            except CrawlerBlocked:
                raise
            except Exception as e:
                logger.error(f"Failed to download {url}: {e}", exc_info=True)
                self.blocked = True
                raise CrawlerBlocked(
                    f"{self.CHAIN}: {url} failed to download; chain incomplete"
                ) from e
            try:
                # NN 132/2026 fixes the CSV delimiter to ";". A file that
                # changed it fails loudly in check_columns rather than
                # parsing as one column.
                products = self.parse_csv(text, delimiter=";")
            except CrawlerBlocked:
                raise
            except Exception as e:
                logger.error(f"Failed to parse {url}: {e}", exc_info=True)
                self.blocked = True
                raise CrawlerBlocked(
                    f"{self.CHAIN}: {url} failed to parse; chain incomplete"
                ) from e

        if not products:
            self.blocked = True
            raise CrawlerBlocked(
                f"{self.CHAIN}: {url} parsed no products; chain incomplete"
            )

        self._attach_provenance(products, url)
        store = self._build_store()
        store.items = products
        logger.info(f"{self.CHAIN}: {len(products)} products")
        yield store

    def get_all_products(self, date: datetime.date) -> list[Store]:
        """All stores for the date, for tests and __main__ blocks."""
        return list(self.iter_stores(date))

    def fix_product_data(self, data: dict) -> dict:
        """
        Apply the sale-flag convention (the istarske/vukovic pattern):
        when the chain flags a row as a special sale but publishes no
        special price, the regular price is the special price. The flag
        itself is consumed here, not mapped.
        """
        on_special = data.pop("on_special", None)
        data = super().fix_product_data(data)
        if on_special and data.get("special_price") is None:
            data["special_price"] = data["price"]
        return data


# --- the nine chains -------------------------------------------------------
#
# Column maps follow the shape each chain publishes; the NN 132/2026
# chains share the base's NN-schema maps and differ only in the optional
# sale columns. Census metadata (name/address) is data from the
# 2026-12-11 census, not prose.


class BiofarmCrawler(SmallPharmacyCrawler):
    """
    Biofarm (Lučko, Zagreb): the NN 132/2026 column set as XML, one
    site-wide list (610 rows on 2026-12-11). The census lists the chain
    twice; the dedupe ruling (evidence/small-pharmacies/biofarm-dedupe.txt)
    pins one store with id "biofarm" — the census count is not a store
    count. The root publishes no store address; the census town is the
    only location detail.
    """

    CHAIN = "biofarm"
    BASE_URL = "https://www.biofarm.hr"
    FILE_URL = f"{BASE_URL}/sidrena-cijena-robe.xml"
    FORMAT = "xml"
    ALLOWED_HOSTS = frozenset({"www.biofarm.hr"})

    STORE_NAME = "Biofarm"
    STORE_CITY = "Lučko"

    PRICE_COLUMN = "maloprodajna_cijena"
    PRODUCT_ID_COLUMN = "sifra"
    HASH_FIELDS = ["naziv", "marka", "neto_kolicina", "jedinica_mjere"]

    PRICE_MAP = {
        "price": ("maloprodajna_cijena", False),
        "unit_price": ("cijena_jedinice_mjere", False),
        "anchor_price": ("bazna_cijena", False),
    }
    FIELD_MAP = {
        "product": ("naziv", True),
        "product_id": ("sifra", True),
        "brand": ("marka", False),
        "quantity": ("neto_kolicina", False),
        "unit": ("jedinica_mjere", False),
        "barcode": ("barkod", False),
        "category": ("", False),
    }
    BOOL_MAP = {"on_special": ("poseban_oblik", False)}

    REQUIRED_COLUMNS = [
        "naziv",
        "sifra",
        "maloprodajna_cijena",
        "bazna_cijena",
        "barkod",
    ]
    OPTIONAL_COLUMNS = [
        "marka",
        "neto_kolicina",
        "jedinica_mjere",
        "cijena_jedinice_mjere",
        "poseban_oblik",
        "ean_barkod",
    ]


class DajkovicCrawler(SmallPharmacyCrawler):
    """
    Ljekarna Nikola Dajković (Ribarska ulica 22, Ližnjan): a five-column
    CSV served directly at the chain's price-list page (1452 rows on
    2026-12-11). The price and anchor column headers carry the reference
    date, which changes between publications (the issue body shows
    11. 12. 2026. where the 2026-12-11 capture shows 12. 12. 2026.), so
    the dated headers are matched by pattern and renamed to the stable
    NN names; the anchor date is taken from the header the chain
    publishes. No barcode columns: every product gets the synthesized
    dajkovic:<sifra> code. The chain publishes no publication date in
    the file; published_date stays None (#581, never guessed).

    The census name carries a typo ("Lljekarna Nikola Dajković"); the
    owner form from the census is used instead.
    """

    CHAIN = "dajkovic"
    BASE_URL = "https://www.ljekarna-dajkovic.hr"
    FILE_URL = f"{BASE_URL}/hr/cjenik"
    FORMAT = "csv"
    ALLOWED_HOSTS = frozenset({"www.ljekarna-dajkovic.hr"})

    STORE_NAME = "Ljekarna Nikola Dajković"
    STORE_STREET = "Ribarska ulica 22"
    STORE_ZIPCODE = "52203"
    STORE_CITY = "Ližnjan"

    PRICE_COLUMN = "cijena_za_jedinicu_mjere"
    PRODUCT_ID_COLUMN = "sifra"
    HASH_FIELDS = ["naziv"]

    # The dated headers, matched by pattern (the date changes between
    # publications); group 1/2/3 are day/month/year where the date is
    # carried. parse_anchor_date does not accept the spaces the chain
    # publishes ("12. 12. 2026."), so the groups build the date here.
    PRICE_HEADER_RE = re.compile(
        r"Cijena za jedinicu mjere na dan (\d{1,2})\. ?(\d{1,2})\. ?(\d{4})\.?"
    )
    ANCHOR_HEADER_RE = re.compile(
        r"Bazna cijena na dan (\d{1,2})\. ?(\d{1,2})\. ?(\d{4})\.?"
    )

    # The price header date, taken during read_csv; None when the header
    # carries no recognized date.
    _published: datetime.date | None = None

    PRICE_MAP = {
        "price": ("cijena_za_jedinicu_mjere", False),
        # The chain publishes one price per row (its unit, "kom."); the
        # unit price is that price, and the brand/quantity columns don't
        # exist. The empty names map the fields the Product model requires
        # but the source doesn't publish (the cakovec category precedent).
        "unit_price": ("", False),
        "anchor_price": ("bazna_cijena", False),
    }
    FIELD_MAP = {
        "product": ("naziv", True),
        "product_id": ("sifra", True),
        "unit": ("jedinica_mjere", False),
        "brand": ("", False),
        "quantity": ("", False),
        "barcode": ("", False),
        "category": ("", False),
    }

    REQUIRED_COLUMNS = [
        "naziv",
        "sifra",
        "jedinica_mjere",
        "cijena_za_jedinicu_mjere",
        "bazna_cijena",
    ]
    OPTIONAL_COLUMNS: list[str] = []

    def read_csv(self, text: str, delimiter: str = ","):
        # The header fields are quoted in the published file and carry a
        # changing date. csv.reader unquotes one header line, the dated
        # headers are renamed, and the DictReader runs over the data rows
        # with the rewritten header as fieldnames: DictReader re-parses
        # its input, so the header cannot be handed over pre-parsed. The
        # file carries no embedded newlines in quoted fields (measured
        # 2026-12-12: 1453 lines = 1453 rows, 5 fields each).
        if text.startswith(BOM):
            text = text[len(BOM) :]
        lines = text.splitlines()
        header_fields = (
            next(csv.reader([lines[0]], delimiter=delimiter), None) if lines else None
        )
        if header_fields is None:
            return csv.DictReader([], delimiter=delimiter)
        header_fields = [self.rewrite_header_field(field) for field in header_fields]
        return csv.DictReader(lines[1:], fieldnames=header_fields, delimiter=delimiter)

    def rewrite_header_field(self, field: str) -> str:
        """
        Rename the chain's dated column headers to the stable NN names
        and take the anchor date from the header the chain publishes.
        """
        field = field.strip()
        m = self.PRICE_HEADER_RE.fullmatch(field)
        if m:
            # The price column header states the date the list is
            # published for; that is the chain's publication date
            # (#581, taken, never guessed).
            self._published = datetime.date(
                int(m.group(3)), int(m.group(2)), int(m.group(1))
            )
            return "cijena_za_jedinicu_mjere"
        m = self.ANCHOR_HEADER_RE.fullmatch(field)
        if m:
            # The anchor reference date is published in the header; take
            # it, don't guess (the ANCHOR_PRICE_DATE contract).
            self.ANCHOR_PRICE_DATE = datetime.date(
                int(m.group(3)), int(m.group(2)), int(m.group(1))
            )
            return "bazna_cijena"
        renames = {
            "Naziv robe": "naziv",
            "Šifra robe": "sifra",
            "Jedinica mjere": "jedinica_mjere",
        }
        return renames.get(field, field)

    def published_date(self, url: str) -> datetime.date | None:
        # The price column header states the date the list is published
        # for; read_csv took it while renaming the header (#581, taken,
        # never guessed). None when the header carries no date.
        return self._published


class PlantakCrawler(SmallPharmacyCrawler):
    """
    Ljekarna Plantak (Bana Jelačića 8, Slatina): the NN 132/2026 column
    set as XML, one site-wide list (7011 rows on 2026-12-11). 2920 rows
    carry no sifra; the ones with a valid EAN fall back to it, the rest
    to the content hash. The census lists three Plantak locations (Slatina,
    Čađavica, Voćin) under one owner, but the price list is one file with
    no branch marker: one store (the named Slatina pharmacy), documented
    in the report; #464 decides whether the other locations need stores.
    """

    CHAIN = "plantak"
    BASE_URL = "https://ljekarne-plantak.hr"
    FILE_URL = f"{BASE_URL}/sidrena-cijena.xml"
    FORMAT = "xml"
    ALLOWED_HOSTS = frozenset({"ljekarne-plantak.hr"})

    STORE_NAME = "Ljekarna Plantak"
    STORE_STREET = "Bana Jelačića 8"
    STORE_ZIPCODE = "33520"
    STORE_CITY = "Slatina"

    PRICE_COLUMN = "maloprodajna_cijena"
    PRODUCT_ID_COLUMN = "sifra"
    HASH_FIELDS = ["naziv", "marka", "neto_kolicina", "jedinica_mjere"]

    PRICE_MAP = {
        "price": ("maloprodajna_cijena", False),
        "unit_price": ("cijena_jedinice_mjere", False),
        "anchor_price": ("bazna_cijena", False),
    }
    FIELD_MAP = {
        "product": ("naziv", True),
        "product_id": ("sifra", True),
        "brand": ("marka", False),
        "quantity": ("neto_kolicina", False),
        "unit": ("jedinica_mjere", False),
        "barcode": ("barkod", False),
        "category": ("", False),
    }
    BOOL_MAP = {"on_special": ("poseban_oblik", False)}

    REQUIRED_COLUMNS = [
        "naziv",
        "sifra",
        "maloprodajna_cijena",
        "bazna_cijena",
        "barkod",
    ]
    OPTIONAL_COLUMNS = [
        "marka",
        "neto_kolicina",
        "jedinica_mjere",
        "cijena_jedinice_mjere",
        "poseban_oblik",
        "ean_barkod",
    ]


class GalesicCrawler(SmallPharmacyCrawler):
    """
    Ljekarna Branka Galešić (Zagrebačka 104, Vrbovec): the NN 132/2026
    column set as CSV at a fixed dated archive URL (5615 rows on
    2026-12-11; the chain's index answers 403 to crawlers, measured).
    The sale flag ("posebni_oblik_prodaje", DA/NE) and its name
    ("naziv_posebnog_oblika", "akcija") are published on exactly the
    same 423 rows. The publication date is in the file name (20261204).
    The census carries no name; the owner form is used.
    """

    CHAIN = "galesic"
    BASE_URL = "https://ljekarne.hr"
    FILE_URL = (
        f"{BASE_URL}/arhiva-cjenika/"
        "73235937606_internet-trgovina_ljekarne-hr_1_ROBA_17_20261204_0652.csv"
        "?download=1"
    )
    FORMAT = "csv"
    ALLOWED_HOSTS = frozenset({"ljekarne.hr"})

    STORE_NAME = "Ljekarna Branka Galešić, mr.pharm."
    STORE_STREET = "Zagrebačka 104"
    STORE_ZIPCODE = "10340"
    STORE_CITY = "Vrbovec"

    PRICE_COLUMN = "maloprodajna_cijena"
    PRODUCT_ID_COLUMN = "sifra"
    HASH_FIELDS = ["naziv", "marka", "neto_kolicina", "jedinica_mjere"]

    # The file name carries the publication date (8 digits between
    # underscores; the only such run in the path).
    PUBLISHED_RE = re.compile(r"_(\d{8})_")

    PRICE_MAP = {
        "price": ("maloprodajna_cijena", False),
        "unit_price": ("cijena_za_jedinicu_mjere", False),
        "anchor_price": ("bazna_cijena", False),
    }
    FIELD_MAP = {
        "product": ("naziv", True),
        "product_id": ("sifra", True),
        "brand": ("marka", False),
        "quantity": ("neto_kolicina", False),
        "unit": ("jedinica_mjere", False),
        "special_sale_type": ("naziv_posebnog_oblika", False),
        "barcode": ("barkod", False),
        "category": ("", False),
    }
    BOOL_MAP = {"on_special": ("posebni_oblik_prodaje", False)}

    REQUIRED_COLUMNS = [
        "naziv",
        "sifra",
        "maloprodajna_cijena",
        "bazna_cijena",
        "barkod",
    ]
    OPTIONAL_COLUMNS = [
        "marka",
        "neto_kolicina",
        "jedinica_mjere",
        "cijena_za_jedinicu_mjere",
        "posebni_oblik_prodaje",
        "naziv_posebnog_oblika",
        "ean_barkod",
    ]

    def published_date(self, url: str) -> datetime.date | None:
        m = self.PUBLISHED_RE.search(urlsplit(url).path)
        if m is None:
            return None
        digits = m.group(1)
        return datetime.date(int(digits[:4]), int(digits[4:6]), int(digits[6:]))


class Kemig4uCrawler(SmallPharmacyCrawler):
    """
    Kemig4U (Ulica Antuna Bauera 5, Zagreb): a SKU-variant CSV, whose
    file is discovered from the chain's price-list index
    (https://kemig4u.hr/cjenik/): the index publishes .csv and .xlsx
    pairs named "aktualni-cjenik-<date>.csv"; the latest .csv on the
    chain's own host is downloaded (measured live 2026-12-12: 20 links,
    dates down from 2026-12-11). The publication date is the file name's.

    The availability vocabulary is the chain's own ("Na zalihi" / "Nema
    na zalihi"), extending the base's TRUE/FALSE values. "Vrsta"
    (Varijacija/Jednostavan) describes the chain's catalog structure,
    not a product category; it is left unmapped rather than invented.
    The "Varijacija / pakiranje" column maps to packaging.
    """

    CHAIN = "kemig4u"
    BASE_URL = "https://kemig4u.hr"
    INDEX_URL = f"{BASE_URL}/cjenik/"
    FORMAT = "csv"
    ALLOWED_HOSTS = frozenset({"kemig4u.hr"})

    STORE_NAME = "Kemig4U"
    STORE_STREET = "Ulica Antuna Bauera 5"
    STORE_CITY = "Zagreb"

    PRICE_COLUMN = "Aktualna cijena s PDV-om (EUR)"
    PRODUCT_ID_COLUMN = "SKU"
    HASH_FIELDS = ["proizvod"]

    # The index links carry the file name's date (ISO); only .csv links
    # on the chain's own host are candidates.
    FILE_LINK_RE = re.compile(r'href="([^"]*aktualni-cjenik[^"]*)"', re.IGNORECASE)
    FILE_DATE_RE = re.compile(r"(\d{4})-(\d{2})-(\d{2})")
    FILE_NAME_DATE_RE = re.compile(r"aktualni-cjenik-(\d{4})-(\d{2})-(\d{2})")

    TRUE_VALUES = BaseCrawler.TRUE_VALUES | {"na zalihi"}
    FALSE_VALUES = BaseCrawler.FALSE_VALUES | {"nema na zalihi"}

    PRICE_MAP = {
        "price": ("Aktualna cijena s PDV-om (EUR)", False),
        # The chain publishes no unit price, brand, quantity or unit; the
        # empty names map the Product fields the source doesn't publish.
        "unit_price": ("", False),
        "anchor_price": ("Sidrena cijena s PDV-om (EUR)", False),
    }
    FIELD_MAP = {
        "product": ("Proizvod", True),
        "product_id": ("SKU", True),
        "packaging": ("Varijacija / pakiranje", False),
        "anchor_price_date": ("Datum sidrene cijene", False),
        "brand": ("", False),
        "quantity": ("", False),
        "unit": ("", False),
        "barcode": ("", False),
        "category": ("", False),
    }
    BOOL_MAP = {"available": ("Dostupnost", False)}

    REQUIRED_COLUMNS = ["SKU", "Proizvod", "Aktualna cijena s PDV-om (EUR)"]
    OPTIONAL_COLUMNS = [
        "Vrsta",
        "Varijacija / pakiranje",
        "Sidrena cijena s PDV-om (EUR)",
        "Datum sidrene cijene",
        "Dostupnost",
    ]

    def download_url(self) -> str:
        """
        Discover the latest published price-list CSV from the index.

        Raises:
            CrawlerBlocked: The index could not be fetched safely, or it
                carries no accepted .csv link (chain incomplete).
        """
        try:
            content = self.fetch_polite(self.INDEX_URL, encodings=["utf-8-sig"])
        except CrawlerBlocked:
            raise
        except Exception as e:
            logger.error(
                f"Failed to download the index {self.INDEX_URL}: {e}", exc_info=True
            )
            self.blocked = True
            raise CrawlerBlocked(
                f"{self.CHAIN}: {self.INDEX_URL} failed to download; chain incomplete"
            ) from e

        candidates: list[tuple[datetime.date, str]] = []
        for href in self.FILE_LINK_RE.findall(content):
            url = urljoin(self.INDEX_URL, href)
            if not self._is_chain_url(url) or not url.lower().endswith(".csv"):
                continue
            m = self.FILE_DATE_RE.search(url)
            if m is None:
                logger.warning(f"Index link carries no date, skipping: {href}")
                continue
            candidates.append(
                (datetime.date(int(m.group(1)), int(m.group(2)), int(m.group(3))), url)
            )

        if not candidates:
            logger.error(f"No current price-list CSV link on {self.INDEX_URL}")
            self.blocked = True
            raise CrawlerBlocked(
                f"{self.CHAIN}: no price-list CSV link on the index page; "
                "chain incomplete"
            )

        published, url = max(candidates)
        logger.info(f"Kemig4U current price list: {url} ({published})")
        self._discovered_published = published
        return url

    def published_date(self, url: str) -> datetime.date | None:
        # The discovery above already parsed the file name's date; fall
        # back to re-reading it from the URL.
        if getattr(self, "_discovered_published", None) is not None:
            return self._discovered_published
        m = self.FILE_NAME_DATE_RE.search(url)
        if m is None:
            return None
        return datetime.date(int(m.group(1)), int(m.group(2)), int(m.group(3)))


class ElbiCrawler(SmallPharmacyCrawler):
    """
    Elbi Medikal (Dugo Selo): the NN 132/2026 column set as XML, one
    site-wide list (778 rows on 2026-12-11). 777 rows carry no sifra and
    no barcodes at all, so their identity is the content hash. Two
    duplicate-name pairs carry differing prices; the hash does not
    include the price (a price change must not mint a new identity), so
    each pair collapses to one product in the archive (ChainWriter keeps
    the first, #65) — accepted loss, the feed carries no better identity.
    """

    CHAIN = "elbi_medikal"
    BASE_URL = "https://elbi-medikal.hr"
    FILE_URL = f"{BASE_URL}/sidrena-cijena-robe.xml"
    FORMAT = "xml"
    ALLOWED_HOSTS = frozenset({"elbi-medikal.hr"})

    STORE_NAME = "Elbi Medikal"
    STORE_CITY = "Dugo Selo"

    PRICE_COLUMN = "maloprodajna_cijena"
    PRODUCT_ID_COLUMN = "sifra"
    HASH_FIELDS = ["naziv", "marka", "neto_kolicina", "jedinica_mjere"]

    PRICE_MAP = {
        "price": ("maloprodajna_cijena", False),
        "unit_price": ("cijena_jedinice_mjere", False),
        "anchor_price": ("bazna_cijena", False),
    }
    FIELD_MAP = {
        "product": ("naziv", True),
        "product_id": ("sifra", True),
        "brand": ("marka", False),
        "quantity": ("neto_kolicina", False),
        "unit": ("jedinica_mjere", False),
        "barcode": ("barkod", False),
        "category": ("", False),
    }
    BOOL_MAP = {"on_special": ("poseban_oblik", False)}

    REQUIRED_COLUMNS = [
        "naziv",
        "sifra",
        "maloprodajna_cijena",
        "bazna_cijena",
        "barkod",
    ]
    OPTIONAL_COLUMNS = [
        "marka",
        "neto_kolicina",
        "jedinica_mjere",
        "cijena_jedinice_mjere",
        "poseban_oblik",
        "ean_barkod",
    ]


class NaturaCrawler(SmallPharmacyCrawler):
    """
    Natura (Zagreb): the NN 132/2026 column set as CSV at a fixed URL
    (51 rows on 2026-12-11). 23 rows carry no sifra; all 23 carry a
    valid ean_barkod, so the EAN fallback covers every empty-sifra row.
    The chain publishes no date in the file; published_date stays None.
    """

    CHAIN = "natura"
    BASE_URL = "https://ljekarnanatura.hr"
    FILE_URL = f"{BASE_URL}/sidrena-cijena-robe.csv"
    FORMAT = "csv"
    ALLOWED_HOSTS = frozenset({"ljekarnanatura.hr"})

    STORE_NAME = "Natura"
    STORE_CITY = "Zagreb"

    PRICE_COLUMN = "maloprodajna_cijena"
    PRODUCT_ID_COLUMN = "sifra"
    HASH_FIELDS = ["naziv", "marka", "neto_kolicina", "jedinica_mjere"]

    PRICE_MAP = {
        "price": ("maloprodajna_cijena", False),
        "unit_price": ("cijena_jedinice_mjere", False),
        "anchor_price": ("bazna_cijena", False),
    }
    FIELD_MAP = {
        "product": ("naziv", True),
        "product_id": ("sifra", True),
        "brand": ("marka", False),
        "quantity": ("neto_kolicina", False),
        "unit": ("jedinica_mjere", False),
        "barcode": ("barkod", False),
        "category": ("", False),
    }
    BOOL_MAP = {"on_special": ("poseban_oblik", False)}

    REQUIRED_COLUMNS = [
        "naziv",
        "sifra",
        "maloprodajna_cijena",
        "bazna_cijena",
        "barkod",
    ]
    OPTIONAL_COLUMNS = [
        "marka",
        "neto_kolicina",
        "jedinica_mjere",
        "cijena_jedinice_mjere",
        "poseban_oblik",
        "ean_barkod",
    ]


class GradjevinskaCrawler(SmallPharmacyCrawler):
    """
    Građevinska apoteka (4. gardijske brigade 81e, Zadar): an XML with
    its own schema (292 rows on 2026-12-11). The identity is the always-
    present ``id`` tag (292 distinct), not ``sku`` (mostly empty). The
    anchor price ("sidrena_cijena") carries its reference date per row
    ("sidrena_datum", "10.09.2026." — the trailing dot parses). 21 rows
    name a special sale ("naziv_posebnog_oblika", "akcija"); no sale
    flag column exists, so only the sale type is recorded. Availability
    is published per row (dostupno/nedostupno). The barkod tag is
    always empty: every product gets the synthesized code.
    """

    CHAIN = "gradjevinska_apoteka"
    BASE_URL = "https://gradjevinska-apoteka.hr"
    FILE_URL = f"{BASE_URL}/sidrena-cijena.xml"
    FORMAT = "xml"
    ALLOWED_HOSTS = frozenset({"gradjevinska-apoteka.hr"})

    STORE_NAME = "Građevinska apoteka"
    STORE_STREET = "4. gardijske brigade 81e"
    STORE_ZIPCODE = "23000"
    STORE_CITY = "Zadar"

    PRICE_COLUMN = "maloprodajna_cijena"
    PRODUCT_ID_COLUMN = "id"
    HASH_FIELDS = ["naziv", "marka", "jedinica_mjere"]

    PRICE_MAP = {
        "price": ("maloprodajna_cijena", False),
        "unit_price": ("cijena_jedinice_mjere", False),
        "anchor_price": ("sidrena_cijena", False),
    }
    FIELD_MAP = {
        "product": ("naziv", True),
        "product_id": ("id", True),
        "brand": ("marka", False),
        "unit": ("jedinica_mjere", False),
        "special_sale_type": ("naziv_posebnog_oblika", False),
        "anchor_price_date": ("sidrena_datum", False),
        # The chain publishes no quantity tag; the empty name maps the
        # Product field the source doesn't publish.
        "quantity": ("", False),
        "barcode": ("barkod", False),
        "category": ("", False),
    }
    BOOL_MAP = {"available": ("dostupnost", False)}

    REQUIRED_COLUMNS = [
        "id",
        "naziv",
        "maloprodajna_cijena",
        "sidrena_cijena",
        "barkod",
    ]
    OPTIONAL_COLUMNS = [
        "marka",
        "jedinica_mjere",
        "cijena_jedinice_mjere",
        "sidrena_datum",
        "dostupnost",
        "naziv_posebnog_oblika",
        "sku",
        "url",
        "vrsta",
    ]


class KarlovacSvarcaCrawler(SmallPharmacyCrawler):
    """
    Karlovačka ljekarna Švarča (Ulica Andrije Štampara 2b, Karlovac): a
    CSV with its own column names at a fixed dated URL (2816 rows on
    2026-12-11; the site index answers 403/302 to crawlers, measured).
    The retail price and the unit price are distinct columns (unit
    0.37 vs retail 11.09 on measured rows). The anchor column header
    states its reference date ("Cijena na 10.9.2026."), taken as
    ANCHOR_PRICE_DATE per the documented contract. 141 rows carry no
    sifra: 118 of them carry a valid EAN (the fallback), the remaining
    23 to the content hash (measured: no collisions among them). The
    barkod column mixes GTINs and internal codes ("Đ", "tot"): invalid
    values are cleared and the synthesized code takes their place.
    Availability is published per row (dostupno/nedostupno).
    """

    CHAIN = "karlovac_svarca"
    BASE_URL = "https://karlovackaljekarna.hr"
    FILE_URL = (
        f"{BASE_URL}/data/cjenici/"
        "webshop_Kralja%20Tomislava%2019-a%20Karlovac_WS_27_11.12.2026_02-45.csv"
    )
    FORMAT = "csv"
    ALLOWED_HOSTS = frozenset({"karlovackaljekarna.hr"})

    STORE_NAME = "Karlovačka ljekarna Švarča"
    STORE_STREET = "Ulica Andrije Štampara 2b"
    STORE_ZIPCODE = "47000"
    STORE_CITY = "Karlovac"

    # The anchor column header states the reference date; the contract
    # (BaseCrawler.ANCHOR_PRICE_DATE) is to set it from the header the
    # chain publishes, not detect it at runtime.
    ANCHOR_PRICE_DATE = datetime.date(2026, 9, 10)

    PRICE_COLUMN = "Maloprodajna cijena"
    PRODUCT_ID_COLUMN = "Šifra"
    HASH_FIELDS = ["naziv", "marka", "jedinica mjere"]

    PRICE_MAP = {
        "price": ("Maloprodajna cijena", False),
        "unit_price": ("Cijena za jedinicu mjere", False),
        "anchor_price": ("Cijena na 10.9.2026.", False),
    }
    FIELD_MAP = {
        "product": ("Naziv", True),
        "product_id": ("Šifra", True),
        "brand": ("Marka", False),
        "unit": ("Jedinica mjere", False),
        # The chain publishes no quantity column; the empty name maps the
        # Product field the source doesn't publish.
        "quantity": ("", False),
        "barcode": ("Barkod", False),
        "category": ("", False),
    }
    BOOL_MAP = {
        "on_special": ("Posebni oblik prodaje", False),
        "available": ("Raspoloživost", False),
    }

    REQUIRED_COLUMNS = [
        "Naziv",
        "Šifra",
        "Maloprodajna cijena",
        "Cijena na 10.9.2026.",
        "Barkod",
    ]
    OPTIONAL_COLUMNS = [
        "Marka",
        "Jedinica mjere",
        "Cijena za jedinicu mjere",
        "Posebni oblik prodaje",
        "Raspoloživost",
    ]

    def published_date(self, url: str) -> datetime.date | None:
        # The file name carries the publication date (dotted).
        m = re.search(r"(\d{2})\.(\d{2})\.(\d{4})", urlsplit(url).path)
        if m is None:
            return None
        return datetime.date(int(m.group(3)), int(m.group(2)), int(m.group(1)))


if __name__ == "__main__":
    import sys

    logging.basicConfig(level=logging.INFO)

    ALL = [
        BiofarmCrawler,
        DajkovicCrawler,
        PlantakCrawler,
        GalesicCrawler,
        Kemig4uCrawler,
        ElbiCrawler,
        NaturaCrawler,
        GradjevinskaCrawler,
        KarlovacSvarcaCrawler,
    ]
    by_chain = {cls.CHAIN: cls for cls in ALL}

    requested = sys.argv[1:] or list(by_chain)
    for chain_name in requested:
        cls = by_chain.get(chain_name)
        if cls is None:
            print(f"Unknown chain {chain_name!r}; known: {', '.join(by_chain)}")
            continue
        stores = cls().get_all_products(datetime.date.today())
        if not stores:
            print(f"{chain_name}: no stores returned.")
        else:
            print(f"{chain_name}: {stores[0].name}, {len(stores[0].items)} products")
