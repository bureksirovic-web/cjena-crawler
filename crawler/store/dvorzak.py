import datetime
import logging
import re
from io import BytesIO
from typing import IO, Generator, Optional
from urllib.parse import urljoin, urlsplit
from urllib.robotparser import RobotFileParser

import httpx
from lxml import etree  # type: ignore

from crawler.store.models import Product, Store

from .base import BaseCrawler, CrawlerBlocked

logger = logging.getLogger(__name__)


class DvorzakCrawler(BaseCrawler):
    """
    Crawler for Ljekarne Dvoržak pharmacy prices.

    Dvoržak publishes machine-readable XML price lists (not CSV) under
    https://www.ljekarne-dvorzak.hr/wp-content/uploads/ji-cjenici/, one
    file per pharmacy branch per day; the archive page
    https://www.ljekarne-dvorzak.hr/arhiva-cjenika/ links the published
    files. NN 132/2026 requires pharmacies to publish daily price lists
    of non-prescription goods; the site serves the published files
    directly, so no product pages are scraped. The chain has 5 pharmacies
    in the 2026-12-11 census (HZZO 2023 + OSM); they are reconciliation
    candidates, and the priced coverage is measured from the published
    files, not from the census count.

    The file name carries the store metadata, e.g.
    "21981372220_003_SLAVENSKOG610000ZAGREBHRVATSKA_002_ROBA_0009_
    20261211_0700.xml": the company OIB, the branch code ("003", preserved
    as published), the address as an unbroken blob (street, house number,
    postcode, city, country), the goods-list number, the "ROBA" goods
    type, a sequence number and the publication date and time. Only the
    ROBA files for the requested date are read; a branch with several
    editions for the date keeps the one published last, so stale or
    duplicate editions are rejected.

    Every article carries the NN fields under the chain's own tag names:
    ID (product code), Barkod (barcode), Naziv (name), JedinicaMjere
    (unit), MPC (retail price), Raspolozivo (availability, DA/NE) and
    the anchor price SidrenaMPC with its own date DatumSidreneCijene,
    published per row as an ISO timestamp ("2026-09-10T00:00:00") and
    normalized to the date part before parsing. The chain publishes no
    unit price, so the base price = unit-price fallback applies.

    Only the chain's own hosts may serve the price lists; an off-chain
    link on the archive page is skipped before it can be fetched (the
    istarske.py pattern, Luna review PR #210). Links whose path carries
    ".." traversal segments are rejected before fetching: urljoin folds
    them onto the chain host, and the folded form would otherwise pass
    the host and filename checks (the vzz.py pattern, PR #485 review
    S3-1).

    Politeness beyond the throttle: the adapter checks the host's
    robots.txt before fetching anything (RFC 9309), the lepes.py pattern
    (PR #467/#448): a disallowed URL raises CrawlerBlocked; a 404
    robots.txt means "no rules" (allow all); 403, 429, 5xx and network
    errors fail closed. The robots.txt is fetched once per host.
    """

    CHAIN = "dvorzak"
    BASE_URL = "https://www.ljekarne-dvorzak.hr"
    INDEX_URL = f"{BASE_URL}/arhiva-cjenika/"

    # Polite to the retailer: at least two seconds between requests,
    # retries included (the base _with_retry paces every attempt).
    REQUEST_DELAY = 2.0

    # #416: the feed's ID column feeds the barcode synthesis when the
    # Barkod column does not carry a valid GTIN.
    USE_CHAIN_ID_FOR_INVALID_GTIN = True

    # "<oib>_<branch>_<address-blob>_<goods>_<TYPE>_<seq>_<yyyymmdd>_<hhmm>.xml".
    # The goods type is matched case-insensitively; only "ROBA" lists are
    # price lists, so the other types (e.g. services) are rejected.
    FILE_PATTERN = re.compile(
        r"^(?P<oib>\d+)_(?P<branch>\d+)_(?P<address>[^_]+)"
        r"_\d+_ROBA_\d+_(?P<date>\d{8})_(?P<time>\d{4})\.xml$",
        re.IGNORECASE,
    )

    # The address blob is published as unbroken uppercase text, e.g.
    # "SLAVENSKOG610000ZAGREBHRVATSKA": street, house number, five-digit
    # postcode, city, optional country. The house number is matched
    # lazily so the five-digit postcode anchors the split.
    ADDRESS_PATTERN = re.compile(
        r"^(?P<street>[A-ZČĆŠĐŽ]+)(?P<house>\d+?)"
        r"(?P<zipcode>\d{5})(?P<city>[A-ZČĆŠĐŽ]+?)(?:HRVATSKA)?$"
    )

    # Only the chain's own site may serve the price lists (istarske.py
    # pattern, Luna review PR #210).
    ALLOWED_HOSTS = {"ljekarne-dvorzak.hr", "www.ljekarne-dvorzak.hr"}

    PRICE_MAP = {
        "price": ("MPC", True),
        # The chain publishes no unit price; the base contract fills it
        # with the retail price.
        "unit_price": ("", False),
        # The NN 132/2026 anchor price, per row.
        "anchor_price": ("SidrenaMPC", False),
    }

    FIELD_MAP = {
        "product": ("Naziv", True),
        "product_id": ("ID", True),
        "brand": ("", False),  # not published
        "quantity": ("", False),  # not published
        "unit": ("JedinicaMjere", False),
        "barcode": ("Barkod", False),
        "category": ("", False),  # not published
        # The anchor price date is published per row, as an ISO timestamp.
        "anchor_price_date": ("DatumSidreneCijene", False),
    }

    # Raspolozivo is the NN 101/2026 availability flag (DA/NE).
    BOOL_MAP = {
        "available": ("Raspolozivo", False),
    }

    REQUIRED_COLUMNS = [
        "MPC",
        "ID",
        "Naziv",
        "Barkod",
    ]

    # Expected but tolerated: a missing one is logged and parsing continues.
    OPTIONAL_COLUMNS = [
        "JedinicaMjere",
        "Raspolozivo",
        "SidrenaMPC",
        "DatumSidreneCijene",
    ]

    # No header states an anchor date; each row carries one in
    # DatumSidreneCijene, which fix_product_data normalizes and the base
    # parse_anchor_date reads per row.
    ANCHOR_PRICE_DATE = None

    def __init__(self):
        super().__init__()
        # robots.txt per host: None means "checked, no rules" (a 404);
        # a RobotFileParser holds the parsed rules.
        self._robots: dict[str, RobotFileParser | None] = {}

    # --- robots.txt (RFC 9309) — the lepes.py pattern, PR #485 review F1 ---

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
            if status == 429 or status >= 500:
                raise CrawlerBlocked(
                    f"{self.CHAIN}: robots.txt returned {status}"
                ) from e
            # RFC 9309: 4xx except 429 means "no rules" — allow all.
            return None
        except httpx.HTTPError as e:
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

        Args:
            url: URL to download.
            **kwargs: Passed through to fetch_text.

        Returns:
            The decoded page or file content.

        Raises:
            CrawlerBlocked: robots.txt disallows the URL, or the robots.txt
                could not be read safely (fail closed).
        """
        if not self._robots_allows(url):
            raise CrawlerBlocked(f"{self.CHAIN}: robots.txt disallows {url}")
        return self.fetch_text(url, **kwargs)

    def fetch_binary_polite(self, url: str, fp: IO[bytes]) -> None:
        """
        Download a binary file after checking the host's robots.txt.

        Args:
            url: URL to download.
            fp: Open file to write to (the base fetch_binary contract).

        Raises:
            CrawlerBlocked: robots.txt disallows the URL, or the robots.txt
                could not be read safely (fail closed).
        """
        if not self._robots_allows(url):
            raise CrawlerBlocked(f"{self.CHAIN}: robots.txt disallows {url}")
        self.fetch_binary(url, fp)

    def _is_chain_url(self, url: str) -> bool:
        """True when the URL is HTTPS on the chain's own host."""
        parts = urlsplit(url)
        return parts.scheme == "https" and (parts.hostname or "") in self.ALLOWED_HOSTS

    def parse_store_from_filename(self, url: str) -> Optional[Store]:
        """
        Extract the pharmacy store from the file name.

        Args:
            url: URL of the store's XML price list

        Returns:
            Store object with parsed store information, or None if parsing
            fails
        """
        filename = url.rsplit("/", 1)[-1]
        m = self.FILE_PATTERN.match(filename)
        if not m:
            logger.warning(f"Filename doesn't match expected pattern: {filename}")
            return None

        # The branch code is preserved exactly as published, leading zeros
        # included ("003").
        store_id = m["branch"]

        street_address = ""
        city = ""
        zipcode = ""
        am = self.ADDRESS_PATTERN.match(m["address"])
        if am:
            street_address = f"{am['street'].capitalize()} {am['house']}"
            city = am["city"].capitalize()
            zipcode = am["zipcode"]
        else:
            # The blob could not be split; keep the store so its prices are
            # not lost, and report it rather than guess an address.
            logger.warning(
                f"Address blob not recognized, store kept without address: "
                f"{m['address']}"
            )

        store = Store(
            chain=self.CHAIN,
            store_id=store_id,
            name=f"Ljekarne Dvoržak {store_id}",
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

    def parse_index(self, html: str, date: datetime.date) -> list[tuple[str, Store]]:
        """
        Find the day's file for each store on the archive page.

        Only ROBA files for the requested date are selected. A branch with
        several files for the date keeps the one published last, so stale
        or duplicate editions are rejected. Links off the chain's own
        hosts are skipped before they can be fetched, and links whose
        path carries ".." traversal segments are rejected before the
        urljoin-folded form is trusted (the vzz.py pattern, PR #485
        review S3-1). Stores without a file for the date are simply
        absent.

        Raises:
            ValueError: If no file for the date is linked at all
        """
        # branch code -> (time, url, store) of the latest edition that day
        best: dict[str, tuple[str, str, Store]] = {}
        available: set[datetime.date] = set()

        for href in re.findall(r'href="([^"]+\.xml)"', html):
            # The real page links absolute URLs; urljoin also covers relative
            # ones without changing the absolute form.
            # INDEX_URL already ends with a slash, so urljoin resolves
            # relative links against the archive page as-is.
            url = urljoin(self.INDEX_URL, href)
            # Reject traversal links explicitly (the vzz.py ".." idiom,
            # PR #485 review S3-1): urljoin folds "../../etc/x.xml" onto
            # the chain host, and the folded URL would then pass the host
            # and filename checks. The raw href's path segments are
            # checked before the folded URL is trusted.
            if ".." in urlsplit(href).path.split("/"):
                logger.debug(f"Skipping link, traversal in path: {href}")
                continue
            if not self._is_chain_url(url):
                logger.debug(f"Skipping link, off-chain host: {href}")
                continue

            m = self.FILE_PATTERN.match(url.rsplit("/", 1)[-1])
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

            store = self.parse_store_from_filename(url)
            if store is None:
                continue

            previous = best.get(store.store_id)
            if previous is None or m["time"] > previous[0]:
                best[store.store_id] = (m["time"], url, store)

        if not best:
            raise ValueError(
                f"No price list found for {date} "
                f"(available: {[d.isoformat() for d in sorted(available)]})"
            )

        urls = [(url, store) for _time, url, store in best.values()]
        logger.info(f"Found {len(urls)} price lists for {date}")
        return urls

    def get_index(self, date: datetime.date) -> list[tuple[str, Store]]:
        """Fetch the archive page (robots-checked) and select the day's
        files for it."""
        html = self.fetch_polite(self.INDEX_URL)
        return self.parse_index(html, date)

    def parse_xml_content(self, content: bytes) -> list[Product]:
        """
        Parse one XML goods list into products.

        Every <Artikal> element is one product. A row that fails to parse
        is logged and skipped; a file missing a required tag is abandoned.

        Raises:
            ValueError: If a required tag is missing.
        """
        root = etree.fromstring(content)
        elements = root.xpath("//Artikal")
        self.check_xml_columns(elements)

        products = []
        for element in elements:
            try:
                products.append(self.parse_xml_product(element))
            except Exception as e:
                logger.warning(f"Failed to parse product: {e}", exc_info=True)
                continue
        return products

    def fix_product_data(self, data: dict) -> dict:
        # The chain publishes the per-row anchor date as an ISO timestamp
        # ("2026-09-10T00:00:00"); normalize it to the date part before
        # the base anchor-date parsing runs (#443 edge case).
        value = data.get("anchor_price_date")
        if isinstance(value, str) and "T" in value:
            data["anchor_price_date"] = value.split("T", 1)[0]
        return super().fix_product_data(data)

    def iter_stores(self, date: datetime.date) -> Generator[Store, None, None]:
        """
        Fetch the day's price lists and yield the stores one at a time.

        Args:
            date: The date for which to fetch the price lists

        Yields:
            Store objects, each with its products.

        Raises:
            ValueError: If the archive page links no file for the date
            httpx.HTTPError: If the index page cannot be downloaded
            CrawlerBlocked: If robots.txt refuses the fetches (fail closed)
                or the site bans us mid-chain.
        """
        try:
            entries = self.get_index(date)
        except CrawlerBlocked:
            # robots.txt refused the index, or the site banned us: the
            # chain is incomplete (blocked flag), fail closed.
            self.blocked = True
            raise
        except ValueError as e:
            # No file for the date is a normal gap, not a format break.
            logger.info(f"No Dvoržak price list for {date}: {e}")
            return

        for url, store in entries:
            # A store that fails after the retries is skipped, not the chain.
            # A robots refusal is a policy block, not a per-store error: it
            # fails closed (blocked flag + CrawlerBlocked), the lepes rule.
            try:
                buffer = BytesIO()
                self.fetch_binary_polite(url, buffer)
            except CrawlerBlocked:
                self.blocked = True
                raise
            except Exception as e:
                logger.error(f"Error downloading {url}: {e}", exc_info=True)
                continue

            try:
                items = self.parse_xml_content(buffer.getvalue())
            except ValueError as e:
                logger.error(f"Failed to parse {url}: {e}", exc_info=True)
                continue

            # Per-price provenance (#581): the publication date comes from
            # the file name, never guessed.
            published = self._published_date(url)
            filename = url.rsplit("/", 1)[-1]
            for product in items:
                product.published_date = published
                product.source_url = url
                product.source_file = filename

            store.items = items
            logger.info(f"Dvoržak {store.name}: {len(items)} products")
            yield store

    def _published_date(self, url: str) -> Optional[datetime.date]:
        """The publication date stated in the file name, or None."""
        m = self.FILE_PATTERN.match(url.rsplit("/", 1)[-1])
        if not m:
            return None
        try:
            return datetime.date(
                int(m["date"][:4]), int(m["date"][4:6]), int(m["date"][6:])
            )
        except ValueError:
            return None

    def get_all_products(self, date: datetime.date) -> list[Store]:
        """All stores for the date, for tests and __main__ blocks."""
        return list(self.iter_stores(date))


if __name__ == "__main__":
    logging.basicConfig(level=logging.DEBUG)
    crawler = DvorzakCrawler()
    stores = crawler.get_all_products(datetime.date.today())
    print(stores[0])
    print(stores[0].items[0])
