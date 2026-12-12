"""
Crawler for Ljekarna Marušić (Zagreb) prices (necesrazbojnice-crawler#447).

Discovery
---------
The chain publishes one XML price list per branch per day. The price-list
archive at https://www.ljekarna-marusic.hr/cjenik/ links every file still
online (roughly the last month) as absolute S3 URLs; the files themselves
live on the S3 bucket https://ljekarna-marusic.s3.amazonaws.com under
/media/cjenici/. Only published files are read; product pages are never
scraped.

The file name encodes the OIB, the address, the branch number, the goods
list and the publication date and time, e.g.
"55844543736_Ljekarna_Fallerovo-%C5%A1etali%C5%A1te-44-Zagreb_02_Roba_001_
20261211_0616.xml". Files published before 2026-11-17 lack the OIB prefix
and the "Roba" segment and use a six-digit time; the archive still links
them, so both forms are matched.

Branch identity
---------------
The census (pharmacies-20261211) holds four Marušić records, but the
publisher exposes exactly two price branches, both in Zagreb, under one OIB
(55844543736):

  * branch 01 — "Ljekarnička jedinica 1 - Ravnice", IV Maksimirsko naselje
    21 (census record "Ljekarna Marina Marušić Fojs", sjedište);
  * branch 02 — "Ljekarnička jedinica 2 - Ljubljanica", Fallerovo šetalište
    44 (census record "Fallerovo š. 44").

The two branch names and addresses are the publisher's own, taken from its
contact page on 2026-12-12. The fourth census record (Donji Miholjac) has
no published price list and its address is not among the publisher's two
locations, so it is not crawled; the repeated Maksimirsko naselje record is
a duplicate address with no coordinates and adds no third branch. Two
branches are crawled, never four, and each branch's prices come only from
its own file. The branch number in the file name is the store identity;
store metadata (address, coordinates) is resolved through
enrichment/stores.csv, keyed by that branch number.

Politeness
----------
robots.txt is fetched once per origin and consulted before every request.
The website answers robots.txt with 404 and the S3 bucket with 403
AccessDenied — the bucket's standard response for a missing object, not a
ban (both measured 2026-12-12): neither publishes rules and all requests
proceed. A robots.txt that cannot be fetched publishes no rules; this
adapter fails closed for THAT run (the chain is marked incomplete) and
leaves the "loaded" flag unset, so a later run on the same instance
re-attempts robots.txt rather than proceeding unchecked forever on a cached
failure (the Vuković/Luna retryable-state pattern, made stricter: a
transport failure is fail-closed, not allow-all). REQUEST_DELAY is 1.0 s
between requests (ticket: at least one second).

Fails closed (the Čakovec rule): a discovery failure, a branch the adapter
does not know, a download failure, malformed XML or a branch with zero valid
products marks the chain incomplete (blocked flag + CrawlerBlocked); the
stores yielded before it are kept by crawl_chain. A verified branch whose
file is missing from the archive is logged and skipped, not fatal: one
location's file can lapse without invalidating the other's prices.
"""

import datetime
import logging
import re
from io import BytesIO
from typing import Generator
from urllib.parse import urljoin, urlsplit
from urllib.robotparser import RobotFileParser

import httpx
from lxml import etree  # type: ignore

from common.barcodes import is_valid_ean

from .base import BaseCrawler, CrawlerBlocked
from .models import Product, Store

logger = logging.getLogger(__name__)


class MarusicCrawler(BaseCrawler):
    """Ljekarna Marušić price-list adapter (see the module docstring)."""

    CHAIN = "marusic"
    SITE_URL = "https://www.ljekarna-marusic.hr"
    S3_BASE = "https://ljekarna-marusic.s3.amazonaws.com"
    INDEX_URL = f"{SITE_URL}/cjenik/"

    # The S3 host the price-list files live on; discovery links pointing
    # anywhere else are rejected (a foreign host is not this chain's file).
    S3_HOST = urlsplit(S3_BASE).netloc

    # Polite to the retailer: at least one second between requests.
    REQUEST_DELAY = 1.0

    # "SifraArtikla" is a pharmacy-internal code, not a GTIN; export it when
    # the barcode tags hold no valid EAN (the #416 pattern).
    USE_CHAIN_ID_FOR_INVALID_GTIN = True

    # The chain publishes the anchor reference date per row
    # ("DatumSidreneCijene"); no chain-wide reference date is stated.
    ANCHOR_PRICE_DATE = None

    # The verified priced branches, as publisher branch numbers in iteration
    # order. The branch number is the store_id and the key in
    # enrichment/stores.csv.
    BRANCH_ORDER = ("01", "02")

    # The branch names the publisher's own site uses ("Ljekarnička jedinica
    # 1 - Ravnice", "Ljekarnička jedinica 2 - Ljubljanica", captured
    # 2026-12-12), rendered as chain + location.
    STORE_NAMES = {
        "01": "Ljekarna Marušić Ravnice",
        "02": "Ljekarna Marušić Ljubljanica",
    }

    # "<oib>_Ljekarna_<name>_<branch>[_<type>]_001_<yyyymmdd>_<hhmm[ss]>.xml".
    # The OIB prefix and the type segment ("Roba") are absent from files
    # published before 2026-11-17, whose time has six digits instead of four.
    FILE_PATTERN = re.compile(
        r"^(?:(?P<oib>\d+)_)?Ljekarna_(?P<name>.+)_(?P<branch>\d{2})"
        r"(?:_(?P<type>[A-Za-z]+))?_001_(?P<date>\d{8})_(?P<time>\d{4,6})\.xml$"
    )

    PRICE_MAP = {
        # "MaloprodajnaCijena" is the retail price. "CijenaZaJedinicuMjere"
        # is the per-unit price ("321.80 €/l"), row-optional. "SidrenaCijena"
        # is the NN 101/2026 anchor price the chain publishes beside it.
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
        # The name the chain publishes for a special form of sale, present
        # only on the rows it flags "Da".
        "special_sale_type": ("PosebanOblikProdajeNaziv", False),
    }

    # PosebanOblikProdaje is a DA/NE flag for the special form of sale. On
    # sale rows the published price is the sale price, so the flag turns into
    # special_price in fix_product_data (like Instar/Gljz). Availability is
    # not published.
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
    # abandoned file. The unit tags are row-optional in this format (per-piece
    # goods carry none), and EanBarkod is absent on rows without a barcode.
    OPTIONAL_COLUMNS = [
        "Marka",
        "PosebanOblikProdaje",
        "Barkod",
        "SidrenaCijena",
        "DatumSidreneCijene",
        "JedinicaMjere",
        "CijenaZaJedinicuMjere",
        "EanBarkod",
        "PosebanOblikProdajeNaziv",
    ]

    def __init__(self):
        super().__init__()
        # One robots state per origin: discovery reads the website, the
        # downloads read S3. Each is loaded success-only (see _ensure_*).
        self._site_robots: RobotFileParser | None = None
        self._site_robots_loaded = False
        self._s3_robots: RobotFileParser | None = None
        self._s3_robots_loaded = False

    # --- robots ----------------------------------------------------------

    def _ensure_site_robots(self) -> None:
        """
        Fetch and parse the website robots.txt once for this run.

        The live site answers robots.txt with 404 (measured 2026-12-12): a
        definitive "no rules published", so all requests proceed and the
        loaded flag is set. A robots.txt that cannot be fetched publishes no
        rules; this run fails closed (the chain is marked incomplete) and the
        loaded flag is left unset, so a later run on the same instance
        re-attempts rather than proceeding unchecked forever on a cached
        failure (the Vuković/Luna retryable-state pattern, made stricter).
        """
        if self._site_robots_loaded:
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
                self._site_robots_loaded = True
                return
            # Any other HTTP error on robots.txt: fail closed for this run,
            # keep the flag unset so a later run retries.
            logger.warning(
                f"{self.CHAIN}: website robots.txt fetch failed ({e}); failing closed"
            )
            self.blocked = True
            raise CrawlerBlocked(
                f"{self.CHAIN}: {url} failed to download; chain incomplete"
            ) from e
        except Exception as e:
            logger.warning(
                f"{self.CHAIN}: website robots.txt unavailable ({e}); failing closed"
            )
            self.blocked = True
            raise CrawlerBlocked(
                f"{self.CHAIN}: {url} failed to download; chain incomplete"
            ) from e

        parser = RobotFileParser()
        parser.parse(text.splitlines())
        self._site_robots = parser
        self._site_robots_loaded = True

    def _ensure_s3_robots(self) -> None:
        """
        Fetch and parse the S3 bucket robots.txt once for this run.

        The bucket answers a request for a missing robots.txt with 403 and an
        AccessDenied error body — its standard response for a missing object,
        not a ban (measured 2026-12-12). That is treated as "no rules
        published": the blocked flag the 403 sets is reset and all downloads
        proceed. A 403 that is not the missing-object response is a real
        refusal and propagates. Any other failure publishes no rules; this
        run fails closed and the loaded flag is left unset so a later run
        re-attempts.
        """
        if self._s3_robots_loaded:
            return
        url = f"{self.S3_BASE}/robots.txt"
        try:
            text = self.fetch_text(url)
        except CrawlerBlocked as e:
            if self._is_missing_object_403(e):
                logger.info(
                    f"{self.CHAIN}: S3 robots.txt not published (AccessDenied), "
                    "allowing all"
                )
                # The 403 set the blocked flag; this is a false positive (a
                # missing object, not a ban), so clear it and record that the
                # bucket publishes no rules.
                self.blocked = False
                self._s3_robots_loaded = True
                return
            raise
        except httpx.HTTPStatusError as e:
            if e.response.status_code == 404:
                # No robots.txt published: a definitive "no rules". The
                # parser stays None, which _robots_allow treats as allow-all.
                self._s3_robots_loaded = True
                return
            logger.warning(
                f"{self.CHAIN}: S3 robots.txt fetch failed ({e}); failing closed"
            )
            self.blocked = True
            raise CrawlerBlocked(
                f"{self.CHAIN}: {url} failed to download; chain incomplete"
            ) from e
        except Exception as e:
            logger.warning(
                f"{self.CHAIN}: S3 robots.txt unavailable ({e}); failing closed"
            )
            self.blocked = True
            raise CrawlerBlocked(
                f"{self.CHAIN}: {url} failed to download; chain incomplete"
            ) from e

        parser = RobotFileParser()
        parser.parse(text.splitlines())
        self._s3_robots = parser
        self._s3_robots_loaded = True

    @staticmethod
    def _is_missing_object_403(exc: CrawlerBlocked) -> bool:
        """
        Whether a CrawlerBlocked is S3's "missing object" 403, not a ban.

        S3 answers a request for a missing object with 403 and an AccessDenied
        error body; that is not a refusal of our requests. A 403 with an empty
        body is the same missing-object response as seen by some clients. Any
        other 403 body is treated as a real block by the caller.
        """
        cause = exc.__cause__
        if not isinstance(cause, httpx.HTTPStatusError):
            return False
        response = cause.response
        if response.status_code != 403:
            return False
        body = response.text
        return "AccessDenied" in body or not body.strip()

    def _robots_allow(self, parser: RobotFileParser | None, url: str) -> bool:
        """Whether robots.txt (once loaded) allows this URL."""
        if parser is None:
            return True
        return parser.can_fetch(self.USER_AGENT or "*", url)

    # --- discovery -------------------------------------------------------

    def parse_index(
        self, html: str, date: datetime.date
    ) -> list[tuple[str, str, datetime.date]]:
        """
        Find the latest eligible price-list file for each branch.

        The archive links every file still online, in both file-name forms.
        Each link is accepted only if it points at this chain's S3 host, under
        the published /media/cjenici/ path (no traversal), and names a goods
        list ("Roba", or the untyped pre-2026-11-17 form); service lists
        ("Usluga") and foreign hosts are rejected. For each branch the file
        with the latest publication date on or before the requested date is
        kept; ties break on the later time. A file dated after the requested
        date is not yet eligible.

        Returns:
            List of (download URL, branch number, publication date), sorted by
            branch number.

        Raises:
            ValueError: If no linked file is an eligible goods list.
        """
        best: dict[
            str, tuple[datetime.date, str, str]
        ] = {}  # branch -> (date, time, url)

        for href in re.findall(r'href="([^"]+\.xml)"', html):
            # The real page links absolute S3 URLs; urljoin also covers
            # relative ones without changing the absolute form.
            url = urljoin(self.INDEX_URL + "/", href)
            parts = urlsplit(url)

            # Host guard: only this chain's S3 bucket publishes its files.
            if parts.netloc != self.S3_HOST:
                logger.debug(f"Skipping link from a foreign host: {href}")
                continue

            # Path guard: the published prefix, no traversal out of it.
            path = parts.path
            if not path.startswith("/media/cjenici/") or ".." in path.split("/"):
                logger.debug(f"Skipping link outside the published path: {href}")
                continue

            m = self.FILE_PATTERN.match(path.rsplit("/", 1)[-1])
            if not m:
                logger.debug(f"Skipping link, filename did not match pattern: {href}")
                continue

            # Type guard: goods lists only, never service lists. The untyped
            # pre-2026-11-17 form carries no type segment and is a goods list.
            if m["type"] is not None and m["type"] != "Roba":
                logger.debug(f"Skipping link, not a goods list: {href}")
                continue

            try:
                file_date = datetime.date(
                    int(m["date"][:4]), int(m["date"][4:6]), int(m["date"][6:])
                )
            except ValueError:
                logger.debug(f"Skipping link, invalid date in file name: {href}")
                continue

            if file_date > date:
                continue  # a future publication is not yet eligible

            branch = m["branch"]
            previous = best.get(branch)
            if previous is None or (file_date, m["time"]) > (previous[0], previous[1]):
                best[branch] = (file_date, m["time"], url)

        if not best:
            raise ValueError(f"No eligible price-list files found on {self.INDEX_URL}")

        return sorted(
            (url, branch, file_date) for branch, (file_date, _time, url) in best.items()
        )

    # --- XML parsing -----------------------------------------------------

    @staticmethod
    def parse_price(price_str: str | None, required: bool = True):
        # Unit prices are published as "321.80 €/l"; keep the numeric part.
        if price_str and "/" in price_str:
            price_str = price_str.split("/", 1)[0]
        return BaseCrawler.parse_price(price_str, required=required)

    def parse_xml_product(self, elem) -> Product:
        # Barcode preference (the #416/istarske pattern): a valid EanBarkod
        # wins over an in-store Barkod code. Otherwise the published Barkod is
        # passed through as-is and the base normalises it: USE_CHAIN_ID_FOR_
        # INVALID_GTIN clears a non-GTIN value to "" and an empty barcode is
        # synthesised as marusic:<sifra>. Handing the raw value to the base
        # keeps that guard load-bearing instead of pre-clearing it here.
        # Every article carries a Barkod tag (measured 2026-12-12), so the
        # chosen value is written there in place for the base to read; a row
        # without a Barkod tag but with a valid EAN gets one added.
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
        Parse one branch's XML price list into products.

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
            raise ValueError(f"Unexpected Marusic XML root: {root.tag}")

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
        Discover and yield one Store per verified branch, in branch order.

        Each branch's products are parsed from its own file and yielded as
        soon as they are complete; nothing is accumulated across the chain.
        A discovery failure, an unknown branch, a missing verified branch, a
        download failure, malformed XML or an empty branch marks the chain
        incomplete (blocked + CrawlerBlocked); the stores yielded before it
        are kept by crawl_chain.

        Args:
            date: The date to crawl for. The latest file published on or
                before this date is used per branch.

        Yields:
            Store objects, each with its products.

        Raises:
            CrawlerBlocked: On any discovery, download, parse or empty-chain
                failure, or a robots.txt exclusion.
        """
        # The blocked flag describes the current run: reset it so a second
        # call on the same instance is not refused by the previous run's
        # block (the base refuses requests once blocked).
        self.blocked = False

        self._ensure_site_robots()
        if not self._robots_allow(self._site_robots, self.INDEX_URL):
            self.blocked = True
            raise CrawlerBlocked(f"{self.CHAIN}: robots.txt disallows {self.INDEX_URL}")

        try:
            html = self.fetch_text(self.INDEX_URL)
        except CrawlerBlocked:
            raise
        except Exception as e:
            logger.error(f"Failed to fetch the price-list index: {e}", exc_info=True)
            self.blocked = True
            raise CrawlerBlocked(
                f"{self.CHAIN}: {self.INDEX_URL} failed to download; chain incomplete"
            ) from e

        try:
            discovered = self.parse_index(html, date)
        except ValueError as e:
            logger.error(f"Failed to parse the price-list index: {e}", exc_info=True)
            self.blocked = True
            raise CrawlerBlocked(
                f"{self.CHAIN}: {self.INDEX_URL} has no eligible price lists; "
                "chain incomplete"
            ) from e

        known_branches = set(self.BRANCH_ORDER)
        for _url, branch, _date in discovered:
            if branch not in known_branches:
                # A branch the adapter does not know has no metadata row and
                # no verified identity; fail closed before any download
                # rather than invent one (missing geocode, #93).
                logger.error(f"Index links unknown branch {branch}; chain incomplete")
                self.blocked = True
                raise CrawlerBlocked(
                    f"{self.CHAIN}: index links unknown branch {branch}; "
                    "chain incomplete"
                )

        self._ensure_s3_robots()

        by_branch = {branch: (url, file_date) for url, branch, file_date in discovered}
        for branch in sorted(by_branch):
            if branch not in known_branches:
                continue  # filtered above; defensive
            url, file_date = by_branch[branch]
            if not self._robots_allow(self._s3_robots, url):
                self.blocked = True
                raise CrawlerBlocked(f"{self.CHAIN}: robots.txt disallows {url}")

            try:
                buffer = BytesIO()
                self.fetch_binary(url, buffer)
                content = buffer.getvalue()
            except CrawlerBlocked:
                raise
            except Exception as e:
                logger.error(f"Failed to download {url}: {e}", exc_info=True)
                self.blocked = True
                raise CrawlerBlocked(
                    f"{self.CHAIN}: {url} failed to download; chain incomplete"
                ) from e

            try:
                items = self.parse_xml(content)
            except CrawlerBlocked:
                raise
            except Exception as e:
                logger.error(f"Failed to parse {url}: {e}", exc_info=True)
                self.blocked = True
                raise CrawlerBlocked(
                    f"{self.CHAIN}: {url} failed to parse; chain incomplete"
                ) from e

            if not items:
                # An empty branch is not a silent gap either: the run is
                # incomplete, and the stores yielded before it are kept.
                logger.error(f"{url} published no products; chain incomplete")
                self.blocked = True
                raise CrawlerBlocked(
                    f"{self.CHAIN}: {url} published no products; chain incomplete"
                )

            store = self.get_mapped_store(branch, self.STORE_NAMES[branch])
            # The chain is pharmacies end to end (census, NN 132/2026); the
            # store type is a chain-level fact, not location data. The
            # enrichment map is appended in #464, so it carries no type yet.
            store.store_type = "pharmacy"
            store.items = items

            # Per-price provenance (#581): the file the prices came from and
            # the publication date stated in its file name.
            source_file = url.rsplit("/", 1)[-1]
            for product in items:
                product.source_file = source_file
                product.source_url = url
                product.published_date = file_date

            logger.info(f"{store.name}: {len(items)} products")
            yield store

    def get_all_products(self, date: datetime.date) -> list[Store]:
        """All stores for the date, for tests and __main__ blocks."""
        return list(self.iter_stores(date))


if __name__ == "__main__":
    import sys

    logging.basicConfig(level=logging.DEBUG)
    crawler = MarusicCrawler()
    try:
        stores = crawler.get_all_products(datetime.date.today())
    except CrawlerBlocked as e:
        print(f"CRAWLER_BLOCKED: {e}", file=sys.stderr)
        sys.exit(2)
    for store in stores:
        print(store)
        if store.items:
            print(f"  first item: {store.items[0]}")
