"""
Ljekarne Sv. Kuzma i Damjan (Aromatica) pharmacy price lists
(bureksirovic-web/necesrazbojnice-crawler#451).

The chain publishes its price lists on the public page
https://www.aromatica.hr/objava-cjenika/ ("Objava cjenika"). The page
lists one dated CSV per publication day under the WordPress plugin
"mjdd-sidrena-cijena" archive; every link points at the site root with
the file name percent-encoded in the ``sidrena_cijena_arhiva_name``
query parameter:

    https://www.aromatica.hr/?sidrena_cijena_arhiva_name=<file-name>

where ``<file-name>`` is

    webshop_<registered-address>_<NN>_<seq>_<DD.MM.YYYY>_<HH:MM>.csv

(e.g. ``webshop_Samoborska cesta 145 10000 Zagreb_001_38_11.12.2026_00:05.csv``,
the file the census 2 KB range fetch captured on 2026-12-11). NN 132/2026
requires pharmacies to publish daily price lists of non-prescription
goods; the site serves the published files directly, so no product pages
are scraped.

Coverage decision (parent ruling, 2026-12-12): physical-branch coverage
is the PRIMARY path, webshop-only coverage is acceptable AS A FALLBACK.
The live index (probed 2026-12-12) publishes exactly ONE price list per
day — the webshop file — and no physical-branch files; the fallback
therefore applies. The store is marked ``store_type="webshop"`` (the
Bauhaus/Centar tehnike/Auto Hrvatska pattern) so census and UI can
distinguish it from a physical branch: the Samoborska cesta address in
the file name is the webshop's registered address, NOT a
census-confirmed pharmacy. The census (2026-12-11) lists 4 pharmacy
addresses for the chain (Kaptol 10 and Vlaška 31 in Zagreb, Obala kneza
Braniimira 2d in Zadar, Trnjanska cesta 63 in Zagreb) while the issue
body says "3 pharmacies in census"; none of the four addresses is among
the published file names. No Samoborska-cesta physical branch is
invented; webshop prices are attributed to the chain, and geocoding is
deferred to #464 (only census-confirmed physical addresses are ever
geocoded).

File schema (measured byte-for-byte on the census capture and re-verified
against the live file 2026-12-12): UTF-8 WITH BOM, CRLF line endings,
";" delimited, comma decimal prices, and the header

    id;vrsta;naziv;sku;marka;url;jedinica_mjere;
    cijena_jedinice_mjere;maloprodajna_cijena;
    naziv_posebnog_oblika;sidrena_cijena;sidrena_datum;
    barkod;dostupnost

"maloprodajna_cijena" is the retail price; "sidrena_cijena" is the NN
132/2026 anchor (base) price, published per row together with its
reference date in "sidrena_datum" (e.g. "2.5.2025." — normalized to ISO
by the base parse_anchor_date; the header states no date of its own, so
ANCHOR_PRICE_DATE stays None and the per-row date wins). "dostupnost"
is the NN 101/2026 availability flag (dostupno/nedostupno) and feeds
#509. "naziv_posebnog_oblika" is the NN 101/2026 special-form-of-sale
name; the chain publishes it empty on every measured row, so
special_sale_type stays None (no promotion) and the sale semantics are
armed but dormant. "sku" is the chain's product identifier and is used
as product_id (binding decision): the barcode column "barkod" is
published empty on every measured row, so rows synthesize
"aromatica:<sku>" through USE_CHAIN_ID_FOR_INVALID_GTIN (the #416
mechanism) — an invalid GTIN is never exported, and a valid GTIN that
ever appears in "barkod" is preserved as-is. "marka", "jedinica_mjere",
"cijena_jedinice_mjere" and "id"/"vrsta"/"url" are published empty (or
carry metadata the schema does not need): the base unit_price = price
fallback applies and no value is invented. Rows with a price of 0 are
not for sale and are skipped (the Skupnjak pattern; none appear in the
measured file, but the guard keeps a future 0 from logging a warning per
row). Rows with a missing or malformed price are rejected in keep_row
(logged), so no product is ever emitted without a valid price.

Discovery rules (issue #451 acceptance): files are discovered through
the objava-cjenika index page, never through the hardcoded dated sample.
Query file names are percent-decoded (parse_qs decodes %20 and "+");
links are deduplicated by branch+unit identity (the daily sequence
number is excluded, so a republication of the same day does not create
a second store); files published after the wanted date are skipped; a
link whose date digits are not a real calendar date is skipped with a
warning (the Lepes Luna finding): one bad link must not mark the chain
incomplete while valid files remain. Only on-host HTTPS links are
accepted (foreign host, userinfo, non-default port and path traversal
rejected, fail closed). Per publication identity the newest file
published on or before the wanted date wins; the date and time come
from the file name and are recorded per price (#581), never guessed.

The file name carries no pharmacy name, so the store carries the chain
display name. The registered address IS carried in the file name itself
("Samoborska cesta 145 10000 Zagreb"), so street, postal code and city
are recorded from it as published (Luna FIX, PR #501); a coordinate is
never invented (issue #93), and the geocoding and the staging load are
DEFERRED to tracker issue #464 (the sibling pharmacy adapters krizevci
#439/#487 and krapina #441/#488 merged with the same deferral).

Politeness (issue #451 acceptance): REQUEST_DELAY = 2.0 (>= 1.0),
robots.txt is checked before every fetch and fails closed (403/429/5xx/
network failures disallow everything; a 404 means no rules); the client
carries a descriptive User-Agent. A file that fails to download or
parse — or an index with no recognized price lists — marks the chain
incomplete (blocked flag + CrawlerBlocked, the Čakovec pattern); the
stores yielded before it are kept by crawl_chain. CrawlerBlocked is
propagated, never swallowed per store.
"""

import datetime
import logging
import re
from typing import Generator
from urllib.parse import parse_qs, unquote, urljoin, urlsplit
from urllib.robotparser import RobotFileParser

import httpx
from bs4 import BeautifulSoup

from crawler.store.models import Product, Store

from .base import BaseCrawler, CrawlerBlocked

logger = logging.getLogger(__name__)


class AromaticaCrawler(BaseCrawler):
    """Crawler for Ljekarne Sv. Kuzma i Damjan (Aromatica) prices."""

    CHAIN = "aromatica"
    BASE_URL = "https://www.aromatica.hr"
    INDEX_URL = f"{BASE_URL}/objava-cjenika/"

    # A descriptive User-Agent: the polite-crawl constraint of the ticket
    # (and the site is a small WooCommerce shop, not a WAF-guarded store).
    USER_AGENT = (
        "cjena-hr-crawler/1.0 "
        "(+https://github.com/bureksirovic-web/necesrazbojnice-crawler; "
        "pharmacy price-list research, issue #451)"
    )

    # Polite to the retailer: at least two seconds between requests
    # (the ticket requires >= 1.0; the sibling pharmacy chains use 2.0).
    REQUEST_DELAY = 2.0

    # The barkod column is published empty on every measured row (the
    # chain publishes no EANs yet); when it carries no valid GTIN the
    # row synthesizes "aromatica:<sku>" through the #416 mechanism, so an
    # invalid GTIN is never exported.
    USE_CHAIN_ID_FOR_INVALID_GTIN = True

    # Only the chain's own host is fetched. The index links are all on
    # www.aromatica.hr; a foreign host, a subdomain, userinfo or a
    # non-default port would connect to an unexpected service (the
    # Talan/Krapina pattern).
    ALLOWED_HOSTS = {"www.aromatica.hr"}

    # The file name carries no pharmacy name; the chain display name is
    # used for the store rather than inventing per-store names (#93
    # pattern; the parent decision forbids inventing a physical branch).
    STORE_NAME = "Ljekarne Sv. Kuzma i Damjan"

    # The published file name shape:
    #   webshop_<registered-address>_<NN>_<seq>_<DD.MM.YYYY>_<HH:MM>.csv
    # The branch token is everything before the unit number (NN); the
    # daily sequence number (seq) is excluded from the store identity so
    # a republication does not create a second store. Greedy matching
    # backtracks to the last two numeric groups before the date, so an
    # address ending in a digit still splits correctly.
    FILE_NAME_PATTERN = re.compile(
        r"^(?P<branch>.+)_(?P<unit>\d+)_(?P<seq>\d+)_"
        r"(?P<date>\d{2}\.\d{2}\.\d{4})_(?P<time>\d{2}:\d{2})\.csv$"
    )

    # The registered address inside the published file name (Luna FIX,
    # PR #501): the branch token carries it in the shape
    #   <street> <house number> <five-digit postal code> <city>
    # (e.g. "Samoborska cesta 145 10000 Zagreb" — street "Samoborska
    # cesta 145", postal code "10000", city "Zagreb"). Croatian postal
    # codes are five digits and the street token carries the house
    # number. The "webshop_" prefix is optional (the only published
    # files carry it). Greedy matching backtracks to the LAST five-digit
    # group followed by a non-digit city, so a street ending in a digit
    # still splits correctly (the FILE_NAME_PATTERN lesson).
    ADDRESS_PATTERN = re.compile(
        r"^(?:webshop_)?(?P<street>.+)\s+(?P<zip>\d{5})\s+(?P<city>[^0-9]+)$"
    )

    # The index links carry the file name in this query parameter.
    QUERY_PARAM = "sidrena_cijena_arhiva_name"

    PRICE_MAP = {
        # "maloprodajna_cijena" is the retail price;
        # "cijena_jedinice_mjere" is the published price per unit of
        # measure (empty on every measured row; the base falls it back to
        # the retail price); "sidrena_cijena" is the NN 132/2026 anchor
        # (base) price, published per row.
        "price": ("maloprodajna_cijena", False),
        "unit_price": ("cijena_jedinice_mjere", False),
        "anchor_price": ("sidrena_cijena", False),
    }

    FIELD_MAP = {
        "product": ("naziv", True),
        # "sku" is the chain's product identifier (binding decision);
        # it also feeds the synthesized barcode (see USE_CHAIN_ID...).
        "product_id": ("sku", True),
        "brand": ("marka", False),
        "quantity": ("", False),  # not published, part of the name
        "unit": ("jedinica_mjere", False),
        # The barcode column; empty on every measured row, synthesized
        # by the base (USE_CHAIN_ID_FOR_INVALID_GTIN).
        "barcode": ("barkod", False),
        "category": ("", False),  # not published
        # The NN 101/2026 special-form-of-sale name; empty on every
        # measured row (stays None: no promotion).
        "special_sale_type": ("naziv_posebnog_oblika", False),
        # The per-row anchor reference date ("sidrena_datum", e.g.
        # "2.5.2025."); the base normalizes it to ISO. Optional: a file
        # without it keeps the anchor undated rather than guessed.
        "anchor_price_date": ("sidrena_datum", False),
    }

    BOOL_MAP = {
        # NN 101/2026 availability flag (dostupno/nedostupno); feeds
        # #509. An unrecognized token yields None (absence must not be
        # read as "unavailable").
        "available": ("dostupnost", False),
    }

    # "sku" feeds the synthesized barcode and product_id; losing the
    # column would silently produce synthetic barcodes for every row.
    REQUIRED_COLUMNS = [
        "naziv",
        "sku",
        "maloprodajna_cijena",
        # The anchor price is part of the NN 132/2026 publication (the
        # Krapina pattern requires bazna_cijena likewise); losing the
        # column would silently drop the anchor from every row.
        "sidrena_cijena",
        # The availability flag is the NN 101/2026 column this chain
        # publishes on every measured row.
        "dostupnost",
    ]

    # Not required on every file, so a missing one is a warning, not an
    # abandoned file.
    OPTIONAL_COLUMNS = [
        "id",
        "vrsta",
        "marka",
        "url",
        "jedinica_mjere",
        "cijena_jedinice_mjere",
        "naziv_posebnog_oblika",
        "sidrena_datum",
        "barkod",
    ]

    # No column states the date of the anchor price; the per-row
    # "sidrena_datum" column carries it (and wins in the base).
    ANCHOR_PRICE_DATE = None

    def __init__(self):
        super().__init__()
        # The base client carries no User-Agent; the polite-crawl
        # constraint requires a descriptive one (the Čakovec pattern of
        # setting the header on the client).
        self.client.headers["User-Agent"] = self.USER_AGENT
        # host -> robots parser; None means "no rules, allow all".
        self._robots: dict[str, RobotFileParser | None] = {}

    # -- robots.txt (RFC 9309) ---------------------------------------------

    def fetch_text(
        self,
        url: str,
        encodings: list[str] | None = None,
        prefix: str | None = None,
        attempts: int | None = None,
    ) -> str:
        """
        Download a text file, after checking the host's robots.txt once.

        Raises:
            CrawlerBlocked: The host's robots.txt disallows the URL, or a
                robots.txt fetch failed closed (403/429/5xx/network
                failures disallow everything; a 404 means no rules).
        """
        self._ensure_robots(url)
        if not self._robots_allow(url):
            self.blocked = True
            raise CrawlerBlocked(f"{self.CHAIN}: robots.txt disallows {url}")
        return super().fetch_text(
            url, encodings=encodings, prefix=prefix, attempts=attempts
        )

    def _ensure_robots(self, url: str) -> None:
        """Fetch and parse robots.txt for this host once; cache the result.

        Failure modes are handled asymmetrically, per RFC 9309 and the
        Krapina/Talan pattern: a 404 (or any 4xx except 403 and 429)
        means no rules and allows everything; 403/429/5xx/network
        failures fail closed, so a transient outage never turns into
        allow-all scraping. A 403 on robots.txt is an upstream refusal:
        the base block rule (BLOCKED_STATUS) converts it to
        CrawlerBlocked inside the retry machinery before it can surface
        as an HTTPStatusError here, so the explicit 403/429 check below
        is defence in depth for callers that do surface status errors;
        either path fails closed, and the disallow-all parser makes
        fetch_text raise CrawlerBlocked without fetching the URL.
        """
        parts = urlsplit(url)
        host = parts.netloc
        if host in self._robots:
            return
        robots_url = f"{parts.scheme}://{host}/robots.txt"

        def send() -> httpx.Response | None:
            resp = self.client.get(robots_url)
            if resp.status_code == 404:
                # No rules published: the standard interpretation is
                # allow all (logged, not silent).
                logger.info(
                    f"{self.CHAIN}: robots.txt not published (404); allowing all"
                )
                return None
            resp.raise_for_status()
            return resp

        parser: RobotFileParser | None
        try:
            resp = self._with_retry(robots_url, send)
        except httpx.HTTPStatusError as err:
            status = err.response.status_code
            # 403 is in the fail-closed set (the base block rule): it
            # joins 429/5xx here instead of the allow-all 4xx branch.
            if status < 500 and status not in (403, 429):
                logger.info(
                    f"{self.CHAIN}: robots.txt returned HTTP {status}; allowing all"
                )
                parser = None
            else:
                logger.warning(
                    f"{self.CHAIN}: robots.txt unavailable (HTTP {status}); "
                    "failing closed (disallow all)"
                )
                parser = RobotFileParser()
                parser.parse(["User-agent: *", "Disallow: /"])
        except httpx.HTTPError as exc:
            logger.warning(
                f"{self.CHAIN}: robots.txt unavailable ({exc}); "
                "failing closed (disallow all)"
            )
            parser = RobotFileParser()
            parser.parse(["User-agent: *", "Disallow: /"])
        else:
            if resp is None:
                parser = None
            else:
                # A BOM on the first line would silently stop the first
                # rule from matching (the Jagatić lesson); strip it.
                parser = RobotFileParser()
                parser.parse(resp.text.lstrip("\ufeff").splitlines())
        self._robots[host] = parser

    def _robots_allow(self, url: str) -> bool:
        parser = self._robots.get(urlsplit(url).netloc)
        if parser is None:
            return True
        user_agent = self.client.headers.get("User-Agent") or "*"
        return parser.can_fetch(user_agent, url)

    # -- index --------------------------------------------------------------

    def get_index(self, date: datetime.date) -> list[tuple[str, str, datetime.date]]:
        """
        Download the index page and select the price-list files.

        Returns:
            List of (file URL, store identifier, publication date) tuples.

        Raises:
            ValueError: If no price list for the date is listed.
            CrawlerBlocked: The index download is refused.
        """
        content = self.fetch_text(self.INDEX_URL, encodings=["utf-8-sig"])
        return self.get_index_page(content, date)

    def get_index_page(
        self, html: str, date: datetime.date
    ) -> list[tuple[str, str, datetime.date]]:
        """
        Select the price-list files from the objava-cjenika index page.

        Only links resolving to EXACTLY www.aromatica.hr over HTTPS,
        with no userinfo, no non-default port and no path traversal (the
        raw href, percent-decoded, carries no ".." segment), whose
        ``sidrena_cijena_arhiva_name`` query value is percent-decoded to
        a file name matching FILE_NAME_PATTERN are considered. Per
        publication identity — the branch token plus the unit number,
        with the daily sequence number excluded — the newest file
        published on or before the wanted date wins (date and time from
        the file name); future-dated files are skipped. A link whose
        date digits are not a real calendar date is skipped with a
        warning (the Lepes Luna finding, PR #467): one bad link must not
        mark the chain incomplete while valid files remain. Duplicate
        links (the same file listed twice) are deduplicated by identity.

        Args:
            html: The index page content.
            date: The date for which the price lists are wanted.

        Returns:
            List of (file URL, store identifier, publication date)
            tuples, one entry per publication identity, ordered by store
            identifier.

        Raises:
            ValueError: The page carries no recognized price-list links
                for the date (a format break, not an empty crawl).
        """
        soup = BeautifulSoup(html, "html.parser")

        best: dict[
            tuple[str, str], tuple[tuple[datetime.date, str], str, datetime.date]
        ] = {}
        for link in soup.select("a[href]"):
            # An attribute read types as str | AttributeValueList; the
            # vzz/skupnjak pattern coerces with str().
            href = str(link["href"]).strip()
            if not href:
                continue
            # Path traversal: a ".." segment in the raw href (percent
            # decoding included) escapes the price-list source; the link
            # is rejected before any resolution can normalize it away.
            # Fail closed.
            if ".." in unquote(href).replace("\\", "/").split("/"):
                logger.debug(f"Skipping index link with path traversal: {href}")
                continue
            url = urljoin(self.INDEX_URL, href)
            if not self._is_chain_url(url):
                logger.debug(f"Skipping index link not on the chain host: {href}")
                continue
            parts = urlsplit(url)
            if not parts.query:
                # A link to another page, not to a published file.
                continue
            file_name = self._query_file_name(parts.query)
            if file_name is None:
                logger.debug(f"Skipping index link without a file name: {href}")
                continue
            if not file_name.lower().endswith(".csv"):
                # Not a published CSV (documents, other resources).
                continue
            # Defence in depth: a traversal inside the decoded file name
            # too (the published links keep it in the query value).
            if ".." in file_name.replace("\\", "/").split("/"):
                logger.debug(f"Skipping index link with traversal file name: {href}")
                continue
            m = self.FILE_NAME_PATTERN.match(file_name)
            if m is None:
                # Not a recognized price-list name: skipped, not fetched.
                logger.debug(f"Skipping non-price-list link: {href}")
                continue
            try:
                published = datetime.datetime.strptime(
                    m.group("date"), "%d.%m.%Y"
                ).date()
            except ValueError:
                # The pattern matches any DD.MM.YYYY digits, but not
                # every such string is a real calendar date (month 13).
                # One bad link is skipped with a warning; the chain's
                # other valid files are still selected. If nothing valid
                # remains, the ValueError below still marks the chain
                # incomplete.
                logger.warning(
                    f"{self.CHAIN}: skipping {file_name!r}: invalid date "
                    f"{m.group('date')}"
                )
                continue
            if published > date:
                logger.debug(f"Skipping file published after {date}: {file_name}")
                continue
            branch = m.group("branch")
            unit = m.group("unit")
            # The store identity is the branch token; the unit number is
            # part of the dedup key so a future second unit under the
            # same branch would not collapse into one store.
            identity = (branch, unit)
            key = (published, m.group("time"))
            if identity not in best or key > best[identity][0]:
                best[identity] = (key, url, published)

        if not best:
            raise ValueError(
                f"{self.CHAIN}: no price-list links for {date} in {self.INDEX_URL}"
            )
        return [
            (url, branch, published)
            for (branch, _unit), (_key, url, published) in sorted(best.items())
        ]

    def _query_file_name(self, query: str) -> str | None:
        """The decoded file name a query string carries, or None.

        parse_qs percent-decodes the value (%20 and "+" both become a
        space), which is what the index links publish; the first value
        wins.
        """
        values = parse_qs(query).get(self.QUERY_PARAM)
        if not values:
            return None
        return values[0].strip()

    def _registered_address(self, store_id: str) -> tuple[str, str, str]:
        """(street_address, zipcode, city) from the branch token, or blanks.

        The published file name is
        ``webshop_<registered-address>_<NN>_<seq>_<date>_<time>.csv`` and
        the branch token (the store identifier) carries the registered
        address — "Samoborska cesta 145 10000 Zagreb" on the only
        published file (Luna FIX, PR #501: users see prices with no
        usable location while the file name carries the address). The
        street, the five-digit postal code and the city are read from it
        AS PUBLISHED. A token that does not match the published shape
        keeps the location empty rather than guessed (#93: nothing is
        invented); coordinates stay None regardless — geocoding is
        deferred to #464 (only census-confirmed physical addresses are
        ever geocoded, and this is a webshop's registered address, not a
        census-confirmed pharmacy).
        """
        m = self.ADDRESS_PATTERN.match(store_id)
        if m is None:
            logger.warning(
                f"{self.CHAIN}: {store_id!r} carries no parseable "
                "registered address; the location stays empty"
            )
            return "", "", ""
        return m.group("street"), m.group("zip"), m.group("city")

    def _is_chain_url(self, url: str) -> bool:
        """True when the URL is HTTPS on the chain's own exact host, with
        no userinfo and no port other than the default HTTPS port (443).

        A userinfo (`user[:pass]@`) or a non-default port (`:8443`) would
        make the crawler connect to an unexpected service even on the
        chain's own host (Talan Luna FIX, PR #466); `:443` is the default
        HTTPS port and stays accepted, as does no port at all."""
        parts = urlsplit(url)
        host = (parts.hostname or "").lower()
        if parts.scheme != "https" or host not in self.ALLOWED_HOSTS:
            return False
        if parts.username is not None or parts.password is not None:
            return False
        try:
            port = parts.port
        except ValueError:  # a malformed port is not the default port
            return False
        return port in (None, 443)

    # -- row handling ---------------------------------------------------------

    def keep_row(self, row: dict[str, str]) -> bool:
        # Rows the chain publishes without a price (0,00) are not for
        # sale; skipping them keeps them out of the per-row error log. A
        # missing or malformed price parses as None and is rejected here
        # too (the Talan pattern): the price column is row-optional in the
        # parser, so a None price would otherwise slip past the zero-price
        # check.
        # The row keys arrive in the chain's original casing: parse_csv
        # calls this before parse_csv_row lowercases, while check_columns
        # compares case-folded. Look the price column up case-insensitively
        # so a header change in casing cannot silently drop every row.
        price_value = next(
            (v for k, v in row.items() if k and k.lower() == "maloprodajna_cijena"),
            None,
        )
        price = self.parse_price(price_value, required=False)
        if price is None:
            logger.warning(f"Row has no valid price, skipping: {price_value!r}")
            return False
        if price <= 0:
            # Zero or negative: not for sale (the Skupnjak pattern).
            return False
        return True

    def parse_csv_row(self, row: dict) -> Product:
        """Parse one CSV row.

        A row with more fields than the header puts the extras under the
        None key (csv's restkey), which the base lowercasing can't
        handle; drop them rather than lose the whole row (the Krapina
        pattern). The barcode preference is unnecessary here: the schema
        has a single "barkod" column, empty on every measured row, and
        the base synthesizes "aromatica:<sku>" for it
        (USE_CHAIN_ID_FOR_INVALID_GTIN); a valid GTIN that ever appears
        in "barkod" is preserved as-is by the base.
        """
        row = {k.lower(): v for k, v in row.items() if k is not None}
        return super().parse_csv_row(row)

    # -- store iteration --------------------------------------------------------

    def iter_stores(self, date: datetime.date) -> Generator[Store, None, None]:
        """
        Yield the chain's stores for the date, each one when it is complete.

        The index is fetched once; each published file is then downloaded
        and parsed. A file that fails to download or parse — or an index
        with no recognized price lists — marks the chain incomplete: the
        blocked flag plus CrawlerBlocked, the Čakovec pattern. The stores
        yielded before the failure are kept by crawl_chain. CrawlerBlocked
        is propagated, never swallowed per store.

        The chain currently publishes exactly one price list per day —
        the webshop file (the parent decision of 2026-12-12: physical-
        branch coverage is primary, webshop coverage is the fallback,
        and the live index finds no physical-branch files). The store is
        marked ``store_type="webshop"`` so census and UI can distinguish
        it from a physical branch: the Samoborska cesta address in the
        file name is the webshop's registered address, NOT a
        census-confirmed pharmacy. The registered address IS recorded
        (Luna FIX, PR #501): street, postal code and city are parsed
        from the file name as published, so the prices carry a usable
        location; no coordinate is invented (#93: lat/lon stay None, the
        geocoding and the staging load are deferred to #464, and only
        census-confirmed physical addresses are ever geocoded).

        Args:
            date: The date for which to fetch the price lists.

        Yields:
            Store objects, each with its products.

        Raises:
            CrawlerBlocked: The chain is incomplete: the index or a
                published file failed, or robots.txt refuses the fetches.
        """
        try:
            entries = self.get_index(date)
        except CrawlerBlocked:
            # A blocked index is an upstream refusal, not an empty crawl.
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
                # The published files are UTF-8 WITH BOM, CRLF; the
                # utf-8-sig decoder strips the BOM.
                text = self.fetch_text(url, encodings=["utf-8-sig"])
                # Webshop coverage (the parent decision of 2026-12-12):
                # NOT a fabricated physical branch. The registered
                # address in the published file name ("Samoborska cesta
                # 145 10000 Zagreb") populates the location (Luna FIX,
                # PR #501); no coordinates (deferred to #464; #93: never
                # invented).
                street_address, zipcode, city = self._registered_address(store_id)
                store = Store(
                    chain=self.CHAIN,
                    store_id=store_id,
                    name=self.STORE_NAME,
                    store_type="webshop",
                    city=city,
                    street_address=street_address,
                    zipcode=zipcode,
                    lat=None,
                    lon=None,
                )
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
            file_name = self._query_file_name(urlsplit(url).query)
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
    crawler = AromaticaCrawler()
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
