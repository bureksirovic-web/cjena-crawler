import datetime
import logging
import re
from urllib.parse import urljoin, urlsplit
from urllib.robotparser import RobotFileParser

from bs4 import BeautifulSoup, Tag

from crawler.store.models import Product, Store

from .base import BaseCrawler, CrawlerBlocked

logger = logging.getLogger(__name__)


class ZadarCrawler(BaseCrawler):
    """
    Crawler for Ljekarna Zadar (Zadar-area pharmacy chain) prices.

    Ljekarna Zadar publish machine-readable price lists on the public page
    https://ljekarna-zadar.hr/cjenik/ ("Cjenik se objavljuje za svaku
    ljekarnu posebno"; NN 132/2026). The page carries one table
    (``table.lj-cjenik-tablica``) with one row per branch: the branch name,
    its address, the published item count ("Stavaka"), the publication date
    ("Objavljeno") and download links — an XML feed and a CSV feed per
    branch, ``/cjenik/feed/proizvodi-<code>-latest.csv``. Only the CSV
    feeds are read; no product pages are scraped. The feeds are "latest":
    the chain republishes a branch's list at every price change, so the
    requested date selects nothing — the page's own "Objavljeno" date is
    the publication provenance recorded on every product.

    The census of 2026-12-11 (issue #433) recorded ten pharmacy rows for
    the chain (HZZO 2023 + OSM) in Zadar and Preko; the page publishes
    nine branches as of the 2026-12-12 capture (seven fixed pharmacies in
    Zadar and Preko plus the two "Brodska ljekarna" mobile-pharmacy lists,
    which the chain publishes as separate feeds at the Centar address).
    All nine are crawled: whatever the page publishes is the chain's own
    price data.

    The CSV is the ERP shape shared with the other pharmacy chains, with
    the "_robe"-suffixed product columns and comma decimal prices
    (measured byte for byte on the 2026-12-12 capture of the Ljekarna
    Varoš file, 200,499 bytes, 2,801 data rows — matching the page's
    published "2.801" Stavaka count)::

        naziv_robe;sifra_robe;marka_robe;neto_kolicina;jedinica_mjere;
        maloprodajna_cijena;posebni_oblik_prodaje;cijena_za_jedinicu_mjere;
        barkod;ean_barkod;bazna_cijena

    UTF-8 without BOM, LF line endings, ";" delimited, quoted names.

    Barcode: on the measured file the ``barkod`` column carries
    pharmacy-internal codes (never a valid GTIN: "1578681", "UZT26C"),
    while ``ean_barkod`` carries the real EANs, and the two columns never
    occur together on a row. The guide (#445) preference is applied in
    parse_csv_row (the Istarske/Skupnjak pattern): a populated
    ``ean_barkod`` wins, else ``barkod``. ``sifra_robe`` is a
    pharmacy-internal code (C0xxxxx), so USE_CHAIN_ID_FOR_INVALID_GTIN
    exports it whenever the barcode column holds no valid GTIN; rows with
    no barcode get the synthesized zadar:<sifra> code (base contract).

    "bazna_cijena" is the NN 132/2026 anchor price, published on every
    measured row. The page states two anchor dates by product type
    (2025-05-02 for cosmetics, cleaning and toiletry articles; 2026-09-10
    for other goods), but the rows do not say which type they are, so
    ANCHOR_PRICE_DATE stays None rather than guessed.
    "posebni_oblik_prodaje" is the NN 101/2026 sale flag (DA/NE shape;
    "NE" on every measured row), so the sale-price branch is armed but
    dormant. No availability column is published, so #509 has nothing to
    read yet.

    Rows with a price of 0 or below are not for sale and are skipped; a
    missing or malformed price is rejected in keep_row (logged), so no
    product is ever emitted without a valid price. A file missing a
    required column — the price header among them — is abandoned
    (ValueError from check_columns), never parsed as one column.

    Store identity comes from the index page: each branch row is a store,
    its feed file name the store ID (the branch code, leading zeros
    preserved, e.g. "051"), the row's name the branch name (falling back
    to the chain name plus the branch code when the page carries none).
    The row's address ("Borelli 1, Zadar") supplies street and city. The
    page publishes no postcode and no coordinates, so zipcode stays empty
    and lat/lon stay None rather than guessed (#93); the census
    coordinates for the chain's rows belong to the deferred geocoding
    step (enrichment/stores.csv, the #464 pattern for the sibling
    pharmacy chains) and are not invented here.

    Politeness: robots.txt is fetched once and consulted before every
    request (the Istarske/Skupnjak pattern); REQUEST_DELAY = 1.0 s between
    requests to the host (ticket: at least one second).

    Fail-closed conventions (the Čakovec/Skupnjak rule): an index page
    with no price-list table, a row whose "Objavljeno" cell is missing or
    unparsable, or an index carrying no recognized CSV link marks the run
    incomplete (blocked flag + CrawlerBlocked) instead of crawling an
    empty chain. A branch row that offers no CSV link at all is a
    temporary gap (the chain may suspend a branch's list) and is skipped
    with a warning; a branch that fails to download or parse marks the
    chain incomplete. Stores yielded before a failure are kept by
    crawl_chain.
    """

    CHAIN = "zadar"
    BASE_URL = "https://ljekarna-zadar.hr"
    INDEX_URL = f"{BASE_URL}/cjenik/"

    # The chain is a small public file server; one request per second keeps
    # the crawl invisible to it (ticket #433: at least one second).
    REQUEST_DELAY = 1.0

    # "sifra_robe" is a pharmacy-internal code (C0xxxxx), not a GTIN; export
    # it when the barcode column holds no valid EAN (the #416 pattern).
    USE_CHAIN_ID_FOR_INVALID_GTIN = True

    PRICE_MAP = {
        # "maloprodajna_cijena" is the retail price; "bazna_cijena" is the
        # NN 132/2026 anchor price the chain publishes beside it.
        "price": ("maloprodajna_cijena", False),
        "unit_price": ("cijena_za_jedinicu_mjere", False),
        "anchor_price": ("bazna_cijena", False),
    }

    FIELD_MAP = {
        "product": ("naziv_robe", True),
        "product_id": ("sifra_robe", True),
        "brand": ("marka_robe", False),
        "quantity": ("neto_kolicina", False),
        "unit": ("jedinica_mjere", False),
        # The barcode columns: on the measured file the real EANs live in
        # "ean_barkod" and "barkod" carries internal codes; parse_csv_row
        # applies the preference (the Istarske/Skupnjak pattern).
        "barcode": (["barkod", "ean_barkod"], False),
        # The chain publishes no category (the Skupnjak/VZZ pattern).
        "category": ("", False),
    }

    BOOL_MAP = {
        # The chain spells the sale flag "posebni_oblik_prodaje" (like
        # Ljekarna Srce), not "poseban_oblik_prodaje".
        "on_special": ("posebni_oblik_prodaje", False),
    }

    # A file missing any of these is a breaking format change and is
    # abandoned, never parsed as one column. The barcode columns are
    # accepted under either spelling.
    REQUIRED_COLUMNS = [
        "naziv_robe",
        "sifra_robe",
        "maloprodajna_cijena",
        "bazna_cijena",
        ["barkod", "ean_barkod"],
    ]

    # Columns we expect but can process without, such as the ones dropped
    # by NN 101/2026. A missing one is logged as a warning and parsing
    # continues.
    OPTIONAL_COLUMNS = [
        "marka_robe",
        "neto_kolicina",
        "jedinica_mjere",
        "cijena_za_jedinicu_mjere",
        "posebni_oblik_prodaje",
    ]

    # The page states two anchor dates by product type (2025-05-02 for
    # cosmetics/cleaning/toiletry articles, 2026-09-10 for other goods)
    # but the rows do not say which type they are, so no single reference
    # date is published per row: left None rather than guessed.
    ANCHOR_PRICE_DATE = None

    def __init__(self):
        super().__init__()
        self._robots: RobotFileParser | None = None
        self._robots_loaded = False

    # The price-list table of the page; its rows are the branches.
    TABLE_SELECTOR = "table.lj-cjenik-tablica"

    # A branch feed file name: /cjenik/feed/proizvodi-<code>-latest.csv.
    # The code keeps its leading zeros as published ("011", "019", ...).
    CSV_LINK_PATH_PATTERN = re.compile(
        r"^/cjenik/feed/proizvodi-(\d+)-latest\.csv$", re.IGNORECASE
    )

    def _csv_link(self, href: str) -> str | None:
        """
        One download link of a branch row, validated.

        Only https links on exactly ljekarna-zadar.hr whose path matches
        the feed pattern are accepted; a foreign host, plain HTTP, a
        traversal or a non-feed path is rejected, so a compromised or
        repointed link cannot make the crawler fetch unrelated files.
        Relative hrefs (as published) are resolved against the index URL.

        Args:
            href: The href attribute of a link in the branch row

        Returns:
            The absolute URL, or None when the link is not a branch feed
        """
        url = urljoin(self.INDEX_URL, href)
        parts = urlsplit(url)
        if parts.scheme != "https" or parts.netloc.lower() != "ljekarna-zadar.hr":
            return None
        if not self.CSV_LINK_PATH_PATTERN.match(parts.path):
            return None
        return url

    def get_index_page(
        self, html_content: str, date: datetime.date
    ) -> list[tuple[str, Store, datetime.date]]:
        """
        Parse the cjenik index page into (url, store, published) entries.

        Each branch row of ``table.lj-cjenik-tablica`` becomes one entry:
        the store built from the row's name and address, the branch's CSV
        feed URL, and the page's own "Objavljeno" publication date. The
        XML feeds of the same branches are not returned — the CSV is the
        machine-readable price list.

        Fail closed on unexpected page shapes: no table at all, a row
        whose date cell is missing or unparsable, or an index carrying no
        recognized CSV link all raise ValueError, which marks the chain
        incomplete (the Čakovec/Skupnjak rule). A row that offers no CSV
        link is a temporary gap and is skipped with a warning.

        Args:
            html_content: The cjenik page HTML
            date: The requested crawl date (the feeds are "latest"; the
                date selects nothing, it is recorded for the run only)

        Returns:
            List of (csv_url, Store, published_date) tuples, one per
            branch, in page order

        Raises:
            ValueError: If the page shape is unexpected
        """
        soup = BeautifulSoup(html_content, "html.parser")
        table = soup.select_one(self.TABLE_SELECTOR)
        if table is None:
            raise ValueError(
                f"{self.CHAIN}: cjenik page carries no price-list table "
                f"(format break): {self.INDEX_URL}"
            )

        entries: list[tuple[str, Store, datetime.date]] = []
        seen: set[str] = set()
        for row in table.select("tbody tr"):
            header = row.find("th")
            # find() returns a PageElement; only a Tag carries the
            # .find/.children access below (the boso/hocu_knjigu pattern).
            if not isinstance(header, Tag):
                continue
            cells = row.find_all("td")
            if len(cells) < 4:
                # An unexpected row shape; the other branches may still be
                # fine, so the row is skipped with a warning rather than
                # failing the whole index.
                logger.warning(
                    f"{self.CHAIN}: index row without the published cell "
                    f"shape, skipped: {header.get_text(strip=True)!r}"
                )
                continue

            # The branch name: the header cell's text outside its <small>
            # (the address). A row without a name falls back to the chain
            # name plus the branch code, never to an empty name.
            address_el = header.find("small")
            name = ""
            for child in header.children:
                if getattr(child, "name", None) is None and str(child).strip():
                    name = str(child).strip()
                    break

            # The CSV link: the one download link of the row that matches
            # the feed pattern (the XML feed of the same branch is not a
            # price-list file to read). The url and the branch code are
            # found together, so they travel as one pair and stay narrowed
            # together below.
            found: tuple[str, str] | None = None
            for link in row.select("a[href]"):
                # An attribute read types as str | AttributeValueList; the
                # vzz/skupnjak pattern coerces with str().
                url = self._csv_link(str(link["href"]))
                if url is None:
                    continue
                match = self.CSV_LINK_PATH_PATTERN.match(urlsplit(url).path)
                if match is None:
                    continue
                code = match.group(1)
                if code is None:
                    # The pattern's group is always present; the None is
                    # narrowed away so the pair holds a plain str.
                    continue
                found = (url, code)
                break
            if found is None:
                # A branch whose list is not offered today: a temporary
                # gap, not a format break.
                logger.warning(
                    f"{self.CHAIN}: branch {name or '?'!r} offers no CSV "
                    "feed link, skipped for this run"
                )
                continue
            csv_url, code = found

            # The publication date: the row's "Objavljeno" cell, as
            # published ("17.11.2026. u 13:36"). A missing or unparsable
            # date is an unexpected shape: the branch's prices would lose
            # their provenance silently, so the page is a format break.
            date_text = cells[2].get_text(strip=True)
            date_part = date_text.split(" u ")[0].strip()
            published_iso = self.parse_anchor_date(date_part) if date_part else ""
            if not published_iso:
                raise ValueError(
                    f"{self.CHAIN}: branch {name or code!r} has no parsable "
                    f'"Objavljeno" date (format break): {date_text!r}'
                )
            published = datetime.date.fromisoformat(published_iso)

            if code in seen:
                logger.warning(
                    f"{self.CHAIN}: duplicate branch code {code} on the "
                    "index, keeping the first row"
                )
                continue
            seen.add(code)

            if not name:
                name = f"Ljekarna Zadar {code}"
                logger.warning(
                    f"{self.CHAIN}: branch row without a name, using "
                    f"the fallback {name!r}"
                )

            # The address as published ("Borelli 1, Zadar"): street and
            # city. No postcode and no coordinates are published on the
            # page; none are invented (#93).
            address = address_el.get_text(strip=True) if address_el else ""
            if "," in address:
                street, city = (part.strip() for part in address.rsplit(",", 1))
            else:
                street, city = address, ""
                logger.warning(
                    f"{self.CHAIN}: branch {name!r} address without a "
                    f"city part: {address!r}"
                )

            store = Store(
                chain=self.CHAIN,
                store_id=code,
                name=name,
                store_type="pharmacy",
                city=city,
                street_address=street,
                zipcode="",
                lat=None,
                lon=None,
            )
            entries.append((csv_url, store, published))

        if not entries:
            raise ValueError(
                f"{self.CHAIN}: cjenik page carries no recognized branch "
                f"feed link (format break): {self.INDEX_URL}"
            )
        return entries

    def get_index(self, date: datetime.date) -> list[tuple[str, Store, datetime.date]]:
        """
        Get the chain's branch feeds for the date, as (url, store, published).

        Args:
            date: The date to crawl for (the feeds are "latest"; the date
                selects nothing, it is recorded for the run only)

        Returns:
            List of (csv_url, Store, published_date) tuples

        Raises:
            CrawlerBlocked: robots.txt disallows the index, or the page
                shape is unexpected
        """
        self._ensure_robots()
        if not self._robots_allow(self.INDEX_URL):
            self.blocked = True
            raise CrawlerBlocked(f"{self.CHAIN}: robots.txt disallows {self.INDEX_URL}")
        content = self.fetch_text(self.INDEX_URL, encodings=["utf-8"])
        try:
            return self.get_index_page(content, date)
        except ValueError as e:
            # The page shape is unexpected: the run is incomplete (the
            # Čakovec rule), not an empty chain.
            self.blocked = True
            raise CrawlerBlocked(f"{self.CHAIN}: {e}") from e

    def _ensure_robots(self) -> None:
        """
        Fetch and parse robots.txt once for this run.

        A robots.txt that cannot be fetched publishes no rules and all
        requests proceed; a 403 on it is an upstream refusal and
        propagates as CrawlerBlocked (Luna review round 1 on PR #468: the
        fetch goes through the base client — shared request handling and
        politeness delay — so the 403-to-CrawlerBlocked behavior applies
        instead of being swallowed by a broad exception handler).

        A failed fetch stays retryable (issue #481, the vukovic pattern
        from PR #477): the "loaded" flag is only set after a successful
        fetch, so a later run on the same instance re-attempts robots.txt
        rather than proceeding unchecked forever on a cached failure.
        """
        if self._robots_loaded:
            return
        url = f"{self.BASE_URL}/robots.txt"
        try:
            text = self.fetch_text(url)
        except CrawlerBlocked:
            raise
        except Exception as e:
            logger.warning(f"{self.CHAIN}: robots.txt unavailable, allowing all: {e}")
            return
        parser = RobotFileParser()
        parser.parse(text.splitlines())
        self._robots = parser
        self._robots_loaded = True

    def _robots_allow(self, url: str) -> bool:
        """Whether robots.txt (once loaded) allows this URL."""
        if self._robots is None:
            return True
        return self._robots.can_fetch(self.USER_AGENT or "*", url)

    def parse_csv_row(self, row: dict) -> Product:
        """
        Parse one CSV row into a Product, applying the barcode preference.

        On the measured file the ``barkod`` column carries pharmacy-internal
        codes (never a valid GTIN) while ``ean_barkod`` carries the real
        EANs, and the two columns never occur together on a row. The guide
        (#445) preference — a populated ``ean_barkod`` first, then
        ``barkod`` — is applied here because the base spec list matches on
        column presence, not value (the Istarske/Skupnjak pattern). The
        base then clears invalid GTINs and, with
        USE_CHAIN_ID_FOR_INVALID_GTIN, exports the chain product ID.

        Args:
            row: DictReader row mapping column names to values

        Returns:
            Parsed Product
        """
        data = dict(row)
        ean = (data.get("ean_barkod") or "").strip()
        if ean:
            data["barkod"] = ean
        return super().parse_csv_row(data)

    def keep_row(self, row: dict[str, str]) -> bool:
        """
        A row is a product to keep only if it carries a valid positive price.

        Rows with a price of 0 or below are not for sale; a missing or
        malformed price is rejected here (logged by the base), so no
        product is ever emitted without a valid price.

        Args:
            row: The row as read, keyed by the column names in the file

        Returns:
            True to parse the row, False to skip it
        """
        try:
            price = self.parse_price(row.get("maloprodajna_cijena"), required=True)
        except (ValueError, TypeError):
            return False
        return price is not None and price > 0

    def iter_stores(self, date: datetime.date):
        """
        Yield each branch as a Store with its products parsed.

        The index is parsed first; every branch feed is then downloaded and
        parsed, and the store yielded complete. A branch that fails to
        download or parse, or an index whose shape is unexpected, raises
        CrawlerBlocked and sets the blocked flag so the run is reported as
        incomplete; the stores yielded before the failure are kept.

        Args:
            date: The date to crawl for (recorded for the run; the feeds
                are "latest")

        Yields:
            Store objects with items populated

        Raises:
            CrawlerBlocked: On an unexpected page shape or a failed branch
                download or parse
        """
        for url, store, published in self.get_index(date):
            if not self._robots_allow(url):
                self.blocked = True
                raise CrawlerBlocked(f"{self.CHAIN}: robots.txt disallows {url}")
            try:
                content = self.fetch_text(url, encodings=["utf-8-sig"])
            except Exception as e:
                self.blocked = True
                raise CrawlerBlocked(
                    f"{self.CHAIN}: branch download failed for {url}"
                ) from e
            try:
                store.items = self.parse_csv(content, delimiter=";")
            except Exception as e:
                self.blocked = True
                raise CrawlerBlocked(
                    f"{self.CHAIN}: branch file could not be parsed: {url}"
                ) from e

            # Per-price provenance (#581): the page's own publication date
            # and the file URL, never a guessed one.
            file_name = urlsplit(url).path.rsplit("/", 1)[-1]
            for product in store.items:
                product.published_date = published
                product.source_file = file_name
                product.source_url = url

            logger.info(f"{store.name}: {len(store.items)} products")
            yield store


if __name__ == "__main__":
    logging.basicConfig(level=logging.DEBUG)
    crawler = ZadarCrawler()
    try:
        stores = crawler.get_all_products(datetime.date.today())
    except CrawlerBlocked as e:
        # The index or a branch download can fail (site down, WAF, renamed
        # feed, unexpected page shape); the run is then incomplete. Report
        # that instead of crashing on stores[0] or claiming success.
        print(f"Chain incomplete: {e}")
    else:
        if not stores:
            # Defensive: no stores without a blocked run.
            print("No products: no Ljekarna Zadar branch file could be downloaded.")
        else:
            print(stores[0])
            if stores[0].items:
                print(stores[0].items[0])
