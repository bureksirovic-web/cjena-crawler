import datetime
import logging
import re
from urllib.parse import urljoin, urlsplit
from urllib.robotparser import RobotFileParser

from bs4 import BeautifulSoup

from crawler.store.models import Product, Store

from .base import BaseCrawler, CrawlerBlocked

logger = logging.getLogger(__name__)


class SkupnjakCrawler(BaseCrawler):
    """
    Crawler for Ljekarne Skupnjak (Varaždin-area pharmacy chain) prices.

    Ljekarne Skupnjak publish machine-readable daily price lists on the
    public download page https://ljekarne-skupnjak.hr/cjenici/
    ("CJENICI ZA PREUZIMANJE", NN 132/2026). The census of 2026-12-11
    (issue #445) recorded three dated goods files on that page, one per
    branch (Varaždin, Supila, Šemovec); the census lists four pharmacy
    rows, but two of them are the same address (Zagrebačka 13), so the
    chain has three distinct branches. Only the published files are read;
    no product pages are scraped.

    The download files carry the publisher's own naming scheme, verified
    byte for byte for one file on 2026-12-11::

        23839935210_LJEKARNE-SKUPNJAK-PJ-02_VARAZDIN-ZAGREBACKA-13_2_ROBA_001_20261211_0702.CSV

    The leading digits are the retailer OIB, "PJ-02" the publisher's
    branch (poslovna jedinica) identifier, "ROBA" marks the goods list
    (the services list, "Usluge", is a separate file), and the trailing
    ``_YYYYMMDD_HHMM`` is the generation timestamp. The store ID is the
    PJ identifier exactly as published, leading zeros preserved.

    This rig could not resolve ljekarne-skupnjak.hr when the adapter was
    written (no DNS), so the live index could not be re-checked and no
    full-file counts were measured; the link rules below follow the
    verified file shape and the census findings. Recheck the live index
    and refresh ``EXPECTED["skupnjak"]`` after the first full run
    (#23, #643 pattern).

    The CSV is UTF-8, CRLF, ";" delimited, dot decimal prices, and has
    the ERP shape shared with Ljekarne Srce, Čakovec and Istarske
    ljekarne: naziv, sifra, marka, neto_kolicina, jedinica_mjere,
    maloprodajna_cijena, poseban_oblik_prodaje,
    cijena_za_jedinicu_mjere, barkod, ean_barkod, bazna_cijena. Note
    the chain spells the sale flag "poseban_oblik_prodaje" (like
    Istarske), not Čakovec's "posebni_oblik_prodaje". "bazna_cijena" is
    the NN 132/2026 base (anchor) price; the header states no reference
    date, so ANCHOR_PRICE_DATE stays None. "poseban_oblik_prodaje" is
    the NN 101/2026 sale flag (DA/NE shape); the sample rows publish it
    empty, so the sale-price branch is armed but dormant. No
    availability column is published, so #509 has nothing to read yet.

    Barcode: the guide (#445) prefers a populated "ean_barkod", then
    "barkod". The base spec list matches on column presence, not value,
    so the preference is applied in parse_csv_row (the Istarske
    pattern). "sifra" is a pharmacy-internal code, and some "barkod"
    values can be internal codes too, so
    USE_CHAIN_ID_FOR_INVALID_GTIN exports the existing chain SKU
    whenever the barcode column holds no valid GTIN; rows with no
    barcode get the synthesized skupnjak:<sifra> code (base contract).

    Rows with a price of 0 or below are not for sale and are skipped; a
    missing or malformed price is rejected in keep_row (logged), so no
    product is ever emitted without a valid price. A file missing a
    required column — the price header among them — is abandoned
    (ValueError from check_columns), never parsed as one column.

    Store identity comes from the index page: each download link is a
    branch, its PJ identifier the store ID, its link text the branch
    name (falling back to the chain name plus the PJ identifier when
    the page carries no text). The chain publishes no addresses or
    coordinates for the files; street, postcode, city and coordinates
    stay empty/None rather than guessed (#93) — the census addresses
    (Zagrebačka 13 and Frana Supila in Varaždin, Koprivnička 78/A in
    Šemovec/Trnovec Bartolovečki) belong to the deferred geocoding
    step, not to this adapter.

    Scope per the census: OTC, cosmetics, supplements, Rx.
    """

    CHAIN = "skupnjak"
    BASE_URL = "https://ljekarne-skupnjak.hr"
    INDEX_URL = f"{BASE_URL}/cjenici"

    # Polite to the retailer: at least two seconds between requests.
    REQUEST_DELAY = 2.0

    # Pharmacy-internal identifiers may land in the barcode column; when
    # there is no valid GTIN there, export the chain SKU (base support,
    # #416).
    USE_CHAIN_ID_FOR_INVALID_GTIN = True

    # A goods download link is "/cjenici/download/<...ROBA...>.csv"; the
    # ROBA marker separates the goods list from the services list
    # ("Usluge"). The extension is matched case-insensitively: the
    # published files end in ".CSV".
    DOWNLOAD_PATH_PATTERN = re.compile(
        r"/cjenici/download/[^/]*ROBA[^/]*\.csv$", re.IGNORECASE
    )
    # The branch (poslovna jedinica) marker inside the file name, e.g.
    # "PJ-02"; the publisher identifier is kept as published, leading
    # zeros preserved.
    PJ_PATTERN = re.compile(r"PJ-\d{2}")
    # The generation timestamp at the end of the file name:
    # "_20261211_0702.CSV".
    STAMP_PATTERN = re.compile(r"_(\d{8})_(\d{4})\.csv$", re.IGNORECASE)

    # The chain regenerates its downloads daily; a file dated more than
    # this many days before the requested date is a leftover link, not
    # the current list.
    MAX_STALE_DAYS = 2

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
        # The ean_barkod preference is applied in parse_csv_row (see the
        # class docstring); the barcode field reads the barkod slot.
        "barcode": ("barkod", False),
        # The chain publishes no category.
        "category": ("", False),
    }

    # "poseban_oblik_prodaje" is the NN 101/2026 sale flag (DA/NE); it
    # feeds the fake-sale check (#507). The sample rows publish it
    # empty, so the flag column is optional and the sale-price branch is
    # armed but dormant; no availability column is published, so #509
    # has nothing to read yet.
    BOOL_MAP = {
        "on_special": ("poseban_oblik_prodaje", False),
    }

    REQUIRED_COLUMNS = [
        "naziv",
        "sifra",
        # A file missing the price header is a format break, not a
        # silent parse.
        "maloprodajna_cijena",
        "bazna_cijena",
        # The barcode field has a preference (ean_barkod first, then
        # barkod); requiring barkod alone would reject a file that drops
        # it before the preference can work. The group is satisfied when
        # at least one of the two columns exists (the cakovec pattern).
        ["barkod", "ean_barkod"],
    ]

    # Not required by NN 132/2026, so the chain may drop them when it
    # switches; a warning beats abandoning the file.
    OPTIONAL_COLUMNS = [
        "marka",
        "neto_kolicina",
        "jedinica_mjere",
        "cijena_za_jedinicu_mjere",
        "poseban_oblik_prodaje",
        "ean_barkod",
    ]

    # No column states the date of the anchor price.
    ANCHOR_PRICE_DATE = None

    def __init__(self):
        super().__init__()
        self._robots: RobotFileParser | None = None
        self._robots_loaded = False

    # --- robots.txt ------------------------------------------------------

    def _ensure_robots(self) -> None:
        """
        Fetch and parse robots.txt once for this run.

        A robots.txt that cannot be fetched publishes no rules and all
        requests proceed; a 403 on it is an upstream refusal and
        propagates as CrawlerBlocked.

        A failed fetch stays retryable (issue #481, the vukovic pattern
        from PR #477): the "loaded" flag is only set after a successful
        fetch, so a later run on the same instance re-attempts robots.txt
        rather than proceeding unchecked forever on a cached failure.
        """
        if self._robots_loaded:
            return
        url = urljoin(self.BASE_URL, "/robots.txt")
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

    # --- index -----------------------------------------------------------

    def get_index(self, date: datetime.date) -> list[tuple[str, Store, datetime.date]]:
        """
        Download the index page and return its (URL, store, date) triples.

        Raises:
            CrawlerBlocked: robots.txt disallows the index, or upstream
                is refusing our requests.
            ValueError: If no dated ROBA goods file is listed.
        """
        self._ensure_robots()
        if not self._robots_allow(self.INDEX_URL):
            self.blocked = True
            raise CrawlerBlocked(f"{self.CHAIN}: robots.txt disallows {self.INDEX_URL}")
        content = self.fetch_text(self.INDEX_URL)
        return self.get_index_page(content, date)

    def get_index_page(
        self, html: str, date: datetime.date
    ) -> list[tuple[str, Store, datetime.date]]:
        """
        Return (download URL, store, publication date) for each branch.

        Only links resolving to EXACTLY ljekarne-skupnjak.hr over HTTPS
        are accepted (the cakovec Luna pattern): a foreign host, a
        subdomain or plain HTTP would let an attacker-controlled page
        supply the CSV that gets crawled. Among the accepted links,
        only dated ROBA goods files are read; the services list and
        links without a date stamp are skipped. Files dated more than
        MAX_STALE_DAYS before ``date`` (or dated in the future) are
        stale leftovers and are rejected; when a branch appears more
        than once its newest file wins.

        Raises:
            ValueError: If no current goods file is listed.
        """
        soup = BeautifulSoup(html, "html.parser")
        domain = urlsplit(self.BASE_URL).hostname or ""

        # pj -> (file date, generation time, URL, branch name)
        best: dict[str, tuple[datetime.date, str, str, str]] = {}
        for link in soup.select("a[href]"):
            href = str(link["href"])
            resolved = urljoin(self.INDEX_URL, href)
            parts = urlsplit(resolved)
            host = (parts.hostname or "").lower()
            if parts.scheme != "https" or host != domain:
                logger.debug(
                    f"Skipping index link not on https://{domain} exactly: {href}"
                )
                continue
            if not self.DOWNLOAD_PATH_PATTERN.search(parts.path):
                logger.debug(f"Skipping non-goods link: {href}")
                continue
            pj = self.PJ_PATTERN.search(parts.path)
            stamp = self.STAMP_PATTERN.search(parts.path)
            if pj is None or stamp is None:
                logger.debug(
                    f"Skipping link without PJ identifier or date stamp: {href}"
                )
                continue
            digits = stamp.group(1)
            try:
                file_date = datetime.date(
                    int(digits[:4]), int(digits[4:6]), int(digits[6:])
                )
            except ValueError:
                logger.warning(f"Link carries an unparsable date: {href}")
                continue
            age = (date - file_date).days
            if age < 0 or age > self.MAX_STALE_DAYS:
                logger.debug(
                    f"Skipping stale or future-dated file ({age:+d} days): {href}"
                )
                continue
            name = link.get_text(strip=True) or f"Ljekarne Skupnjak {pj.group(0)}"
            key = pj.group(0)
            current = best.get(key)
            if current is None or (file_date, stamp.group(2)) > (
                current[0],
                current[1],
            ):
                best[key] = (file_date, stamp.group(2), resolved, name)

        if not best:
            raise ValueError("No Ljekarne Skupnjak goods file found on the index page")

        entries = [
            (url, self._make_store(pj, name), file_date)
            for pj, (file_date, _time, url, name) in sorted(best.items())
        ]
        logger.info(f"Found {len(entries)} Ljekarne Skupnjak price list(s)")
        return entries

    def _make_store(self, store_id: str, name: str) -> Store:
        """
        Build the store for a branch.

        The chain publishes no address or coordinates for the download
        files; they stay empty/None rather than guessed (#93). The
        census addresses belong to the deferred geocoding step.
        """
        return Store(
            chain=self.CHAIN,
            store_id=store_id,
            name=name,
            store_type="pharmacy",
            city="",
            street_address="",
            zipcode="",
        )

    # --- crawl -----------------------------------------------------------

    def iter_stores(self, date: datetime.date):
        """
        Yield the chain's stores for the date, each one when it is complete.

        A branch whose file cannot be downloaded or parsed marks the
        chain incomplete (the cakovec pattern): the blocked flag is set
        and CrawlerBlocked raised; the stores yielded before it are kept
        by crawl_chain.

        Raises:
            CrawlerBlocked: Upstream is refusing our requests, robots.txt
                disallows a file, or a branch file failed to download or
                to parse (chain incomplete).
        """
        try:
            entries = self.get_index(date)
        except CrawlerBlocked:
            # A blocked index is an upstream refusal, not an empty crawl:
            # re-raise so crawl_chain marks the chain incomplete.
            raise
        except ValueError as e:
            # No goods file is a format break, not a normal gap: logging
            # it and returning would let the crawl finish successfully
            # with zero stores (the cakovec Luna pattern).
            logger.error(f"No Ljekarne Skupnjak price list: {e}")
            self.blocked = True
            raise CrawlerBlocked(
                f"{self.CHAIN}: no goods file on the index page; chain incomplete"
            ) from e

        for url, store, published in entries:
            if not self._robots_allow(url):
                self.blocked = True
                raise CrawlerBlocked(f"{self.CHAIN}: robots.txt disallows {url}")
            try:
                # UTF-8 without BOM today; utf-8-sig also reads a BOM if
                # the chain ever adds one. NN 132/2026 fixes the CSV
                # delimiter to ";".
                text = self.fetch_text(url, encodings=["utf-8-sig"])
            except CrawlerBlocked:
                raise
            except Exception as e:
                # A download failure is not a silent gap: the crawl must
                # not finish successfully with that branch's prices
                # missing (the cakovec Luna pattern).
                logger.error(f"Failed to download {url}: {e}", exc_info=True)
                self.blocked = True
                raise CrawlerBlocked(
                    f"{self.CHAIN}: {url} failed to download; chain incomplete"
                ) from e

            try:
                store.items = self.parse_csv(text, delimiter=";")
            except Exception as e:
                logger.error(f"Failed to parse {url}: {e}", exc_info=True)
                self.blocked = True
                raise CrawlerBlocked(
                    f"{self.CHAIN}: {url} failed to parse; chain incomplete"
                ) from e

            # Per-price provenance (#581): the file's publication date
            # and URL are stated by the index/file name, never guessed.
            for product in store.items:
                product.published_date = published
                product.source_file = urlsplit(url).path.rsplit("/", 1)[-1] or None
                product.source_url = url

            logger.info(f"Ljekarne Skupnjak {store.name}: {len(store.items)} products")
            yield store

    def get_all_products(self, date: datetime.date) -> list[Store]:
        """All stores for the date, for tests and __main__ blocks."""
        return list(self.iter_stores(date))

    # --- row parsing -----------------------------------------------------

    def parse_csv_row(self, row: dict) -> Product:
        # The barcode rule needs values, but the base spec list matches
        # on column presence: a row whose ean_barkod column is present
        # but empty would stop at it and never read barkod. Copy the ean
        # value into the barkod slot when it carries one (the Istarske
        # pattern; the guide prefers a populated ean_barkod, then
        # barkod).
        # A row with more fields than the header puts the extras under
        # the None key (csv's restkey), which the base lowercasing can't
        # handle; drop them rather than lose the whole row.
        row = {k.lower(): v for k, v in row.items() if k is not None}
        # Quote-stripped first: a value that is only quotes carries no
        # barcode, and the preference must fall through to barkod.
        ean = (row.get("ean_barkod") or "").replace('"', "").replace("'", "").strip()
        if ean:
            row["barkod"] = ean
        return super().parse_csv_row(row)

    def keep_row(self, row: dict[str, str]) -> bool:
        # Rows the chain publishes without a price (0.00 or below) are
        # not for sale; skipping them keeps them out of the per-row
        # error log. A missing or malformed price parses as None and is
        # rejected here too: the price column is optional in the base
        # parser, so a None price would otherwise slip past the
        # nonpositive check and be emitted as a product without a valid
        # price. The rejection is logged, not silent (the cakovec
        # Luna pattern).
        price = self.parse_price(row.get("maloprodajna_cijena"), required=False)
        if price is None:
            logger.warning(
                f"Row has no valid price, skipping: {row.get('maloprodajna_cijena')!r}"
            )
            return False
        if price <= 0:
            return False
        return True

    def fix_product_data(self, data: dict) -> dict:
        on_special = data.pop("on_special", None)
        data = super().fix_product_data(data)

        # One price column plus a DA/NE flag: on sale rows the published
        # price is the sale price, and the regular price is not
        # published. Storing the price as both regular and special keeps
        # sale rows in the neutral NO_DISCOUNT state unless a reference
        # contradicts the claim (issue #37); the fake-sale check (#507)
        # reads the flag. The sample rows publish the flag empty, so
        # this branch is armed but dormant.
        if on_special and data.get("special_price") is None:
            data["special_price"] = data["price"]

        return data


if __name__ == "__main__":
    logging.basicConfig(level=logging.DEBUG)
    crawler = SkupnjakCrawler()
    try:
        stores = crawler.get_all_products(datetime.date.today())
    except CrawlerBlocked as e:
        # A branch download or parse can fail, the index can carry no
        # recognized link, or robots.txt can disallow the files; the run
        # is then incomplete (CrawlerBlocked). Report that instead of
        # crashing on stores[0] or claiming success.
        print(f"Chain incomplete: {e}")
    else:
        if not stores:
            # Defensive: no stores without a blocked run.
            print("No products: no Ljekarne Skupnjak branch file could be downloaded.")
        else:
            print(stores[0])
            if stores[0].items:
                print(stores[0].items[0])
