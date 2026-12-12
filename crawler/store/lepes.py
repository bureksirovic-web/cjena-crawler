"""
Ljekarne LEPEŠ pharmacy price lists (bureksirovic-web/necesrazbojnice-crawler#448).

Ljekarne LEPEŠ publishes its price lists under
https://ljekarne-lepes.hr/web/cjenik/34141/: one Cjenik index page whose
links point at dated files named
"<branch-id>_<...>_101_ROBA_<seq>_<YYYYMMDD>_<HHMM>.CSV" under
/UserDocsImages/Webcjenici/. NN 132/2026 requires pharmacies to publish
daily price lists of non-prescription goods; the site serves the published
files directly, so no product pages are scraped.

The census (2026-12-11) records three Ljekarne LEPEŠ pharmacy rows at two
addresses — Trg S. Tuđmana 4, 49214 Veliko Trgovišće (a headquarters row
and a dispensing-unit row at the same address) and Gajeva 4, 49215 Tuhelj —
so only two dispensing locations are verified, and the census carries no
coordinates for any of them. The live site publishes TWO distinct physical
locations under the SAME branch id 70300524887 (the Tuhelj/Toplice
dispensing unit and the Veliko Trgovišće TRG-S-I-F-TUĐMANA-4 location), so
the adapter maps one store per physical LOCATION — store id
"<branch-id>-<location token>" — not per bare branch id, which would
collapse the two locations into one entry and silently drop half the
chain's price lists (PR #467 review, S2-1). It leaves
city/address/coordinates to enrichment/stores.csv (get_mapped_store; the
append is deferred), and never fabricates town centroids (issue #93: a
coordinate is never invented).

File schema (the NN schema shared with Ljekarne Srce, Ljekarna Čakovec and
Istarske ljekarne): naziv, sifra, marka, neto_kolicina, jedinica_mjere,
maloprodajna_cijena, poseban_oblik_prodaje, cijena_za_jedinicu_mjere,
barkod, ean_barkod, bazna_cijena — semicolon-delimited, measured on the
published sample of 2026-12-09 (census range fetch of 2026-12-11).
"bazna_cijena" is the NN 132/2026 base (anchor) price; the header states no
reference date, so ANCHOR_PRICE_DATE stays None. "poseban_oblik_prodaje"
is the NN 101/2026 sale flag; the column exists but the chain publishes it
empty so far. No availability column is published. Both barcode columns are
empty in the census sample (2026-12-09 Tuhelj/Toplice file), but NOT on
every measured row: the live Veliko Trgovišće file (2026-12-03) publishes a
valid EAN-13 in BOTH columns (PR #467 review, S3-a) — the preference code
below handles either shape.

Barcode preference (#448): ean_barkod when it carries a valid GTIN, else
barkod when it carries one, else empty — the base then synthesizes
"lepes:<sifra>" through USE_CHAIN_ID_FOR_INVALID_GTIN (the #416
mechanism), so an invalid GTIN is never exported. Unlike Istarske ljekarne,
an invalid ean_barkod falls through to barkod: the goal is a valid GTIN for
the importer, not column presence.

Discovery rules (issue #448 ENRICHED guide): files are discovered through
the Cjenik index, never through a hardcoded dated URL; only "ROBA" (goods)
files are price lists — "USLUGE"/"USLUGA" (services) files are skipped; the
newest file published on or before the wanted date wins per physical
location; the date and time come from the file name and are recorded per
price (#581), never guessed. A location file that fails to download or
parse, or an index with no
recognised goods lists, marks the chain incomplete: the blocked flag plus
CrawlerBlocked, the Ljekarna Čakovec pattern.

Politeness: REQUEST_DELAY = 2.0 (the base throttles per host), and the
adapter checks the host's robots.txt before fetching (RFC 9309): a
disallowed URL raises CrawlerBlocked; a 404 robots.txt means "no rules"
(allow all); 403, 429, 5xx and network errors fail closed. The robots.txt
is fetched once per host.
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


class LepesCrawler(BaseCrawler):
    """
    Crawler for Ljekarne LEPEŠ price lists.
    """

    CHAIN = "lepes"
    BASE_URL = "https://ljekarne-lepes.hr"
    # The Cjenik index page; the dated price-list files are discovered
    # through it, never hardcoded (issue #448 guide).
    INDEX_URL = f"{BASE_URL}/web/cjenik/34141/"

    # Polite to the retailer: at least two seconds between requests.
    REQUEST_DELAY = 2.0

    # The published rows carry no valid GTIN, so barcodes synthesize as
    # "lepes:<sifra>" (#416 mechanism) rather than exporting an invalid GTIN.
    USE_CHAIN_ID_FOR_INVALID_GTIN = True

    # Price-list file names: "<branch-id>_..._ROBA_..._<YYYYMMDD>_<HHMM>.CSV".
    # The date and time are anchored at the end of the name; the branch
    # identifier is the leading digit run. The location token is everything
    # between the branch id and the type token: the live site publishes two
    # distinct physical locations under the SAME branch id (PR #467 review,
    # S2-1), so the location token is part of the store key, not optional.
    # The type token (ROBA goods vs USLUGE/USLUGA services) is matched
    # case-insensitively, and so is the ".CSV" extension (a branch
    # publishing ".CSV" is still a valid price list). The live site uses
    # "USLUGA" (singular); "USLUGE" is kept for the fixture/guide naming.
    PRICE_FILE_PATTERN = re.compile(
        r"^(?P<branch>\d+)_(?P<location>.+?)_(?P<type>ROBA|USLUGE|USLUGA)_.+"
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
        "barkod",
    ]

    # Not required by NN 101/2026 on every file, so a missing one is a
    # warning, not an abandoned file.
    OPTIONAL_COLUMNS = [
        "marka",
        "neto_kolicina",
        "jedinica_mjere",
        "cijena_za_jedinicu_mjere",
        "poseban_oblik_prodaje",
        "ean_barkod",
    ]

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
            raise CrawlerBlocked(f"{self.CHAIN}: robots.txt disallows {url}")
        return self.fetch_text(url, **kwargs)

    # --- index discovery --------------------------------------------------

    def get_index_page(
        self, html: str, date: datetime.date
    ) -> list[tuple[str, str, datetime.date]]:
        """
        Select the price-list files from a Cjenik index page.

        Only https links on the chain's own host whose file name matches
        PRICE_FILE_PATTERN with a ROBA (goods) type are considered; USLUGE/
        USLUGA (services) files, http:// links, off-host links, other
        documents and links whose date digits are not a real calendar date
        (skipped with a warning, crawler#448 finding) are skipped. Per
        physical location — the branch id plus the location token, the two
        of which the live site needs to tell two locations sharing one
        branch id apart (PR #467 review, S2-1) — the newest file published
        on or before the wanted date wins (date and time from the file
        name).

        Args:
            html: The index page content.
            date: The date for which the price lists are wanted.

        Returns:
            List of (file URL, store identifier, publication date), one
            entry per physical location, ordered by store identifier. The
            store identifier is "<branch-id>-<location token>" and is
            DISTINCT per location, so two locations under one branch id
            yield two entries.

        Raises:
            ValueError: The page carries no recognized price-list links.
        """
        host = urlparse(self.BASE_URL).netloc
        soup = BeautifulSoup(html, "html.parser")
        best: dict[str, tuple[tuple[datetime.date, str], str, datetime.date]] = {}
        for link in soup.select("a[href]"):
            href = str(link["href"]).strip()
            if not href:
                continue
            url = urljoin(self.INDEX_URL, href)
            parsed = urlparse(url)
            if parsed.scheme != "https" or parsed.netloc != host:
                continue
            file_name = unquote(parsed.path.rsplit("/", 1)[-1])
            m = self.PRICE_FILE_PATTERN.match(file_name)
            if m is None:
                continue
            if m.group("type").upper() != "ROBA":
                # Services lists are not goods prices.
                continue
            try:
                published = datetime.date(
                    int(m.group("date")[:4]),
                    int(m.group("date")[4:6]),
                    int(m.group("date")[6:8]),
                )
            except ValueError:
                # Luna finding (crawler#448, PR #467): the pattern matches
                # any 8 digits, but not every 8-digit string is a real
                # calendar date (e.g. month 13). One bad link is skipped
                # with a warning — the same fail-soft style the sibling
                # adapters use for bad rows — so the chain's other valid
                # files are still selected. If nothing valid remains, the
                # ValueError below still marks the chain incomplete.
                logger.warning(
                    f"{self.CHAIN}: skipping {file_name!r}: "
                    f"invalid date {m.group('date')}"
                )
                continue
            if published > date:
                continue
            # S2-1 (PR #467 review): the live site publishes two distinct
            # physical locations under the SAME branch id, so the per-
            # location "best file" dict must be keyed by branch id PLUS
            # location token — keying by the bare branch id collapses the
            # two locations to one entry and silently drops one location's
            # price list.
            store_id = f"{m.group('branch')}-{m.group('location')}"
            key = (published, m.group("time"))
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
        Download the Cjenik index page and select the price-list files.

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
        # Barcode preference (#448): ean_barkod when it carries a valid
        # GTIN, else barkod when it carries one, else empty — the base
        # synthesizes "lepes:<sifra>" (USE_CHAIN_ID_FOR_INVALID_GTIN).
        # A row with more fields than the header puts the extras under the
        # None key (csv's restkey), which the base lowercasing can't handle;
        # drop them rather than lose the whole row.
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
        # Rows the chain publishes without a price (0.00) are not for
        # sale; skipping them keeps them out of the per-row error log.
        # The same rule as Ljekarna Čakovec and Istarske ljekarne (NN
        # schema family).
        if self.parse_price(row.get("maloprodajna_cijena"), required=False) == 0:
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

        The index is fetched once; each location's file is then downloaded
        and parsed. A location file that fails to download or parse — or an
        index with no recognized goods lists — marks the chain incomplete:
        the blocked flag plus CrawlerBlocked, the Ljekarna Čakovec pattern.

        Each store is keyed by a location-aware store id: the branch id and
        the file name's location token ("<branch-id>-<location token>"), so
        the two physical locations the live site publishes under the SAME
        branch id 70300524887 yield two distinct stores (PR #467 review,
        S2-1). The census records three pharmacy rows at two addresses (a
        duplicate headquarters row), so only dispensing locations are mapped
        and the census carries no coordinates: addresses and coordinates
        come from enrichment/stores.csv via get_mapped_store (the append is
        deferred), and lat/lon stay None until then — never fabricated
        (issue #93).

        Args:
            date: The date for which to fetch the price lists.

        Yields:
            Store objects, each with its products.

        Raises:
            CrawlerBlocked: The chain is incomplete: the index or a branch
                file failed, or robots.txt refuses the fetches.
        """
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
                store = self.get_mapped_store(store_id, f"Ljekarne LEPEŠ {store_id}")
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


if __name__ == "__main__":
    logging.basicConfig(level=logging.DEBUG)
    crawler = LepesCrawler()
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
