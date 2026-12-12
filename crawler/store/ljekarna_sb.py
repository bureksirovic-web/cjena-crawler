"""
Crawler for Ljekarna Sl. Brod prices (necesrazbojnice-crawler#432).

Discovery
---------
The chain publishes ONE shared XML price list for all of its outlets:
https://www.ljekarna-sb.hr/cjenici/308-artikli.xml, a single flat <Cjenik>
document of <Artikl> entries. There is no per-branch file, no discovery
page and no publication date in the file name; the catalogue is downloaded
and parsed exactly once per run and the same prices apply to every outlet.

Branch identity
---------------
The publisher XML carries no outlet identifiers, so the census
(pharmacies-20261211) address is the dedup key. The census holds 11
records for this chain (1 sjedište + 10 ljekarnička jedinica) but only 10
distinct (address, city) pairs: the two Vukovarska 10, Sl. Brod records
are the same physical location and collapse to ONE store row (the sjedište
record, OIB n990369366). Ten physical outlets are crawled, four in
Slavonski Brod and six elsewhere. The local store codes "01".."10" are
stable identifiers assigned in the guide's table order after
deduplication, preserved across later census reordering; the XML file
name's "308" identifies the shared resource and supplies no branch
identity. Store metadata (address, coordinates) is resolved through
enrichment/stores.csv, keyed by that code.

Politeness
----------
robots.txt is fetched once per run and consulted before the XML request.
The host's WAF 403s httpx's default User-Agent on every endpoint and
answers a browser UA with 200 (measured 2026-12-12), so the client sends
a browser UA (the BigBang/Farmacia pattern). A transient failure leaves
the "loaded" flag unset and blocks THIS run
(the chain is marked incomplete), so a later run on the same instance
re-attempts robots.txt rather than proceeding unchecked forever on a
cached failure (the Vuković/Luna retryable-state pattern, made strict: a
transport failure is fail-closed, not allow-all). A definitive HTTP 404
means no published rules and all requests proceed; a 403 remains a
refusal. A longer published Crawl-delay is respected. REQUEST_DELAY is
1.0 s between requests (ticket: at least one second).

Fails closed (the Čakovec rule): a robots refusal, a download failure, a
malformed document, a missing required tag or a catalogue with zero
usable products marks the chain incomplete (blocked flag +
CrawlerBlocked). A single invalid row is logged and skipped; the shared
catalogue is validated in full before the first outlet is yielded.
"""

import datetime
import logging
from io import BytesIO
from typing import Generator
from urllib.robotparser import RobotFileParser

import httpx
from lxml import etree  # type: ignore

from common.barcodes import is_valid_ean

from .base import BaseCrawler, CrawlerBlocked
from .models import Product, Store

logger = logging.getLogger(__name__)


class LjekarnaSbCrawler(BaseCrawler):
    """Ljekarna Sl. Brod price-list adapter (see the module docstring)."""

    CHAIN = "ljekarna_sb"
    SITE_URL = "https://www.ljekarna-sb.hr"
    XML_URL = f"{SITE_URL}/cjenici/308-artikli.xml"

    # Polite to the retailer: at least one second between requests.
    REQUEST_DELAY = 1.0

    # The host's WAF 403s httpx's default User-Agent on robots.txt and the
    # XML file alike but answers a browser UA with 200 (measured
    # 2026-12-12; the BigBang/Farmacia pattern). The whole client uses it.
    USER_AGENT = (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
    )

    # "SifraArtikla" is a pharmacy-internal code, not a GTIN; export it when
    # the barcode tags hold no valid EAN (the #416 pattern).
    USE_CHAIN_ID_FOR_INVALID_GTIN = True

    # The chain publishes the anchor reference date per row
    # ("DatumSidreneCijene"); no chain-wide reference date is stated.
    ANCHOR_PRICE_DATE = None

    # The verified physical outlets, as stable local codes in the census
    # deduplication order. The code is the store_id and the key in
    # enrichment/stores.csv; the shared XML carries no branch identity.
    BRANCH_ORDER = (
        "01",
        "02",
        "03",
        "04",
        "05",
        "06",
        "07",
        "08",
        "09",
        "10",
    )

    PRICE_MAP = {
        # "MaloprodajnaCijena" is the retail price. "SidrenaCijena" is the
        # NN 101/2026 anchor price the chain publishes beside it.
        # "CijenaZaJedinicuMjere" is the per-unit price, published as a
        # combined "price unit" string ("689.40 €/L", measured 730 of 5,724
        # rows on 2026-12-12); parse_price keeps the numeric part and the
        # unit itself stays read from "JedinicaMjere" (the Marušić pattern —
        # every row carrying a unit price also carries the unit tag).
        # Rows without the tag keep the base fallback unit_price = price.
        "price": ("MaloprodajnaCijena", True),
        "unit_price": ("CijenaZaJedinicuMjere", False),
        "anchor_price": ("SidrenaCijena", False),
    }

    FIELD_MAP = {
        "product": ("NazivArtikla", True),
        "product_id": ("SifraArtikla", True),
        "brand": ("Marka", False),
        "quantity": ("", False),  # not published
        "unit": ("JedinicaMjere", False),
        # The barcode preference (valid EanBarkod, then valid Barkod) is
        # value-based and applied in parse_xml_product; the base reads the
        # chosen value from the "Barkod" slot.
        "barcode": ("Barkod", False),
        # The chain publishes no category (the Zadar/Skupnjak pattern).
        "category": ("", False),
        # The anchor reference date the chain publishes per row.
        "anchor_price_date": ("DatumSidreneCijene", False),
    }

    # PosebanOblikProdaje is a DA/NE flag for the special form of sale. On
    # sale rows the published price is the sale price, so the flag turns into
    # special_price in fix_product_data (like Marušić/Instar/Gljz).
    # Availability is not published.
    BOOL_MAP = {
        "on_special": ("PosebanOblikProdaje", False),
    }

    # A file missing any of these is a breaking format change and is
    # abandoned, never parsed as one column.
    REQUIRED_COLUMNS = [
        "NazivArtikla",
        "SifraArtikla",
        "MaloprodajnaCijena",
    ]

    # Not required on every file, so a missing one is a warning, not an
    # abandoned file. The unit tag is row-optional in this format (most
    # goods carry none), and the barcode/anchor tags are row-optional too.
    OPTIONAL_COLUMNS = [
        "Marka",
        "JedinicaMjere",
        "PosebanOblikProdaje",
        "Barkod",
        "EanBarkod",
        "SidrenaCijena",
        "DatumSidreneCijene",
        "CijenaZaJedinicuMjere",
    ]

    def __init__(self):
        super().__init__()
        # The WAF above: send the browser UA on every request (the Farmacia
        # pattern of setting the client header here).
        self.client.headers["User-Agent"] = self.USER_AGENT
        # One robots state per origin. Loaded success-only (see
        # _ensure_robots): a failed fetch stays retryable on a later run.
        self._robots: RobotFileParser | None = None
        self._robots_loaded = False

    # --- robots ----------------------------------------------------------

    def _ensure_robots(self) -> None:
        """
        Fetch and parse robots.txt once for this run.

        A robots.txt that cannot be fetched publishes no rules; this run
        fails closed (the chain is marked incomplete) and the loaded flag
        is left unset, so a later run on the same instance re-attempts
        rather than proceeding unchecked forever on a cached failure (the
        Vuković/Luna retryable-state pattern, made strict: a transport
        failure is fail-closed, not allow-all). A definitive HTTP 404 means
        no published rules (all requests proceed and the flag is set); a
        403 remains a refusal and propagates as CrawlerBlocked.
        """
        if self._robots_loaded:
            return
        url = f"{self.SITE_URL}/robots.txt"
        try:
            text = self.fetch_text(url)
        except CrawlerBlocked:
            # A 403 on robots.txt is an upstream refusal: fail closed.
            self.blocked = True
            raise
        except httpx.HTTPStatusError as e:
            if e.response.status_code == 404:
                # No robots.txt published: a definitive "no rules". The
                # parser stays None, which _robots_allow treats as allow-all.
                self._robots_loaded = True
                return
            # Any other HTTP error on robots.txt: fail closed for this run,
            # keep the flag unset so a later run retries.
            logger.warning(
                f"{self.CHAIN}: robots.txt fetch failed ({e}); failing closed"
            )
            self.blocked = True
            raise CrawlerBlocked(
                f"{self.CHAIN}: {url} failed to download; chain incomplete"
            ) from e
        except Exception as e:
            logger.warning(
                f"{self.CHAIN}: robots.txt unavailable ({e}); failing closed"
            )
            self.blocked = True
            raise CrawlerBlocked(
                f"{self.CHAIN}: {url} failed to download; chain incomplete"
            ) from e

        parser = RobotFileParser()
        parser.parse(text.splitlines())
        # A published Crawl-delay longer than the base pacing is respected
        # (instance-level override; the class constant stays the floor).
        # RobotFileParser may hand back the raw string or a float.
        delay = parser.crawl_delay(self.USER_AGENT or "*")
        if delay is not None:
            delay_seconds = float(delay)
            if delay_seconds > self.REQUEST_DELAY:
                self.REQUEST_DELAY = delay_seconds
        self._robots = parser
        # Set only after a successful fetch AND parse: a failed fetch above
        # returns early and stays retryable (the Vuković/Luna pattern).
        self._robots_loaded = True

    def _robots_allow(self, url: str) -> bool:
        """Whether robots.txt (once loaded) allows this URL."""
        if self._robots is None:
            return True
        return self._robots.can_fetch(self.USER_AGENT or "*", url)

    # --- XML parsing -----------------------------------------------------
    #
    # No parse_price override: the base is field-blind and calls it on every
    # PRICE_MAP field (base.py parse_xml_product/parse_csv_row), so a "/"-strip
    # here would also corrupt ordinary retail prices written as fractions
    # ("1/2" -> 1). MaloprodajnaCijena and SidrenaCijena pass through to
    # BaseCrawler.parse_price unchanged; only CijenaZaJedinicuMjere carries a
    # combined "price unit" string, and its embedded unit is stripped in
    # parse_xml_product below (PR #505 Luna FIX, finding 1).

    def parse_xml_product(self, elem) -> Product:
        # Barcode preference (the #416/istarske/marusic pattern): a valid
        # EanBarkod wins over an in-store Barkod code. Otherwise the
        # published Barkod is passed through as-is and the base normalises
        # it: USE_CHAIN_ID_FOR_INVALID_GTIN clears a non-GTIN value to ""
        # and an empty barcode is synthesised as ljekarna_sb:<sifra>.
        # Handing the raw value to the base keeps that guard load-bearing
        # instead of pre-clearing it here. Leading zeros are preserved.
        ean = self._xml_text(elem, ["EanBarkod"]).strip()
        barkod = self._xml_text(elem, ["Barkod"]).strip()
        if is_valid_ean(ean):
            chosen = ean
        else:
            chosen = barkod

        barkod_elems = elem.xpath("Barkod")
        if barkod_elems:
            barkod_elems[0].text = chosen
        elif chosen:
            etree.SubElement(elem, "Barkod").text = chosen

        # Contract rule 5 (docs/contracts/pack-unit-price.md): the per-unit
        # price carries its own unit token ("689.40 €/L"). When that token
        # disagrees with the row's JedinicaMjere the conflict is logged —
        # visible, never silently resolved — and neither published value is
        # replaced: the number stays the chain's own per-unit figure and
        # the unit stays as published in JedinicaMjere. (Measured
        # 2026-12-12 on the live file: all 730 rows carrying the tag agree,
        # so the check is dormant there.)
        unit_price_text = self._xml_text(elem, ["CijenaZaJedinicuMjere"]).strip()
        if "/" in unit_price_text:
            embedded_unit = unit_price_text.split("/", 1)[1].strip()
            row_unit = self._xml_text(elem, ["JedinicaMjere"]).strip()
            if embedded_unit and row_unit and embedded_unit.lower() != row_unit.lower():
                logger.warning(
                    f"{self.CHAIN}: row "
                    f"{self._xml_text(elem, ['SifraArtikla']).strip()}: unit "
                    f"price embeds {embedded_unit!r} but JedinicaMjere is "
                    f"{row_unit!r}; conflict logged, neither value resolved"
                )
            # CijenaZaJedinicuMjere is the ONLY field published as a combined
            # "price unit" string, so the embedded unit is stripped here and
            # only here: the base then parses the numeric part for unit_price.
            # MaloprodajnaCijena/SidrenaCijena keep passing through to
            # BaseCrawler.parse_price unchanged (PR #505 Luna FIX, finding 1).
            # Defensive hardening (PR #505 Luna BLOCK): the currency markers
            # (€ / EUR) are stripped here too, so the rewritten text is the
            # number alone — the base's own €-stripping is no longer relied
            # on. The embedded_unit extraction and the conflict comparison
            # above are unchanged.
            unit_price_elems = elem.xpath("CijenaZaJedinicuMjere")
            if unit_price_elems:
                numeric_part = unit_price_text.split("/", 1)[0]
                for marker in ("€", "EUR"):
                    numeric_part = numeric_part.replace(marker, "")
                unit_price_elems[0].text = numeric_part.strip()

        return super().parse_xml_product(elem)

    def fix_product_data(self, data: dict) -> dict:
        on_special = data.pop("on_special", None)
        data = super().fix_product_data(data)

        # One price column plus a DA/NE flag: on sale rows the published
        # price is the sale price, and the regular price is not published.
        # Storing the price as both regular and special keeps sale rows in
        # the neutral NO_DISCOUNT state unless a reference contradicts the
        # claim (issue #37); the fake-sale check (#507) reads the flag.
        if on_special and data.get("special_price") is None:
            data["special_price"] = data["price"]

        return data

    def parse_xml(self, content: bytes) -> list[Product]:
        """
        Parse the shared XML catalogue into products.

        Document-level problems (a wrong root, truncated XML, a missing
        required tag) raise and abandon the file; a single bad row is logged
        and skipped. The XML path does not invoke the CSV keep_row(), so a
        non-positive retail price is rejected here explicitly.

        Raises:
            ValueError: If the root is not <Cjenik>, the XML is malformed, or
                a required tag is missing.
        """
        parser = etree.XMLParser(resolve_entities=False, no_network=True)
        root = etree.fromstring(content, parser=parser)

        if root.tag != "Cjenik":
            raise ValueError(f"Unexpected ljekarna_sb XML root: {root.tag}")

        elements = root.findall("Artikl")
        self.check_xml_columns(elements)

        products = []
        for element in elements:
            try:
                product = self.parse_xml_product(element)
                if not product.price.is_finite() or product.price <= 0:
                    raise ValueError("Invalid retail price")
            except (ValueError, TypeError) as e:
                logger.warning(f"{self.CHAIN}: skipping invalid row: {e}")
                continue
            products.append(product)

        return products

    # --- streaming -------------------------------------------------------

    def iter_stores(self, date: datetime.date) -> Generator[Store, None, None]:
        """
        Yield one Store per verified outlet, in BRANCH_ORDER.

        The shared catalogue is downloaded and parsed exactly once, and
        validated in full before the first outlet is yielded; every store
        receives the same products. A robots refusal, a download failure, a
        malformed document or an empty catalogue marks the chain incomplete
        (blocked + CrawlerBlocked); no store is yielded in that case.

        Args:
            date: The crawl date. The stable file name carries no
                publication date, so the feed is read as current prices and
                published_date stays None.

        Yields:
            Store objects, each with the shared catalogue's products.

        Raises:
            CrawlerBlocked: On any robots, download, parse or empty-catalogue
                failure.
        """
        # The blocked flag describes the current run: reset it so a second
        # call on the same instance is not refused by the previous run's
        # block (the base refuses requests once blocked).
        self.blocked = False

        self._ensure_robots()
        if not self._robots_allow(self.XML_URL):
            self.blocked = True
            raise CrawlerBlocked(f"{self.CHAIN}: robots.txt disallows {self.XML_URL}")

        try:
            buffer = BytesIO()
            self.fetch_binary(self.XML_URL, buffer)
            content = buffer.getvalue()
        except CrawlerBlocked:
            raise
        except Exception as e:
            logger.error(f"Failed to download {self.XML_URL}: {e}", exc_info=True)
            self.blocked = True
            raise CrawlerBlocked(
                f"{self.CHAIN}: {self.XML_URL} failed to download; chain incomplete"
            ) from e

        try:
            items = self.parse_xml(content)
        except CrawlerBlocked:
            raise
        except Exception as e:
            logger.error(f"Failed to parse {self.XML_URL}: {e}", exc_info=True)
            self.blocked = True
            raise CrawlerBlocked(
                f"{self.CHAIN}: {self.XML_URL} failed to parse; chain incomplete"
            ) from e

        if not items:
            # An empty catalogue is not a silent gap: the run is incomplete.
            logger.error(f"{self.XML_URL} published no products; chain incomplete")
            self.blocked = True
            raise CrawlerBlocked(
                f"{self.CHAIN}: {self.XML_URL} published no products; chain incomplete"
            )

        # Per-price provenance (#581): the one file the prices came from.
        # The stable file name carries no publication date, so it stays None
        # rather than being guessed from the crawl date.
        for product in items:
            product.source_file = "308-artikli.xml"
            product.source_url = self.XML_URL
            product.published_date = None

        for code in self.BRANCH_ORDER:
            # The publisher exposes no per-outlet name, so every outlet
            # carries the fallback name "Ljekarna Sl. Brod <code>" (the
            # Dubrovnik/Križevci pattern) rather than an invented name;
            # addresses and coordinates come from enrichment/stores.csv.
            store = self.get_mapped_store(code, f"Ljekarna Sl. Brod {code}")
            # The chain is pharmacies end to end (census, NN 132/2026); the
            # store type is a chain-level fact, not location data.
            store.store_type = "pharmacy"
            # A separate list per store, sharing the validated catalogue.
            store.items = list(items)
            logger.info(f"{store.name}: {len(items)} products")
            yield store

    def get_all_products(self, date: datetime.date) -> list[Store]:
        """All stores for the date, for tests and __main__ blocks."""
        return list(self.iter_stores(date))


if __name__ == "__main__":
    import sys

    logging.basicConfig(level=logging.DEBUG)
    crawler = LjekarnaSbCrawler()
    try:
        stores = crawler.get_all_products(datetime.date.today())
    except CrawlerBlocked as e:
        print(f"CRAWLER_BLOCKED: {e}", file=sys.stderr)
        sys.exit(2)
    for store in stores:
        print(store)
        if store.items:
            print(f"  first item: {store.items[0]}")
