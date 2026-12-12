import datetime
import logging
import re
from io import BytesIO
from typing import Generator
from urllib.parse import unquote, urljoin, urlparse

from bs4 import BeautifulSoup
from lxml import etree  # type: ignore

from crawler.store.models import Product, Store

from .base import BaseCrawler, CrawlerBlocked

logger = logging.getLogger(__name__)


class LjekarnaRijekaCrawler(BaseCrawler):
    """
    Crawler for Ljekarna Rijeka (Rijeka pharmacy chain) prices (issue #440).

    The chain publishes one price list per pharmacy on the public
    price-list page https://ljekarna-rijeka.hr/cjenik/ (NN 132/2026). The
    page links the current goods list per branch as an XML file under
    /wp-content/cjenici/; only the published files are read, product pages
    are never scraped. The retailer is "Prodavaonica ZU Ljekarna Rijeka"
    (the chain's own name in the file names); the census holds the
    headquarters ("sjedište", Cambierieva bb), which is not a published
    feed, so the published branch set is P-2..P-7 — six branches, never a
    manufactured seventh (P-1 is absent as of 2026-12-12).

    One file schema is published, in PascalCase tags: Sifra, Naziv, Marka,
    JedinicaMjere, MaloprodajnaCijena, PosebanOblikProdaje,
    NazivPosebnogOblika, SidrenaCijena, Barkod, Dostupnost. "SidrenaCijena"
    is the NN 132/2026 base (anchor) price; the header states no reference
    date, so ANCHOR_PRICE_DATE stays None. "PosebanOblikProdaje" is the NN
    101/2026 sale flag (DA/NE shape) and "NazivPosebnogOblika" the NN
    101/2026 special-sale name, published only on sale rows; the chain
    publishes the flag NE and the name empty on every measured row, so the
    sale-price branch is armed but dormant. "Dostupnost" is the NN 101/2026
    availability flag (dostupno/nedostupno). No quantity, category or
    unit-price column is published, so those fields stay empty/None and the
    base unit_price = price fallback applies.

    The services lists ("Usluge", six <Usluga> elements measured 2026-12-12
    on the P-2 file) are not product lists and are skipped: the parser
    selects //Proizvod, which never matches the <Usluga> nodes.

    Barcode: "Barkod" is the full EAN when published. USE_CHAIN_ID_FOR_
    INVALID_GTIN is on: a barkod that is not a valid GTIN is replaced by the
    chain product ID, the same treatment the other pharmacy feeds get
    (#416). Rows with no barcode get the synthesized ljekarna_rijeka:<sifra>
    code (base contract).

    Branch identity comes from the file names, not the page layout and not
    the census count: every published file carries a stable "P-<n>" branch
    code. The store ID is the code's published form ("P-2" to "P-7") — the
    binding decision for #440 is to use these stable published identifiers.
    The census count (7 rows including the headquarters) alone cannot
    establish branch identity: the census holds the Rijeka headquarters
    ("sjedište", Cambierieva bb, no published branch) and an "M. Albahari
    7a" address that matches no published file, while the published set
    holds "T. Strižića 5" (Sušak, P-4) which the census rows do not cover.
    Published branches are reconciled against census addresses individually
    (issue #440 guide); the published set is authoritative.

    One index link is malformed (measured 2026-12-12 on the branch P-3 file):
    the chain put the percent-encoded file name in the HOST position of an
    http:// URL, leaving an empty path, so urljoin+urlparse yield a netloc
    that is the file name and no path. The file demonstrably lives under
    /wp-content/cjenici/ on the chain's own HTTPS host (verified HTTP 200,
    content-type application/xml), so that one link is recovered there —
    keeping the exact-host + HTTPS invariant (the Čakovec/Luna rule) — while
    every other link is accepted only when it resolves to EXACTLY
    ljekarna-rijeka.hr over HTTPS; a genuine foreign or subdomain link is
    skipped. Dropping the malformed link instead would silently lose branch
    P-3, so the recovery is armed and narrow: it fires only when the path is
    empty, the netloc ends in .xml, and the decoded netloc matches the
    published file-name shape.

    File names carry the publication date and time in their last two fields
    ("..._17.11.2026_0745.xml"). The requested date selects, per branch, the
    most recent publication on or before it; a branch whose only list
    postdates the wanted date contributes nothing (logged). When no branch
    published on the date, the index raises ValueError and the crawl is a
    normal empty gap — not blocked, and not a format break: the daily
    completeness gate reports the empty crawl (0 stores) as incomplete.

    A branch whose file cannot be downloaded or parsed marks the chain
    incomplete (blocked flag + CrawlerBlocked, the Čakovec rule); the stores
    yielded before it are kept.

    Politeness: robots.txt (verified 2026-12-12) disallows only
    wp-content/uploads/*, wp-admin/* and the add-to-cart query; the crawler
    requests only /cjenik/ and /wp-content/cjenici/*.xml, all allowed.
    REQUEST_DELAY is 1.0 s between requests (ticket: >= 1 s/request). The
    default httpx User-Agent is served HTTP 200 on both the index and the
    files (verified 2026-12-12), so no browser UA is needed.

    Coordinates and postcodes are not published by the chain, so the Store
    objects carry lat/lon None and an empty zipcode (issue #93: a coordinate
    is never invented). The verified branch addresses and coordinates are
    appended to enrichment/stores.csv separately.
    """

    CHAIN = "ljekarna_rijeka"
    BASE_URL = "https://ljekarna-rijeka.hr"
    INDEX_URL = f"{BASE_URL}/cjenik/"

    # Polite to the retailer: at least one second between requests.
    REQUEST_DELAY = 1.0

    # Pharmacy-internal identifiers in the barcode column are not GTINs;
    # export the chain product ID when there is no valid EAN (#416).
    USE_CHAIN_ID_FOR_INVALID_GTIN = True

    # No column states the date of the anchor price and the header states no
    # reference date, so no chain-wide default is set (the Farmacia
    # convention).
    ANCHOR_PRICE_DATE = None

    # The directory the chain publishes its price-list files under. Measured
    # 2026-12-12: every well-formed index link resolves under this path.
    FILE_DIR = "/wp-content/cjenici/"

    # The published file-name shape. The "P-<n>" code is the branch identity
    # (the binding decision for #440); the address segment before it carries
    # the street and city the chain publishes. The year-sequence field
    # ("2026-001") and the time field are matched but the date/time fields
    # drive the selection.
    FILE_PATTERN = re.compile(
        r"^Prodavaonica_ZU Ljekarna Rijeka \d+, (?P<address>.+?)_P-(?P<code>\d+)_"
        r"\d{4}-\d+_(?P<day>\d{2})\.(?P<month>\d{2})\.(?P<year>\d{4})_"
        r"(?P<time>\d{4})\.xml$"
    )

    PRICE_MAP = {
        "price": ("MaloprodajnaCijena", False),
        # Not published by the chain; fix_product_data copies the price into
        # it (the HGSpot convention).
        "unit_price": ("", False),
        # NN 132/2026 anchor (reference) price. The header states no
        # reference date, so ANCHOR_PRICE_DATE stays None.
        "anchor_price": ("SidrenaCijena", False),
    }

    FIELD_MAP = {
        "product": ("Naziv", True),
        "product_id": ("Sifra", True),
        "brand": ("Marka", False),
        "quantity": ("", False),  # not published
        "unit": ("JedinicaMjere", False),
        "barcode": ("Barkod", False),
        "category": ("", False),  # not published
        # NN 101/2026 special-sale name; present only on sale rows, so it is
        # kept out of the column-presence lists (a per-file warning would be
        # noise on a file whose first article is not on sale).
        "special_sale_type": ("NazivPosebnogOblika", False),
    }

    BOOL_MAP = {
        # NN 101/2026 availability (dostupno/nedostupno).
        "available": ("Dostupnost", False),
        # NN 101/2026 sale flag (DA/NE); published NE on every measured row.
        "on_special": ("PosebanOblikProdaje", False),
    }

    REQUIRED_COLUMNS = [
        "Naziv",
        "Sifra",
        "MaloprodajnaCijena",
        "SidrenaCijena",
        "Barkod",
    ]

    # Not required by NN 101/2026 on every branch, so a missing one is a
    # warning, not an abandoned file. NazivPosebnogOblika stays out: it is
    # present only on sale rows.
    OPTIONAL_COLUMNS = [
        "Marka",
        "JedinicaMjere",
        "PosebanOblikProdaje",
        "Dostupnost",
    ]

    def get_index(self, date: datetime.date) -> list[tuple[str, Store, datetime.date]]:
        """
        Download the index page and return the (URL, store, published date)
        triples selected for the date.

        Raises:
            ValueError: If no fixed-pharmacy price list is listed, or none
                was published on the date.
        """
        content = self.fetch_text(self.INDEX_URL)
        return self.get_index_page(content, date)

    def get_index_page(
        self, html: str, date: datetime.date
    ) -> list[tuple[str, Store, datetime.date]]:
        """
        Return (download URL, store, published date) triples for every
        branch that published on or before the date.

        Store identity is the stable "P-<n>" branch code in the file name
        (the binding decision for #440), not the page layout and not the
        census count. Only links resolving to EXACTLY ljekarna-rijeka.hr
        over HTTPS are accepted (the Čakovec rule); the single malformed
        link that carries a file name in the host position is recovered
        under /wp-content/cjenici/ (see the class docstring). Per branch,
        the most recent publication on or before the requested date is
        selected; the latest time wins within the date.

        Raises:
            ValueError: If no branch file on the page was published on or
                before the date (an empty day, or a page whose links are no
                longer recognized).
        """
        soup = BeautifulSoup(html, "html.parser")

        # branch code -> list of (published date, time, URL, store)
        per_branch: dict[str, list[tuple[datetime.date, int, str, Store]]] = {}

        for link in soup.select("a[href]"):
            href = str(link["href"])
            url = self._resolve_link(href)
            if url is None:
                continue

            file_name = unquote(urlparse(url).path.rsplit("/", 1)[-1])
            m = self.FILE_PATTERN.match(file_name)
            if m is None:
                # Not a recognized price-list file name.
                logger.debug(f"Skipping link with unrecognized file name: {href}")
                continue

            published = self._published_date(m)
            if published is None:
                logger.warning(
                    f"Ignoring {file_name!r}: matched digits are not a real date"
                )
                continue

            code = m.group("code")
            store = self._store_from_match(m)
            per_branch.setdefault(code, []).append(
                (published, int(m.group("time")), url, store)
            )

        entries: list[tuple[str, Store, datetime.date]] = []
        missing: list[str] = []
        for code in sorted(per_branch):
            files = per_branch[code]
            on_date = [f for f in files if f[0] <= date]
            if not on_date:
                # The branch did not publish on or before the requested
                # date; a partial day is crawled with what exists, and the
                # daily completeness gate reports the shortfall.
                missing.append(code)
                continue
            # Several publications can exist for one date; the latest wins.
            published, _time, url, store = max(on_date, key=lambda f: (f[0], f[1]))
            entries.append((url, store, published))

        if missing:
            logger.warning(
                f"Branch(es) {', '.join('P-' + c for c in missing)} published "
                f"no list on or before {date:%Y-%m-%d}; skipped"
            )

        if not entries:
            raise ValueError(f"No {self.CHAIN} price list for {date:%Y-%m-%d}")

        logger.info(f"Found {len(entries)} Ljekarna Rijeka price list(s)")
        return entries

    def _resolve_link(self, href: str) -> str | None:
        """
        Resolve an index href to a download URL, or None to skip it.

        A link is accepted when it resolves to EXACTLY ljekarna-rijeka.hr
        over HTTPS (the Čakovec/Luna rule). The one malformed link that
        carries the percent-encoded file name in the host position (empty
        path) is recovered under FILE_DIR on the chain's own HTTPS host; the
        recovered URL is on the exact host over HTTPS by construction, so the
        invariant holds. A genuine foreign or subdomain link is skipped.
        """
        resolved = urljoin(self.INDEX_URL, href)
        parsed = urlparse(resolved)
        host = (parsed.hostname or "").lower()
        domain = urlparse(self.BASE_URL).hostname or ""

        if parsed.scheme == "https" and host == domain:
            return resolved

        # Malformed-link recovery (measured 2026-12-12 on branch P-3): the
        # chain put the file name in the host position, leaving an empty
        # path. Recover it only when the netloc decodes to a recognized
        # price-list file name; the recovered URL stays on the exact host
        # over HTTPS.
        if parsed.path == "" and parsed.netloc.lower().endswith(".xml"):
            file_name = unquote(parsed.netloc)
            if self.FILE_PATTERN.match(file_name):
                recovered = f"{self.BASE_URL}{self.FILE_DIR}{parsed.netloc}"
                logger.info(f"Recovered malformed index link to {recovered}")
                return recovered
            logger.debug(f"Skipping malformed link with unrecognized file name: {href}")
            return None

        logger.debug(f"Skipping index link not on https://{domain} exactly: {href}")
        return None

    def _published_date(self, m: re.Match) -> datetime.date | None:
        """The publication date in a file name's date position, or None."""
        try:
            return datetime.date(
                int(m.group("year")), int(m.group("month")), int(m.group("day"))
            )
        except ValueError:
            # The matched digits must also be a real calendar date (the
            # Farmacia rule): an unrelated digit run cannot select a file.
            return None

    def _store_from_match(self, m: re.Match) -> Store:
        """
        Build the store for a branch code from the published file name.

        The store ID is the branch code as published ("P-2"), the stable
        identifier the chain's file names carry (the binding decision for
        #440). The address segment is "<street> <number>, <city>"; the
        street and city are published in the file name, so they are used,
        but the postcode and the coordinate are not published and stay
        empty/None (issue #93: never invented).
        """
        address = m.group("address").strip()
        street_address = ""
        city = ""
        if "," in address:
            street_address, city = (part.strip() for part in address.rsplit(",", 1))
        else:
            street_address = address

        code = m.group("code")
        store_id = f"P-{code}"
        name = (
            f"Ljekarna Rijeka {street_address}"
            if street_address
            else f"Ljekarna Rijeka {store_id}"
        )
        return Store(
            chain=self.CHAIN,
            store_id=store_id,
            name=name,
            store_type="pharmacy",
            city=city,
            street_address=street_address,
            zipcode="",
        )

    def iter_stores(self, date: datetime.date) -> Generator[Store, None, None]:
        """
        Yield the chain's stores for the date, each one when it is complete.

        A day the chain published nothing is a normal gap: no stores are
        yielded and the chain is not marked blocked — the daily
        completeness gate reports the empty crawl. A branch whose file
        cannot be downloaded or parsed marks the chain incomplete (blocked
        flag + CrawlerBlocked, the Čakovec rule); the stores yielded before
        it are kept.

        Raises:
            CrawlerBlocked: Upstream is refusing our requests, or a branch
                file failed to download or to parse (chain incomplete).
        """
        # The blocked flag describes the current run: reset it so a second
        # call on the same instance is not refused by the previous run's
        # block (the base refuses requests once blocked).
        self.blocked = False
        try:
            entries = self.get_index(date)
        except CrawlerBlocked:
            # A blocked index is an upstream refusal, not an empty crawl:
            # re-raise so crawl_chain marks the chain incomplete.
            raise
        except ValueError as e:
            # No file on the date is a normal gap, not a format break:
            # logging it and yielding nothing keeps the run clean; the
            # daily completeness gate reports the shortfall (0 stores).
            logger.warning(f"No Ljekarna Rijeka price list: {e}")
            return

        for url, store, published in entries:
            try:
                # UTF-8 with a BOM today; utf-8-sig also reads a file
                # without one. The raw bytes keep the BOM for lxml, which
                # handles it.
                content = self.fetch_xml(url)
            except CrawlerBlocked:
                raise
            except Exception as e:
                # A branch download error is not a silent gap (the Čakovec
                # rule): the run is incomplete instead.
                logger.error(f"Failed to download {url}: {e}", exc_info=True)
                self.blocked = True
                raise CrawlerBlocked(
                    f"{self.CHAIN}: {url} failed to download; chain incomplete"
                ) from e

            # A malformed file is not a per-branch gap (the Čakovec rule):
            # the run is incomplete instead.
            try:
                store.items = self.parse_xml_content(content)
            except Exception as e:
                logger.error(f"Failed to parse {url}: {e}", exc_info=True)
                self.blocked = True
                raise CrawlerBlocked(
                    f"{self.CHAIN}: {url} failed to parse; chain incomplete"
                ) from e

            # Per-price provenance (issue #581): the file the prices came
            # from, and its publication date.
            file_name = unquote(urlparse(url).path.rsplit("/", 1)[-1])
            for item in store.items:
                item.source_file = file_name
                item.source_url = url
                item.published_date = published

            logger.info(f"Ljekarna Rijeka {store.name}: {len(store.items)} products")
            yield store

    def get_all_products(self, date: datetime.date) -> list[Store]:
        """All stores for the date, for tests and __main__ blocks."""
        return list(self.iter_stores(date))

    def fetch_xml(self, url: str) -> bytes:
        """Download an XML file and return its raw bytes."""
        buffer = BytesIO()
        self.fetch_binary(url, buffer)
        return buffer.getvalue()

    def parse_xml_content(self, content: bytes) -> list[Product]:
        """
        Parse one XML goods list into products.

        Every <Proizvod> element is one product; the <Usluga> service nodes
        are not selected. A row that fails to parse is logged and skipped, a
        file missing a required tag is abandoned.

        Raises:
            ValueError: If a required tag is missing.
        """
        root = etree.fromstring(content)
        elements = root.xpath("//Proizvod")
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
        on_special = data.pop("on_special", None)
        data = super().fix_product_data(data)

        # One price column plus a DA/NE flag: on sale rows the published
        # price is the sale price, and the regular price is not published.
        # Storing the price as both regular and special keeps sale rows in
        # the neutral NO_DISCOUNT state unless a reference contradicts the
        # claim (issue #37); the fake-sale check (#507) reads the flag.
        # The chain publishes the flag NE on every measured row, so this
        # branch is armed but dormant.
        if on_special and data.get("special_price") is None:
            data["special_price"] = data["price"]

        return data


if __name__ == "__main__":
    logging.basicConfig(level=logging.DEBUG)
    crawler = LjekarnaRijekaCrawler()
    try:
        stores = crawler.get_all_products(datetime.date.today())
    except CrawlerBlocked as e:
        # Every branch download can fail (site down, renamed file); the
        # run is then incomplete.
        print(f"Chain incomplete: {e}")
    else:
        if not stores:
            # A day the chain published nothing is a normal gap.
            print("No products: the chain published no price list for today.")
        else:
            print(stores[0])
            if stores[0].items:
                print(stores[0].items[0])
