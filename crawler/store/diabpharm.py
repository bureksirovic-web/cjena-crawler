"""Ljekarne Diabpharm price-list adapter.

Issue bureksirovic-web/necesrazbojnice-crawler#452. The chain publishes one
shared retail price list for all of its units:

    https://ljekarne-diabpharm.hr/?sidrena_cijena_file=csv

UTF-8 with a BOM, ";" delimiter (NN 132/2026), quoted product names, comma
decimal separators, EUR currency. Measured 2026-12-12 (evidence under
``evidence/diabpharm/``): 15 rows, every row EUR, every row
``dostupno``, ``posebni_oblik_prodaje`` empty, per-row anchor date
``2026-09-10`` (``datum_sidrenja``), leading-zero SKUs such as ``0000009``.
The file carries no EAN column and no publication timestamp, so barcodes
are synthesized from the chain SKU (#416 pattern) and ``published_date``
stays unset; the anchor date describes the reference price, not the moment
the file was published.

Robots.txt (measured 2026-12-12) disallows only AI crawlers (AhrefsBot,
Claude-SearchBot, ClaudeBot) on ``/``; our user agent is unrestricted. The
CSV endpoint carries a query string, so the raw-pattern floor from Jagatić
applies: the standard parser percent-encodes "=" inside rule patterns but
not in the URL query, which would silently allow rules such as
``Disallow: /*sidrena_cijena_file=*``.

Store coverage follows the issue's binding decision: the shared list is
assigned only to units confirmed as retail and geocoded.

* ``dugi-dol`` — LJEKARNIČKA JEDINICA 1, Dugi dol 4a, 10000 Zagreb.
  Retail confirmed by the publisher's own /kontakt/ page (retail hours,
  branch phone and e-mail) and by the branch price-list files published on
  /maloprodajni-cjenici/ ("PODRUZNICA-1-ZAGREB-DUGI-DOL-4A"). Geocoded at
  house-number level: the published address resolves to OSM way 170283356
  ("Sveučilišna klinika Vuk Vrhovac, 4A, Dugi dol, 10000 Zagreb",
  house_number=4A). The OSM feature is the clinic building; the publisher's
  /o-nama/ page documents the pharmacy as operating from that address
  (opened 1992 as the clinic's pharmacy), so the building's location is
  the verified point for the published address — not a town centroid (#93).
* ``knin`` — LJEKARNIČKA JEDINICA 2, 22300 Knin. Census-geocoded
  (44.041116, 16.193461); the coordinates reverse-geocode exactly to the
  census's cited OSM node n2688734186 (amenity=pharmacy, "Ljekarne Prima
  Pharme", Knin), validating the pair. The publisher's /kontakt/ page lists
  the same unit ("Šimunovićeva ulica 14, Knin").
* The census's third Zagreb row ("Hodlova 2", ``sjedište``) is the company's
  registered office, not a retail unit: "Hodlova" does not exist in the OSM
  extract, and the publisher's own footer gives the registered office as
  "Ulica Aleksandra Hondla 2/9, 10000 Zagreb" (the census address is a
  corruption of it). It fails closed — no store row, no coordinates (#93).
  Geocoding of the two Zagreb addresses is recorded in
  ``evidence/diabpharm/geocoding.md``; staging-database load is deferred
  to issue #464 (operator-only step).
"""

import copy
import datetime
import fnmatch
import logging
from urllib.parse import urlsplit
from urllib.robotparser import RobotFileParser

from .base import BaseCrawler, CrawlerBlocked
from .models import Product, Store

logger = logging.getLogger(__name__)


class DiabpharmCrawler(BaseCrawler):
    CHAIN = "diabpharm"
    BASE_URL = "https://ljekarne-diabpharm.hr"

    # The one shared retail price list; the query-string endpoint the chain
    # links as "Cjenik sa baznim cijenama (CSV)" on /maloprodajni-cjenici/.
    CSV_URL = f"{BASE_URL}/?sidrena_cijena_file=csv"

    # Descriptive crawler identity (no browser impersonation: the site is
    # a plain WordPress install with no bot wall, measured 2026-12-12).
    USER_AGENT = (
        "cjena-hr-crawler/1.0 "
        "(+https://github.com/bureksirovic-web/necesrazbojnice-crawler; "
        "issue 452)"
    )

    # Polite to the retailer: at least one second between requests.
    REQUEST_DELAY = 1.0

    # "sifra" is a pharmacy-internal code, not a GTIN; the file publishes no
    # EAN column, so export the chain SKU when no barcode is published (the
    # #416 pattern). Leading zeroes are part of the code and must survive.
    USE_CHAIN_ID_FOR_INVALID_GTIN = True

    # The chain publishes the anchor reference date per row
    # ("datum_sidrenja"); no chain-wide reference date is stated.
    ANCHOR_PRICE_DATE = None

    # The verified retail units (see the module docstring for the evidence).
    # The codes are identical to the enrichment/stores.csv "code" values.
    STORE_CODES = ("dugi-dol", "knin")

    # Store names: the chain name as the publisher itself states it
    # (site title, footer and the census "owner" column: "Ljekarne
    # Diabpharm") plus the city each /kontakt/ page publishes for the unit.
    STORE_NAMES = {
        "dugi-dol": "Ljekarne Diabpharm Zagreb",
        "knin": "Ljekarne Diabpharm Knin",
    }

    PRICE_MAP = {
        # "aktualna_cijena" is the current retail price (required); the file
        # has no unit-price column, so unit_price falls back to the price in
        # fix_product_data; "sidrena_cijena" is the NN 132/2026 anchor price.
        "price": ("aktualna_cijena", True),
        "unit_price": ("", False),
        "anchor_price": ("sidrena_cijena", False),
    }

    FIELD_MAP = {
        "product": ("naziv", True),
        "product_id": ("sifra", True),
        "unit": ("jedinica_mjere", False),
        # The chain publishes no brand, quantity, barcode or category.
        "brand": ("", False),
        "quantity": ("", False),
        "barcode": ("", False),
        "category": ("", False),
        # The anchor reference date the chain publishes per row (ISO).
        "anchor_price_date": ("datum_sidrenja", False),
    }

    BOOL_MAP = {
        "available": ("dostupnost", False),
        # The NN 101/2026 sale flag — the same column name Vuković publishes
        # ("posebni_oblik_prodaje", DA/NE). Empty on every measured row, so
        # the branch is armed but dormant; unknown values yield no promotion
        # (fail-safe: never substitute the anchor price for a price).
        "on_special": ("posebni_oblik_prodaje", False),
    }

    # A file missing any of these is a breaking format change and is
    # abandoned, never parsed as one column.
    REQUIRED_COLUMNS = [
        "sifra",
        "naziv",
        "aktualna_cijena",
        "sidrena_cijena",
        "valuta",
    ]

    # Not required on every file, so a missing one is a warning, not an
    # abandoned file.
    OPTIONAL_COLUMNS = [
        "jedinica_mjere",
        "datum_sidrenja",
        "posebni_oblik_prodaje",
        "dostupnost",
    ]

    def __init__(self):
        super().__init__()
        # The base client carries no User-Agent; set the descriptive crawler
        # identity (the cakovec pattern). The site is a plain WordPress
        # install with no bot wall, so no browser UA is needed.
        self.client.headers["User-Agent"] = self.USER_AGENT

        # Robots state: the parser and the raw rule lists are populated
        # together, and only after a successful fetch and parse, so a
        # transient failure leaves the next crawl eligible to retry (the
        # Jagatić premature-assignment fix).
        self._robots: RobotFileParser | None = None
        self._robots_loaded = False
        self._raw_disallows: list[str] = []
        self._raw_allows: list[str] = []
        # One warning per rejected currency value, so a non-EUR outage
        # cannot produce one log line per row.
        self._rejected_currencies: set[str] = set()

    def _ensure_robots(self) -> None:
        """Fetch and parse robots.txt once per run, fail-open on transport
        errors, fail-closed on an explicit block."""
        if self._robots_loaded:
            return
        try:
            text = self.fetch_text(f"{self.BASE_URL}/robots.txt")
        except CrawlerBlocked:
            # The server is actively refusing (e.g. HTTP 403): no further
            # request this run. The base already flagged the block; set it
            # defensively so the incompleteness marker never depends on the
            # raise path.
            self.blocked = True
            raise
        except Exception as exc:
            logger.warning(f"{self.CHAIN}: robots.txt unavailable, allowing all: {exc}")
            # Not loaded: a transient failure must not be cached (#439 rule).
            return

        text = text.lstrip("\ufeff")
        parser = RobotFileParser()
        parser.parse(text.splitlines())

        # Raw rule floor (the Jagatić pattern): the parser percent-encodes
        # "=" inside rule patterns but not inside URL queries, so rules such
        # as "Disallow: /*sidrena_cijena_file=*" would silently pass
        # can_fetch(). The raw floor applies only the rules of the groups
        # that address this crawler's USER_AGENT (PR #500 Luna finding):
        # the live file disallows "/" for AI crawlers only, so collecting
        # every User-agent block would block this crawler even though its
        # user agent is allowed. A group matches when one of its
        # user-agent entries equals, contains or is contained in
        # USER_AGENT (case-insensitive); when no specific group matches,
        # the "*" group applies; when neither exists the file publishes no
        # rules for this crawler (the RFC 9309 group selection).
        groups: list[tuple[list[str], list[str], list[str]]] = []
        current: tuple[list[str], list[str], list[str]] | None = None
        saw_rule = False
        for line in text.splitlines():
            line = line.split("#", 1)[0].strip()
            if not line:
                continue
            key, _sep, value = line.partition(":")
            key = key.strip().lower()
            value = value.strip()
            if key == "user-agent":
                # A user-agent line after rules starts a new group;
                # consecutive user-agent lines extend the current one.
                if current is None or saw_rule:
                    current = ([], [], [])
                    groups.append(current)
                if value:
                    current[0].append(value)
                saw_rule = False
            elif key in ("allow", "disallow"):
                saw_rule = True
                if current is None:
                    # Rules before any user-agent line address no group.
                    continue
                if key == "allow" and value:
                    current[1].append(value)
                elif key == "disallow" and value:
                    current[2].append(value)

        agent = (self.USER_AGENT or "*").lower()
        specific: list[tuple[list[str], list[str], list[str]]] = []
        wildcard: list[tuple[list[str], list[str], list[str]]] = []
        for uas, allows, disallows in groups:
            entries = [u for u in uas if u != "*"]
            if entries and any(
                e.lower() in agent or agent in e.lower() for e in entries
            ):
                specific.append((uas, allows, disallows))
            elif "*" in uas:
                wildcard.append((uas, allows, disallows))
        selected = specific or wildcard

        raw_disallows: list[str] = []
        raw_allows: list[str] = []
        for _uas, allows, disallows in selected:
            raw_allows.extend(allows)
            raw_disallows.extend(disallows)

        # State complete only now: mark loaded last, so a failure above
        # leaves the next crawl eligible to retry.
        self._robots = parser
        self._raw_disallows = raw_disallows
        self._raw_allows = raw_allows
        self._robots_loaded = True

    def _robots_allow(self, url: str) -> bool:
        """Whether robots.txt (once loaded) allows this URL.

        The verdict is the stricter of the standard parser and the raw
        pattern match on the file's own lines (path plus query).
        """
        if self._robots is None:
            return True
        parser_ok = self._robots.can_fetch(self.USER_AGENT or "*", url)

        # Raw floor: the strictest raw verdict for this path. Longer
        # patterns win (robots convention); ties keep the disallow.
        parts = urlsplit(url)
        path = parts.path + (f"?{parts.query}" if parts.query else "")
        raw_allowed = True
        best = 0
        for pattern in self._raw_allows:
            if fnmatch.fnmatchcase(path, pattern) and len(pattern) + 1 > best:
                best = len(pattern) + 1
                raw_allowed = True
        for pattern in self._raw_disallows:
            if fnmatch.fnmatchcase(path, pattern) and len(pattern) + 1 >= best:
                best = len(pattern) + 1
                raw_allowed = False

        return parser_ok and raw_allowed

    def parse_csv(self, content: str, delimiter: str = ";") -> list[Product]:
        """Parse the shared CSV, stripping a UTF-8 BOM first.

        The BOM would otherwise glue itself to the first header name and
        fail the required-column check; ``utf-8-sig`` fetching already
        strips it, this is the defensive second layer (the Vuković rule).
        """
        return super().parse_csv(content.lstrip("\ufeff"), delimiter=delimiter)

    def keep_row(self, row: dict[str, str]) -> bool:
        """A row is kept only with a valid positive price in the published
        currency.

        Rows with a missing, malformed, non-finite or nonpositive current
        price are rejected (logged by the price parse); rows whose "valuta"
        is not the published EUR representation — including an empty value —
        fail closed with a diagnostic (issue #452 edge cases). Unavailable
        products carrying a valid price are kept; their availability flag is
        preserved.
        """
        try:
            price = self.parse_price(row.get("aktualna_cijena"), required=True)
        except (ValueError, TypeError):
            return False
        if price is None or price <= 0:
            return False

        valuta = (row.get("valuta") or "").strip().upper()
        if valuta != "EUR":
            if valuta not in self._rejected_currencies:
                self._rejected_currencies.add(valuta)
                logger.warning(
                    f"{self.CHAIN}: rejecting rows with currency {valuta!r}; "
                    "the chain publishes EUR only"
                )
            return False
        return True

    def fix_product_data(self, data: dict) -> dict:
        on_special = data.pop("on_special", None)
        data = super().fix_product_data(data)

        # One price column plus a DA/NE flag: on sale rows the published
        # price is the sale price, and the regular price is not published.
        # Storing the price as both regular and special keeps sale rows in
        # the neutral NO_DISCOUNT state unless a reference contradicts the
        # claim (issue #37). The chain publishes the flag empty on every
        # measured row, so this branch is armed but dormant.
        if on_special and data.get("special_price") is None:
            data["special_price"] = data["price"]

        return data

    def iter_stores(self, date: datetime.date):
        """Yield the chain's verified retail stores for the date.

        The shared CSV is downloaded and parsed once per crawl; every
        verified store receives its own independent (deep-copied) product
        collection. A download failure, an invalid schema or zero usable
        products marks the chain incomplete (blocked flag + CrawlerBlocked,
        the Čakovec rule). The date argument is ignored: the shared file is
        the chain's current published list.

        Args:
            date: The date to crawl for (the file is "latest"; the date
                selects nothing)

        Yields:
            Store objects with items populated

        Raises:
            CrawlerBlocked: On a robots.txt exclusion, a failed download or
                parse, or an empty/unusable file
        """
        # The blocked flag describes the current run: reset it so a second
        # call on the same instance is not refused by the previous run's
        # block (the base refuses requests once blocked).
        self.blocked = False
        self._ensure_robots()

        # Permission for the exact CSV URL, query string included (the raw
        # floor covers query-specific Disallow rules).
        if not self._robots_allow(self.CSV_URL):
            self.blocked = True
            raise CrawlerBlocked(f"{self.CHAIN}: robots.txt disallows {self.CSV_URL}")

        try:
            # UTF-8 with a BOM today; utf-8-sig also reads a file without
            # one. NN 132/2026 fixes the CSV delimiter to ";".
            text = self.fetch_text(self.CSV_URL, encodings=["utf-8-sig"])
        except CrawlerBlocked:
            self.blocked = True
            raise
        except Exception as e:
            # A download error is not a silent gap (the Čakovec rule): the
            # run is incomplete instead.
            logger.error(f"Failed to download {self.CSV_URL}: {e}", exc_info=True)
            self.blocked = True
            raise CrawlerBlocked(
                f"{self.CHAIN}: {self.CSV_URL} failed to download; chain incomplete"
            ) from e

        try:
            products = self.parse_csv(text, delimiter=";")
        except CrawlerBlocked:
            self.blocked = True
            raise
        except Exception as e:
            # A malformed file is not a silent gap (the Čakovec rule): the
            # run is incomplete instead.
            logger.error(f"Failed to parse {self.CSV_URL}: {e}", exc_info=True)
            self.blocked = True
            raise CrawlerBlocked(
                f"{self.CHAIN}: {self.CSV_URL} failed to parse; chain incomplete"
            ) from e

        if not products:
            # An empty or entirely rejected file is not a silent gap either:
            # the run is incomplete.
            logger.error(
                f"{self.CSV_URL} published no usable products; chain incomplete"
            )
            self.blocked = True
            raise CrawlerBlocked(
                f"{self.CHAIN}: {self.CSV_URL} published no usable products; chain incomplete"
            )

        for code in self.STORE_CODES:
            store = self.get_mapped_store(code, self.STORE_NAMES[code])
            # Independent collections per store: one shared list, but the
            # writer and any downstream processing must not see one store's
            # mutation in another's (the guide's deep-copy requirement).
            store.items = [copy.deepcopy(product) for product in products]

            # Per-price provenance (#581): the exact shared CSV URL. The
            # endpoint publishes no filename, so source_file stays unset,
            # and the anchor date is not a publication date, so
            # published_date stays unset.
            for product in store.items:
                product.source_url = self.CSV_URL

            logger.info(f"{store.name}: {len(store.items)} products")
            yield store

    def get_all_products(self, date: datetime.date) -> list[Store]:
        """All stores for the date, for tests and __main__ blocks."""
        return list(self.iter_stores(date))


if __name__ == "__main__":
    logging.basicConfig(level=logging.DEBUG)
    crawler = DiabpharmCrawler()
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
