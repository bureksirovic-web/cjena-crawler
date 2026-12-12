import datetime
import logging
import re
from decimal import Decimal, InvalidOperation
from typing import Generator, Optional
from urllib.parse import urljoin, urlparse

from bs4 import BeautifulSoup

from crawler.store.models import Store

from .base import BaseCrawler, CrawlerBlocked

logger = logging.getLogger(__name__)


class VzzCrawler(BaseCrawler):
    """
    Crawler for Ljekarna Varaždinske županije (Varaždin county pharmacy
    chain) prices.

    The chain publishes its price lists on the public page
    https://cjenik.ljekarna-vzz.hr/ (NN 132/2026). The page lists, per
    publication date, one file per branch, each under
    ``/cjenici/<date>/<OIB>_<PLACE>_<STREET>-<HOUSE>-<ZIP>-<CITY>_<BRANCH
    CODE>_<ROBA|USLUGA>_...``; the archive is paginated ("Stranica X od Y",
    12 pages as of the 2026-12-12 capture). Only the published ROBA files
    are read; product pages are never scraped.

    The page is a rolling archive: the requested date's files are selected
    from the date section whose heading id is ``d-<date>``. A date that no
    page carries is a format break and marks the chain incomplete
    (blocked flag + CrawlerBlocked), the Čakovec rule. The index is walked
    page by page (the "Starije" link) and the date's section is merged
    across EVERY page carrying it — a date section can straddle a page
    boundary (measured 2026-12-12: 2026-12-09 splits 6 links on page 1 and
    14 on page 2), and stopping at the first page carrying the date would
    silently omit the branches on later pages. The walk stops at the first
    page that no longer carries the date, revisits nothing, and is capped
    at MAX_INDEX_PAGES; a capped walk that ends with the date section
    still present fails closed (blocked flag + CrawlerBlocked) rather
    than returning a partial list.

    Two owners publish under the same chain (measured on the 2026-12-12
    capture): OIB 43158005754 for 19 branches and OIB 770677061 for the
    Trnovec Bartolovečki branch. The branch code (e.g. ``008``) is the
    store identity and is kept as the published string, leading zeros
    included; the OIB is not part of the identity.

    The services lists carry ``_USLUGA_`` in the file name (2 per full day
    as of the capture) and are not product lists; they are skipped. The
    date section heading counts every file of the day ("Datoteka: 22" for
    2026-12-11: 20 ROBA + 2 USLUGA), so the ROBA count per day is the
    section count minus the USLUGA files.

    The CSV is UTF-8 without BOM, CRLF, ";" delimited, dot decimal prices,
    and has the same ERP shape as Ljekarna Čakovec and Ljekarne Srce:
    naziv, sifra, marka, neto_kolicina, jedinica_mjere,
    maloprodajna_cijena, poseban_oblik_prodaje, cijena_za_jedinicu_mjere,
    barkod, ean_barkod, bazna_cijena. "bazna_cijena" is the NN 132/2026
    base (anchor) price; the header states no reference date, so
    ANCHOR_PRICE_DATE stays None. "poseban_oblik_prodaje" is the NN
    101/2026 sale flag — note the chain spells it "poseban", as Čakovec
    and Istarske do, not Srce's "posebni"; the chain publishes it empty on
    every measured row, so the flag column is optional and the sale-price
    branch is armed but dormant. No availability column is published, so
    #509 has nothing to read yet.

    "barkod" and "ean_barkod" carry the same value wherever both are
    present (measured on the 2026-12-11 Bednja excerpt), and both are
    empty together on rows the chain has no EAN for; those rows get the
    synthesized chain code (base contract, USE_CHAIN_ID_FOR_INVALID_GTIN).
    "barkod" is the primary barcode column, "ean_barkod" the alternative
    spelling used if the chain ever drops "barkod".

    "marka", "neto_kolicina" and "cijena_za_jedinicu_mjere" are published
    empty on every measured row; the base unit_price = price fallback
    applies. Rows with a missing, malformed or zero price are rejected in
    keep_row (logged), so no product is ever emitted without a valid
    positive price. A branch whose file cannot be downloaded or parsed
    marks the chain incomplete (blocked flag + CrawlerBlocked); the stores
    yielded before it are kept.

    Store identity comes from the file name, which carries the branch
    address (place, street, postal code, city) as ASCII-folded slugs
    (SVETE-MARIJE, TRNOVEC-BARTOLOVECKI): they are published as-is,
    diacritics never invented. The chain publishes no coordinates, so lat
    and lon stay None; the census reconciliation (17 pharmacies vs the 20
    published branches) is a later concern, no coordinate is invented here.

    Politeness: robots.txt (verified 2026-12-12) disallows only /admin;
    the crawler requests only the index and /cjenici/*.CSV, all allowed.
    REQUEST_DELAY is 1.0 s between requests (ticket: >= 1 s/request). The
    default httpx User-Agent is served HTTP 200 on the index and the files
    (verified 2026-12-12), so no browser UA is needed. Only links
    resolving to exactly cjenik.ljekarna-vzz.hr over HTTPS, under
    /cjenici/<date>/ and with a .csv extension (case-insensitive), are
    accepted; off-host and path-traversal links are skipped.
    """

    CHAIN = "vzz"
    BASE_URL = "https://cjenik.ljekarna-vzz.hr"
    INDEX_URL = BASE_URL

    # Polite to the retailer: at least one second between requests.
    REQUEST_DELAY = 1.0

    # Pharmacy-internal identifiers in the barcode column are not GTINs;
    # export the chain product ID when there is no valid EAN (#416 rule,
    # as Ljekarne Zagrebačke županije).
    USE_CHAIN_ID_FOR_INVALID_GTIN = True

    # The services lists carry "_USLUGA_" in the file name (measured
    # 2026-12-12); they are not product lists.
    USLUGA_MARKER = "_USLUGA_"

    # Backstop on the pagination walk: the archive carried 12 pages on
    # 2026-12-12; a chain that keeps minting pages without the date would
    # otherwise walk forever.
    MAX_INDEX_PAGES = 50

    # The file name carries the branch identity: OIB, place, street,
    # postal code, city, branch code, list type (ROBA/USLUGA), part
    # number, generation date and time, validity range. Measured on the
    # 2026-12-11/09/08/07 captures; the validity tail contains an
    # underscore and is absorbed by the trailing wildcard.
    FILENAME_PATTERN = re.compile(
        r"^(?P<oib>\d+)_(?P<place>[^_]+)_(?P<street>.+)"
        r"-(?P<zipcode>\d{5})-(?P<city>[^_]+)"
        r"_(?P<store_id>\d+)_(?P<kind>ROBA|USLUGA)_.+",
        re.IGNORECASE,
    )

    # The CSV column maps follow Ljekarna Čakovec (cakovec.py): the NN
    # 132/2026 ERP shape. The maps are presence-based.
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
        "barcode": (["barkod", "ean_barkod"], False),
        "category": ("", False),
    }
    # NN 101/2026 flags. "poseban_oblik_prodaje" is the sale flag; the
    # chain spells it "poseban", as Čakovec and Istarske do (note: Srce
    # and Ljekarne SMZ spell it "posebni", and Čakovec "posebni"). No
    # availability column is published (#509 has nothing to read yet).
    BOOL_MAP = {
        "on_special": ("poseban_oblik_prodaje", False),
    }
    # NN 132/2026 requires the base (anchor) price. Requiring the column
    # means a file that drops it is a schema break and marks the crawl
    # incomplete, like Čakovec's; the value stays row-optional (measured:
    # the chain publishes it empty on some rows).
    REQUIRED_COLUMNS = [
        "naziv",
        "sifra",
        "maloprodajna_cijena",
        "bazna_cijena",
        ["barkod", "ean_barkod"],
    ]
    OPTIONAL_COLUMNS = [
        "marka",
        "neto_kolicina",
        "jedinica_mjere",
        "poseban_oblik_prodaje",
        "ean_barkod",
    ]
    # The header states no reference date for bazna_cijena, so the anchor
    # price carries no date (same as Čakovec).
    ANCHOR_PRICE_DATE: Optional[str] = None

    def get_index(self, date: datetime.date) -> list[str]:
        """
        Walk the paginated index and return the download URLs of the
        date's files, merged across EVERY page carrying the date.

        The archive is newest-first and paginated ("Stranica X od Y");
        the walk follows the "Starije" (older) link. A date section can
        straddle a page boundary (measured 2026-12-12: 2026-12-09 splits
        6 links on page 1 and 14 on page 2), so the walk collects the
        section from each page that carries the date and stops at the
        first page that no longer does. A date on no page at all — or an
        index whose links are no longer recognized — is a format break:
        the blocked flag is set and CrawlerBlocked raised (the Čakovec
        rule), never a silent empty day. A capped walk (MAX_INDEX_PAGES
        exhausted) while the date section is still present on the last
        fetched page is the same fail-closed case: the collected list is
        partial, so CrawlerBlocked is raised instead of returning it.

        Raises:
            CrawlerBlocked: If the date's files are on no page of the
                archive, the index refuses us, or the page cap was
                exhausted while the date section was still present.
        """
        collected: list[str] = []
        seen: set[str] = set()
        visited: list[str] = []
        url: Optional[str] = self.INDEX_URL
        last_content: Optional[str] = None
        while (
            url is not None
            and url not in visited
            and len(visited) < self.MAX_INDEX_PAGES
        ):
            visited.append(url)
            content = self.fetch_text(url, encodings=["utf-8"])
            last_content = content
            if not self._carries_date(content, date):
                if collected:
                    # The date's section ended on an earlier page.
                    break
                # Not on this page yet: follow the archive to older pages.
                url = self._next_page_url(content)
                continue
            try:
                page_urls = self.parse_index(content, date)
            except ValueError:
                # The heading is present but this page's section carries
                # no recognized ROBA file; the section may continue on
                # the next page, so keep the walk going.
                page_urls = []
            for page_url in page_urls:
                if page_url not in seen:
                    seen.add(page_url)
                    collected.append(page_url)
            url = self._next_page_url(content)
        # Fail closed on a capped walk: if the cap (or a revisit guard)
        # was exhausted while the date section was STILL present on the
        # last fetched page, the collected list is partial — the archive
        # continues past what we walked. A silently partial day is the
        # format-break case, never a normal gap (Čakovec rule).
        if (
            last_content is not None
            and len(visited) >= self.MAX_INDEX_PAGES
            and self._carries_date(last_content, date)
        ):
            self.blocked = True
            raise CrawlerBlocked(
                f"vzz: the page cap ({self.MAX_INDEX_PAGES}) was exhausted "
                f"while {date} was still present on the last fetched page "
                f"({visited[-1]}); the date section may continue on older "
                f"pages, so the collected list is partial"
            )
        if not collected:
            self.blocked = True
            raise CrawlerBlocked(
                f"vzz: no price list published for {date} on any of the "
                f"{len(visited)} index page(s) walked"
            )
        return collected

    def _carries_date(self, html: str, date: datetime.date) -> bool:
        """
        Return True when the index page carries the date's section
        heading (``h3#d-<date>``), even if the section's files are not
        recognized ROBA links.
        """
        soup = BeautifulSoup(html, "html.parser")
        return soup.select_one(f"h3#d-{date.isoformat()}") is not None

    def parse_index(self, html: str, date: datetime.date) -> list[str]:
        """
        Return the download URLs of the date's ROBA files on one index
        page, in published order, deduplicated.

        The date section is the one whose heading id is ``d-<date>``; its
        links run until the next date heading. Only links resolving to
        exactly the chain host over HTTPS, under ``/cjenici/<date>/``
        (no traversal) and with a case-insensitive ``.csv`` extension are
        accepted; USLUGA services lists, off-host links and duplicates
        are skipped.

        Raises:
            ValueError: If the page carries no date section or no valid
                ROBA file for the date (a format break, not a normal
                gap; the caller decides whether to walk further).
        """
        soup = BeautifulSoup(html, "html.parser")
        host = (urlparse(self.BASE_URL).hostname or "").lower()

        heading = soup.select_one(f"h3#d-{date.isoformat()}")
        if heading is None:
            raise ValueError(f"No price list found for {date} on this index page")

        urls: list[str] = []
        seen: set[str] = set()
        # h3 and a in document order: skip everything up to and including
        # the date heading, then collect its links until the next date
        # heading ends the section.
        inside = False
        for element in soup.select("h3[id^='d-'], a[href]"):
            if element is heading:
                inside = True
                continue
            if not inside:
                continue
            if element.name == "h3":
                # The next date heading ends the section.
                break
            href = str(element["href"])
            resolved = urljoin(self.INDEX_URL, href)
            parsed = urlparse(resolved)
            if parsed.scheme != "https" or (parsed.hostname or "").lower() != host:
                logger.debug(
                    f"Skipping index link not on https://{host} exactly: {href}"
                )
                continue
            path = parsed.path
            # The file must sit in the requested date's directory; the
            # raw href may carry a traversal that urljoin already folded
            # away, so the resolved path is checked too.
            if ".." in path.split("/") or not path.startswith(
                f"/cjenici/{date.isoformat()}/"
            ):
                logger.debug(f"Skipping index link outside /cjenici/{date}: {href}")
                continue
            file_name = path.rsplit("/", 1)[-1]
            if not file_name.lower().endswith(".csv"):
                logger.debug(f"Skipping non-CSV index link: {href}")
                continue
            if self.USLUGA_MARKER.lower() in file_name.lower():
                # A services list, not a product list. The date directory
                # plus the USLUGA exclusion select the ROBA files only
                # (the binding decision for #431); no other list type is
                # published under the date directories (measured 2026-12-12).
                logger.debug(f"Skipping services list: {file_name}")
                continue
            if resolved in seen:
                # The same file linked twice on the page (measured shape
                # of a mis-captured archive): one download, one store.
                logger.debug(f"Skipping duplicate index link: {href}")
                continue
            seen.add(resolved)
            urls.append(resolved)

        if not urls:
            raise ValueError(
                f"No price list found for {date}: the date section "
                f"carries no recognized ROBA file"
            )
        return urls

    def _next_page_url(self, html: str) -> Optional[str]:
        """
        Return the URL of the next (older) archive page, or None when the
        page carries no next link or it leaves the chain host.

        The pagination nav is ``nav[aria-label="Stranice"]``; its "Starije"
        (older) link is the next page (measured on the 2026-12-12
        capture).
        """
        soup = BeautifulSoup(html, "html.parser")
        nav = soup.select_one('nav[aria-label="Stranice"]')
        if nav is None:
            return None
        host = (urlparse(self.BASE_URL).hostname or "").lower()
        for link in nav.select("a[href]"):
            if "Starije" not in link.get_text():
                continue
            resolved = urljoin(self.INDEX_URL, str(link["href"]))
            parsed = urlparse(resolved)
            if parsed.scheme != "https" or (parsed.hostname or "").lower() != host:
                logger.debug(f"Next-page link leaves https://{host}: {resolved}")
                return None
            return resolved
        return None

    def parse_store_from_filename(self, url: str) -> Optional[Store]:
        """
        Build the Store from a published file URL; None if the name does
        not match the published shape or is not a ROBA price list.

        The file name carries the branch identity: the branch code
        (``008``) is kept as the published string, leading zeros included
        (binding decision for #431); the address slugs are published
        ASCII-folded and kept as-is (diacritics never invented). The two
        OIBs measured on the archive (43158005754, 770677061) are the
        same chain; the OIB is not part of the identity.
        """
        path = urlparse(url).path
        file_name = path.rsplit("/", 1)[-1]
        m = self.FILENAME_PATTERN.match(file_name)
        if m is None:
            logger.warning(f"Cannot parse store from file name: {file_name!r}")
            return None
        if m.group("kind").upper() != "ROBA":
            # A services list carries no product prices.
            logger.debug(f"Not a price list (kind={m.group('kind')}): {file_name}")
            return None
        city = m.group("city")
        return Store(
            chain=self.CHAIN,
            store_id=m.group("store_id"),
            name=f"Ljekarna Varaždinske županije {city.title()}",
            store_type="pharmacy",
            city=city,
            street_address=m.group("street"),
            zipcode=m.group("zipcode"),
            # The chain publishes no coordinates; none are invented.
            lat=None,
            lon=None,
        )

    def keep_row(self, row: dict[str, str]) -> bool:
        """
        Filter out rows with no price or a nonpositive price.

        A missing or malformed price means the row is not a priced product
        (logged); a price of 0 is not for sale (the chain publishes such
        rows without a price, like Ljekarne Srce and Čakovec). Measured
        on the 2026-12-11 Bednja excerpt: no row is dropped today.
        """
        price = row.get("maloprodajna_cijena")
        if price is None or not price.strip():
            logger.warning("Dropping a row with no price")
            return False
        try:
            if Decimal(price) <= 0:
                logger.debug("Dropping a not-for-sale row (price 0)")
                return False
        except InvalidOperation:
            logger.warning(f"Dropping a row with an unparsable price: {price!r}")
            return False
        return True

    def fix_product_data(self, data: dict) -> dict:
        """Normalize a product row after parse_csv (shared base logic).

        The chain publishes the sale flag in ``poseban_oblik_prodaje``
        (BOOL_MAP); when it is on and no sale price is published, the
        regular price is the sale price (the base contract, as Čakovec
        and Istarske). The chain publishes the flag empty so far, so this
        branch is armed but dormant. No availability column exists, so
        ``available`` stays None (#509 has nothing to read yet).
        """
        on_special = data.pop("on_special", None)
        data = super().fix_product_data(data)
        if on_special and data.get("special_price") is None:
            data["special_price"] = data["price"]
        return data

    def iter_stores(self, date: datetime.date) -> Generator[Store, None, None]:
        """Yield Stores with products, one per published branch file.

        The date's files are selected from the paginated index (get_index);
        each is downloaded, parsed, and attached to the Store built from
        its file name. A download or parse failure marks the chain
        incomplete (blocked flag + CrawlerBlocked, the Čakovec rule); the
        stores yielded before it are kept.
        """
        urls = self.get_index(date)
        logger.info(f"Found {len(urls)} Ljekarna Varaždinske županije price list(s)")

        for url in urls:
            try:
                text = self.fetch_text(url, encodings=["utf-8-sig"])
            except CrawlerBlocked:
                # Upstream is refusing us as a policy: let it through, the
                # crawl_chain runner stops the chain on it.
                raise
            except Exception as e:
                self.blocked = True
                raise CrawlerBlocked(f"vzz: branch file download failed: {url}") from e

            try:
                store = self.parse_store_from_filename(url)
                if store is None:
                    # A ROBA link whose name no longer matches the
                    # published shape is a format break, not a skip: the
                    # branch's prices would vanish silently.
                    raise ValueError(f"unrecognized file name: {url}")
                store.items = self.parse_csv(text, delimiter=";")
                # The file sits in the requested date's directory and the
                # index groups it under that date's heading: the date is
                # the chain's own publication date, not a guess.
                for product in store.items:
                    product.published_date = date
            except Exception as e:
                self.blocked = True
                raise CrawlerBlocked(
                    f"vzz: branch file could not be parsed: {url}"
                ) from e

            logger.info(f"{store.name}: {len(store.items)} products")
            yield store


if __name__ == "__main__":
    import logging

    logging.basicConfig(level=logging.DEBUG)
    crawler = VzzCrawler()
    try:
        stores = crawler.get_all_products(datetime.date.today())
    except CrawlerBlocked as e:
        # The index walk or a branch download can fail (site down, WAF,
        # renamed file, no date section); the run is then incomplete.
        # Report that instead of crashing on stores[0] or claiming
        # success (the Čakovec rule).
        print(f"Chain incomplete: {e}")
    else:
        if not stores:
            # Defensive: no stores without a blocked run.
            print(
                "No products: no Ljekarna Varaždinske županije branch file could be downloaded."
            )
        else:
            print(stores[0])
            if stores[0].items:
                print(stores[0].items[0])
