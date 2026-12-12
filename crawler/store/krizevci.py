"""
Ljekarna Križevci / Ljekarne ŠAMUGA pharmacy price lists
(bureksirovic-web/necesrazbojnice-crawler#439).

The chain publishes its price lists on the public page
https://www.ljekarna-krizevci.hr/objava-cjenika/ ("Objava cjenika –
Ljekarna Križevci", the site's own title, live 2026-12-12). The page
lists one dated CSV per pharmacy under
/wp-content/uploads/kt_bazna_cijena/, named

    <OIB>_<STORE-NAME>_<NN>_ROBA_001_<YYYYMMDD>_<HHMM>.CSV

NN 132/2026 requires pharmacies to publish daily price lists of
non-prescription goods; the site serves the published files directly, so
no product pages are scraped.

Chain-key decision (issue #439): ONE chain key "krizevci" for the whole
ljekarna-krizevci.hr host. Census evidence (2026-12-11):
price_list_sources.csv records ONE host — "ljekarna-krizevci.hr" with
owners "Ljekarna  Križevci | Ljekarna Križevci | Ljekarne ŠAMUGA" and 7
pharmacies — and every one of the 7 census rows points at the same host.
All current store files carry the SAME OIB 50560357007 in their file
names (live-probed 2026-12-12), i.e. one operator publishes the lists of
both named chains on one host. The census names are owner names, not
separate chains, so no chain name is invented: the display name follows
the site's self-titled name "Ljekarna Križevci" (also the census owner
name and the issue title's first name); the ŠAMUGA rows are the same
operator on the same host.

Store identity: the census records 7 pharmacy rows (4 rows under owner
"Ljekarna  Križevci", 3 under "Ljekarne ŠAMUGA"; towns Križevci, Sveti
Ivan Žabno, Zagreb), but the live index publishes exactly THREE store
files (store tokens 001, 002, 003) under the one OIB — one file per
pharmacy with a published list. Exactly those three are crawled; the
census count is not a download target. The file names carry no pharmacy
name, so every store carries the fallback name "Ljekarna Križevci
<store-token>" rather than an invented name; addresses and coordinates
are deferred to the enrichment map (#464 pattern, geocoding deferred;
issue #93: a coordinate is never invented).

File schema (the NN schema shared with Ljekarne LEPEŠ, Talan and the
other census chains; measured on the live 001 file, 2026-12-12, and on
the census captures): naziv, sifra, marka, neto_kolicina,
jedinica_mjere, maloprodajna_cijena, poseban_oblik_prodaje,
cijena_za_jedinicu_mjere, barkod, ean_barkod, bazna_cijena —
semicolon-delimited, CRLF line endings, dot decimal prices, no BOM on
the measured files (utf-8-sig decoding strips a BOM if one ever appears).
"bazna_cijena" is the NN 132/2026 base (anchor) price; it is published
empty on some measured rows (401 of 6290 on the live 001 file) and the
header states no reference date, so ANCHOR_PRICE_DATE stays None and an
empty anchor is kept empty rather than guessed.
"poseban_oblik_prodaje" is the NN 101/2026 sale flag; the column exists
but is published empty on every measured row, so the sale-price branch
is armed but dormant. No availability column is published.

Barcode preference (#439, the LEPEŠ rule): ean_barkod when it carries a
valid GTIN, else barkod when it carries one, else empty — the base then
synthesizes "krizevci:<sifra>" through USE_CHAIN_ID_FOR_INVALID_GTIN
(the #416 mechanism), so an invalid GTIN is never exported. On the
measured live file the two barcode columns differ on 101 rows (the
barkod column sometimes carries a pharmacy-internal code that is not a
valid GTIN), so the preference is value-based and applied in
parse_csv_row, because the base spec list matches on column presence,
not value.

Discovery rules (the lepes/talan rule): files are discovered through the
index page, never through a hardcoded dated URL; only "ROBA" (goods)
files are price lists; the newest file published on or before the wanted
date wins per store; the date and time come from the file name and are
recorded per price (#581), never guessed. Links must be HTTPS on
exactly www.ljekarna-krizevci.hr (no subdomain, no apex, no userinfo, no
non-default port), under the published /wp-content/uploads/kt_bazna_cijena/
directory, with no path traversal; everything else is skipped. A store
file that fails to download, fails to parse, or publishes no products —
or an index with no recognized goods lists — marks the chain incomplete:
the blocked flag plus CrawlerBlocked, the Ljekarna Čakovec pattern.

Politeness: REQUEST_DELAY = 1.0 s (the ticket asks for at least one
second; the base throttles per host), and the adapter checks the host's
robots.txt before fetching (RFC 9309): a disallowed URL raises
CrawlerBlocked; a 404 robots.txt means "no rules" (allow all); 403, 429,
5xx and network errors fail closed. The robots.txt is fetched once per
host.
"""

import datetime
import logging
import re
from typing import Generator
from urllib.parse import unquote, urljoin, urlparse
from urllib.robotparser import RobotFileParser

import httpx
from bs4 import BeautifulSoup

from common.barcodes import is_valid_ean
from crawler.store.models import Product, Store

from .base import BaseCrawler, CrawlerBlocked

logger = logging.getLogger(__name__)


class KrizevciCrawler(BaseCrawler):
    """
    Crawler for Ljekarna Križevci / Ljekarne ŠAMUGA price lists.
    """

    CHAIN = "krizevci"
    BASE_URL = "https://www.ljekarna-krizevci.hr"
    # The published index page; the dated price-list files are discovered
    # through it, never hardcoded (the lepes/talan rule).
    INDEX_URL = f"{BASE_URL}/objava-cjenika/"

    # Polite to the retailer: at least one second between requests (the
    # ticket asks for >= 1 s/request).
    REQUEST_DELAY = 1.0

    # Rows without a valid GTIN synthesize through the #416 mechanism
    # (krizevci:<sifra>) rather than exporting an invalid GTIN.
    USE_CHAIN_ID_FOR_INVALID_GTIN = True

    # The only host that may serve the price lists, exactly as the index
    # publishes it (no apex redirect target, no subdomain, none verified
    # in real data). Same rule as Talan/LEPEŠ (Čakovec Luna findings).
    ALLOWED_HOST = "www.ljekarna-krizevci.hr"

    # The published directory of the price-list files.
    PRICE_FILE_PREFIX = "/wp-content/uploads/kt_bazna_cijena/"

    # Price-list file names: "<OIB>_<store-name>_<NN>_ROBA_001_
    # <YYYYMMDD>_<HHMM>.CSV". The store token is the 3-digit store id;
    # the type token (ROBA goods vs USLUGE services) and the ".CSV"
    # extension are matched case-insensitively (the live site publishes
    # ".CSV" in uppercase).
    PRICE_FILE_PATTERN = re.compile(
        r"^(?P<oib>\d+)_(?P<name>.+?)_(?P<store>\d{3})_ROBA_.+"
        r"_(?P<date>\d{8})_(?P<time>\d{4})\.csv$",
        re.IGNORECASE,
    )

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
        # The ean_barkod/barkod preference is applied in parse_csv_row.
        "barcode": ("barkod", False),
        "category": ("", False),  # not published
    }

    BOOL_MAP = {
        # NN 101/2026 sale flag; the chain publishes it empty so far, so
        # None, which must not be read as "not on sale". No availability
        # column is published, so "available" stays None.
        "on_special": ("poseban_oblik_prodaje", False),
    }

    REQUIRED_COLUMNS = [
        "naziv",
        "sifra",
        "maloprodajna_cijena",
        "bazna_cijena",
        # The barcode field has a fallback (barkod primary, ean_barkod
        # alternative); requiring barkod alone would reject a file that
        # drops it before the fallback can work (the Talan/Čakovec
        # pattern).
        ["barkod", "ean_barkod"],
    ]

    # Not required by NN 132/2026 on every file, so a missing one is a
    # warning, not an abandoned file.
    OPTIONAL_COLUMNS = [
        "marka",
        "neto_kolicina",
        "jedinica_mjere",
        "cijena_za_jedinicu_mjere",
        "poseban_oblik_prodaje",
        "ean_barkod",
    ]

    # No column states the date of the anchor price; the census sample
    # publishes bazna_cijena empty on some rows, so nothing is guessed.
    ANCHOR_PRICE_DATE = None

    def __init__(self):
        super().__init__()
        # robots.txt per host: None means "checked, no rules" (a 404);
        # a RobotFileParser holds the parsed rules.
        self._robots: dict[str, RobotFileParser | None] = {}

    # --- robots.txt (RFC 9309) ------------------------------------------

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
        parsed = urlparse(url)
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
        host = urlparse(url).netloc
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
            self.blocked = True
            raise CrawlerBlocked(f"{self.CHAIN}: robots.txt disallows {url}")
        return self.fetch_text(url, **kwargs)

    # --- index discovery --------------------------------------------------

    def _parse_price_file_name(self, url: str) -> tuple[datetime.date, str, str] | None:
        """
        Validate a URL as one of the chain's price-list files.

        Accepts only HTTPS links on exactly the chain's own host (no
        userinfo, no non-default port), under the published
        /wp-content/uploads/kt_bazna_cijena/ directory (no path
        traversal), whose file name matches PRICE_FILE_PATTERN and
        carries a real calendar date.

        Returns:
            (publication date, publication time, store id), or None when
            the URL is not a chain price-list file.
        """
        parts = urlparse(url)
        if parts.scheme != "https":
            return None
        host = (parts.hostname or "").lower()
        if host != self.ALLOWED_HOST:
            return None
        if parts.username is not None or parts.password is not None:
            return None
        try:
            port = parts.port
        except ValueError:  # a malformed port is not the default port
            return None
        if port not in (None, 443):
            return None
        path = parts.path
        # A traversal shape (raw or folded by urljoin) cannot escape the
        # published directory: the path must sit under it, segment by
        # segment, without any "..".
        if ".." in path.split("/"):
            return None
        if not path.startswith(self.PRICE_FILE_PREFIX):
            return None
        file_name = unquote(path.rsplit("/", 1)[-1])
        m = self.PRICE_FILE_PATTERN.match(file_name)
        if m is None:
            return None
        date_str = m.group("date")
        try:
            published = datetime.date(
                int(date_str[:4]), int(date_str[4:6]), int(date_str[6:8])
            )
        except ValueError:
            # The pattern matches any 8 digits, but not every 8-digit
            # string is a real calendar date (e.g. month 13): skipped
            # with a warning (the LEPEŠ crawler#448 finding).
            logger.warning(
                f"{self.CHAIN}: skipping {file_name!r}: invalid date {date_str}"
            )
            return None
        store_id = m.group("store")
        if store_id is None:
            # The pattern's group is always present; narrowed away so the
            # return holds a plain str.
            return None
        return published, m.group("time"), store_id

    def get_index_page(
        self, html: str, date: datetime.date
    ) -> list[tuple[str, str, datetime.date]]:
        """
        Select the price-list files from the index page.

        Only links resolving to a chain price-list file (see
        _parse_price_file_name) are considered; per store the newest file
        published on or before the wanted date wins (date and time from
        the file name). Links carrying a raw path traversal are skipped
        before resolution, so urljoin cannot fold a traversal into a
        valid-looking URL.

        Args:
            html: The index page content.
            date: The date for which the price lists are wanted.

        Returns:
            List of (file URL, store id, publication date), one entry per
            store, ordered by store id.

        Raises:
            ValueError: The page carries no recognized price-list links
                (a format break, not an empty crawl).
        """
        soup = BeautifulSoup(html, "html.parser")
        best: dict[str, tuple[tuple[datetime.date, str], str, datetime.date]] = {}
        for link in soup.select("a[href]"):
            href = str(link["href"]).strip()
            if not href or ".." in href:
                # A raw traversal is rejected before urljoin can fold it
                # away (the VZZ pattern).
                continue
            url = urljoin(self.INDEX_URL, href)
            parsed = self._parse_price_file_name(url)
            if parsed is None:
                continue
            published, published_time, store_id = parsed
            if published > date:
                # Future-dated files are not published yet for this date.
                continue
            key = (published, published_time)
            if store_id not in best or key > best[store_id][0]:
                best[store_id] = (key, url, published)

        if not best:
            raise ValueError(
                f"{self.CHAIN}: no price-list links for {date} in {self.INDEX_URL}"
            )
        return [
            (url, store_id, published)
            for store_id, (_key, url, published) in sorted(best.items())
        ]

    def get_index(self, date: datetime.date) -> list[tuple[str, str, datetime.date]]:
        """
        Download the index page and select the price-list files.

        Args:
            date: The date for which the price lists are wanted.

        Returns:
            As get_index_page.

        Raises:
            CrawlerBlocked: The index is unreachable or disallowed.
            ValueError: The page carries no recognized price-list links.
        """
        html = self.fetch_polite(self.INDEX_URL, encodings=["utf-8-sig"])
        return self.get_index_page(html, date)

    # --- row parsing -------------------------------------------------------

    def parse_csv_row(self, row: dict) -> Product:
        """Parse one CSV row, applying the barcode preference.

        The base spec list matches barcode columns on presence, not
        value: when ``ean_barkod`` carries an invalid GTIN while
        ``barkod`` carries a valid one, the presence rule would stop at
        the invalid column and never read the EAN. A valid ``ean_barkod``
        wins, else a valid ``barkod``, else empty — the base then
        synthesizes "krizevci:<sifra>" (USE_CHAIN_ID_FOR_INVALID_GTIN).
        A row with more fields than the header puts the extras under the
        None key (csv's restkey), which the base lowercasing can't
        handle; drop them rather than lose the whole row.
        """
        row = {k.lower(): v for k, v in row.items() if k is not None}
        # Quote-stripped first: a value that is only quotes carries no
        # barcode, and the preference must fall through.
        ean = (row.get("ean_barkod") or "").replace('"', "").replace("'", "").strip()
        barkod = (row.get("barkod") or "").replace('"', "").replace("'", "").strip()
        if is_valid_ean(ean):
            row["barkod"] = ean
        elif is_valid_ean(barkod):
            row["barkod"] = barkod
        else:
            row["barkod"] = ""
        return super().parse_csv_row(row)

    def keep_row(self, row: dict[str, str]) -> bool:
        """
        A row is a product to keep only if it carries a valid positive
        price.

        Rows with a price of 0 or below are not for sale; a missing or
        malformed price (including a row truncated mid-line by a range
        fetch) is rejected here (logged), so no product is ever emitted
        without a valid price. The row keys arrive in the chain's
        original casing: parse_csv calls this before parse_csv_row
        lowercases, so the price column is looked up case-insensitively
        (the Talan pattern) — a header change in casing cannot silently
        drop every row.
        """

        def _get(name: str):
            return next((v for k, v in row.items() if k and k.lower() == name), None)

        price_value = _get("maloprodajna_cijena")
        price = self.parse_price(price_value, required=False)
        if price is None:
            logger.warning(
                f"{self.CHAIN}: row {_get('naziv') or '?'!r} has no valid "
                f"price ({price_value!r}), skipping"
            )
            return False
        if price <= 0:
            # Zero or negative: not for sale (the Talan pattern).
            return False
        return True

    def fix_product_data(self, data: dict) -> dict:
        on_special = data.pop("on_special", None)
        data = super().fix_product_data(data)

        # One price column plus a DA/NE flag: on sale rows the published
        # price is the sale price, and the regular price is not published.
        # Storing the price as both regular and special keeps sale rows in
        # the neutral NO_DISCOUNT state unless a reference contradicts the
        # claim (issue #37); the fake-sale check (#507) reads the flag.
        # The chain publishes the flag empty so far (census sample,
        # 2026-12-11), so this branch is armed but dormant.
        if on_special and data.get("special_price") is None:
            data["special_price"] = data["price"]

        return data

    # --- store iteration ---------------------------------------------------

    def iter_stores(self, date: datetime.date) -> Generator[Store, None, None]:
        """
        Yield the chain's stores for the date, each one when it is complete.

        The index is fetched once; each store's file is then downloaded
        and parsed. A store file that fails to download or parse — or an
        index with no recognized goods lists — marks the chain incomplete:
        the blocked flag plus CrawlerBlocked, the Ljekarna Čakovec
        pattern. The stores yielded before the failure are kept.

        Store ids are the 3-digit store tokens as published in the file
        names ("001", "002", "003"). The file names carry no pharmacy
        name, so every store carries the fallback name "Ljekarna Križevci
        <store-token>" rather than an invented name; addresses and
        coordinates come from enrichment/stores.csv via get_mapped_store
        (the append is deferred to #464), and lat/lon stay None until
        then — never fabricated (issue #93).

        Args:
            date: The date for which to fetch the price lists.

        Yields:
            Store objects, each with its products.

        Raises:
            CrawlerBlocked: The chain is incomplete: the index or a store
                file failed, a store file published no products, or
                robots.txt refuses the fetches.
        """
        # The blocked flag describes the current run: reset it so a second
        # call on the same instance is not refused by the previous run's
        # block (the base refuses requests once blocked).
        self.blocked = False
        try:
            entries = self.get_index(date)
        except CrawlerBlocked:
            self.blocked = True
            raise
        except Exception as e:
            logger.error(f"{self.CHAIN}: index unusable for {date}: {e}", exc_info=True)
            self.blocked = True
            raise CrawlerBlocked(
                f"{self.CHAIN}: chain incomplete — no price lists for {date}"
            ) from e

        for url, store_id, published in entries:
            try:
                text = self.fetch_polite(url, encodings=["utf-8-sig"])
                store = self.get_mapped_store(store_id, f"Ljekarna Križevci {store_id}")
                # The chain is pharmacies end to end (census, NN 132/2026);
                # the store type is a chain-level fact, not location data.
                store.store_type = "pharmacy"
                store.items = self.parse_csv(text, delimiter=";")
            except CrawlerBlocked:
                self.blocked = True
                raise
            except Exception as e:
                logger.error(
                    f"{self.CHAIN}: store {store_id} unusable: {e}", exc_info=True
                )
                self.blocked = True
                raise CrawlerBlocked(
                    f"{self.CHAIN}: chain incomplete — store {store_id} failed"
                ) from e

            if not store.items:
                # An empty store file is not a silent gap either: the run
                # is incomplete, and the stores yielded before it are kept
                # (the Vuković pattern).
                logger.error(f"{url} published no products; chain incomplete")
                self.blocked = True
                raise CrawlerBlocked(
                    f"{self.CHAIN}: {url} published no products; chain incomplete"
                )

            # Per-price provenance (#581): the file name carries the
            # publication date; recorded as-is, never the wanted date and
            # never guessed.
            file_name = urlparse(url).path.rsplit("/", 1)[-1]
            for item in store.items:
                item.source_file = file_name or None
                item.source_url = url
                item.published_date = published

            logger.info(f"{self.CHAIN} {store_id}: {len(store.items)} products")
            yield store

    def get_all_products(self, date: datetime.date) -> list[Store]:
        """All stores for the date, for tests and __main__ blocks."""
        return list(self.iter_stores(date))


if __name__ == "__main__":
    logging.basicConfig(level=logging.DEBUG)
    crawler = KrizevciCrawler()
    stores = crawler.get_all_products(datetime.date.today())
    # Guard empty results: indexing without a check raises IndexError when
    # the chain publishes nothing for today.
    if not stores:
        print("No stores returned.")
    elif not stores[0].items:
        print(stores[0])
        print("No products in the first store.")
    else:
        print(stores[0])
        print(stores[0].items[0])
