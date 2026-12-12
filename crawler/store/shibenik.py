import datetime
import fnmatch
import logging
import re
from urllib.parse import unquote, urljoin, urlsplit
from urllib.robotparser import RobotFileParser

from bs4 import BeautifulSoup

from common.barcodes import is_valid_ean

from crawler.store.models import Product, Store

from .base import BaseCrawler, CrawlerBlocked

logger = logging.getLogger(__name__)


class SibenikCrawler(BaseCrawler):
    """
    Crawler for Ljekarna Šibenik (Šibenik-area pharmacy chain) prices.

    The chain publishes one price-list CSV per physical branch under
    https://ljekarna-sibenik.hr/cijene/ (NN 132/2026), listed by the
    WordPress "Cjenici" index page at https://ljekarna-sibenik.hr/cjenici/
    (one letter apart; /cijene/ as a directory is 403, directory listing
    disabled). The index lists, per branch, dated goods files named
    "<OIB>_<STEM>_ROBA_<seq>_<YYYYMMDD>_<HHMM>.CSV"; the _USLUGA_
    (service) files, the XML links and the old-format files without a
    ROBA stamp are skipped. Only the newest goods file per branch is
    read (a stale or future-dated file is a leftover link, rejected);
    when a branch appears more than once its newest file wins.

    Eight physical branches publish goods files (Baldekin, Centrala,
    Pirovac, Primošten, Skradin, Tisno, Varoš, Vodice); the census
    holds nine pharmacy rows but one is a duplicate of the Baldekin
    address (sjedište/jedinica pair) and no ninth branch file exists —
    a ninth branch is never fabricated (issue #435).

    Barcode rule: prefer a VALID "ean_barkod", then "barkod", else the
    synthesized shibenik:<sifra> code (measured on the live file: 57
    rows carry a differing pair, e.g. barkod "9355A" invalid against
    ean_barkod "3837000026603" valid — the value-based preference is
    required; the Istarske/Zadar/Vuković pattern). Pharmacy-internal
    identifiers may land in the barcode column; when there is no valid
    GTIN there, the chain SKU is exported (#416).

    The stem is the published address: the leading token is the branch
    name, the trailing token the publisher's stable branch code (the
    store ID), and the middle tokens the hyphen-separated street,
    postcode and city. Coordinates are never invented (#93): lat/lon
    stay None and geocoding plus the first staging load belong to the
    deferred enrichment step (#464). Census mismatches are documented
    there too: the Centrala file name carries postcode 20000 (Zagreb's
    range) while the census places Centrala in Šibenik 22000 — the
    issue #435 decision is 22000; the Skradin stem says "OBALA-BANA-
    SUBICA-2" while the census says "Obala P. Šubića 22"; the Primošten
    stem says "GRGURA-NINSKOG-22" while the census says "G. Ninskog";
    the Varoš stem says "K-ZVONIMIRA-40" while the census says "Kralja
    Zvonimira 32"; the Tisno stem says "ISTOCNA-GOMILICA-3A" while the
    census says "Istočna gomilica 6".

    Scope per the census: OTC, cosmetics, supplements, Rx.
    """

    CHAIN = "shibenik"
    BASE_URL = "https://ljekarna-sibenik.hr"
    # The index that lists the price files is the WordPress "Cjenici"
    # page at /cjenici/ (measured 2026-12-12, HTTP 200). The price files
    # themselves live under /cijene/ (HTTP 200 individually); /cijene/
    # as a directory returns 403 because directory listing is disabled,
    # so it is NOT the index. The two paths differ by one letter.
    INDEX_URL = f"{BASE_URL}/cjenici/"

    # The single verified HTTPS host. A foreign host, a subdomain or
    # plain HTTP would let an attacker-controlled page supply the CSV
    # that gets crawled, so links outside this set are rejected (the
    # cakovec Luna / jagatic pattern). The live page also links
    # cookiedatabase.org (consent), which this rejects.
    ALLOWED_HOSTS = {"ljekarna-sibenik.hr"}

    # Polite to the retailer: at least one second between requests; the
    # most recent adapters use two (the ticket floor is 1s).
    REQUEST_DELAY = 2.0

    # Pharmacy-internal identifiers may land in the barcode column; when
    # there is no valid GTIN there, export the chain SKU (base support,
    # #416).
    USE_CHAIN_ID_FOR_INVALID_GTIN = True

    # A goods download link is "/cijene/<OIB>_<STEM>_ROBA_<seq>_<YYYYMMDD>
    # _<HHMM>.CSV". The live links carry an uppercase ".CSV" extension,
    # so the pattern is case-insensitive. The _USLUGA_ service files,
    # the old-format files (no ROBA stamp) and the XML links carry no
    # ROBA stamp and are skipped (the jagatic pattern). One pattern
    # captures the branch stem (the stable part: branch name, published
    # address and branch code), the ROBA sequence (a tiebreaker between
    # same-stamp re-uploads) and the generation date and time.
    DOWNLOAD_PATH_PATTERN = re.compile(
        r"^/cijene/\d+_(?P<stem>.+)_ROBA_(?P<seq>\d+)_(?P<date>\d{8})_(?P<time>\d{4})\.csv$",
        re.IGNORECASE,
    )
    # A five-digit token in a file name is a postcode.
    ZIPCODE_PATTERN = re.compile(r"^\d{5}$")

    # The chain publishes its lists in bursts of consecutive days; a
    # file dated more than this many days before the requested date is
    # a leftover link, not the current list (the jagatic pattern).
    MAX_STALE_DAYS = 2

    # The branch display names, exactly as the live index page publishes
    # them in its per-branch section headings (captured 2026-12-12,
    # evidence/shibenik-435/index.html). The stem tokens are the
    # upper-case, diacritic-free forms; the published names carry the
    # diacritics.
    BRANCH_NAMES = {
        "BALDEKIN": "Ljekarna Baldekin",
        "CENTRALA": "Ljekarna Centrala",
        "PIROVAC": "Ljekarna Pirovac",
        "PRIMOSTEN": "Ljekarna Primošten",
        "SKRADIN": "Ljekarna Skradin",
        "TISNO": "Ljekarna Tisno",
        "VAROS": "Ljekarna Varoš",
        "VODICE": "Ljekarna Vodice",
    }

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
        # This chain spells the quantity unit "jedinica_mjere" (the
        # Čakovec files spell it "mjerna_jedinica").
        "unit": ("jedinica_mjere", False),
        # The ean_barkod preference is applied in parse_csv_row (see the
        # class docstring); the barcode field reads the barkod slot.
        "barcode": ("barkod", False),
        # The chain publishes no category.
        "category": ("", False),
    }

    # "poseban_oblik_prodaje" is the NN 101/2026 sale flag (DA/NE); it
    # feeds the fake-sale check (#507). Measured on the Centrala file
    # (2026-12-12): the column is published but empty everywhere, so
    # the sale-price branch is armed but dormant for this chain.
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
        # at least one of the two columns exists (the jagatic pattern).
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
        self._raw_disallows: list[str] = []
        self._raw_allows: list[str] = []

    # --- robots.txt ------------------------------------------------------

    def _ensure_robots(self) -> None:
        """
        Fetch and parse robots.txt once for this run.

        A BOM is stripped before parsing (the jagatic pattern), and the
        raw Disallow/Allow rules are kept and matched as a strict floor
        alongside the parser (see _robots_allow). A robots.txt that
        cannot be fetched publishes no rules and all requests proceed;
        a 403 on it is an upstream refusal and propagates as
        CrawlerBlocked.

        A failed fetch stays retryable (the vukovic pattern, PR #477):
        the "loaded" flag is set only after a successful fetch and
        parse, so a later call on the same instance re-attempts
        robots.txt instead of proceeding fail-open forever on a cached
        failure.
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
        text = text.lstrip("\ufeff")
        parser = RobotFileParser()
        parser.parse(text.splitlines())
        self._robots = parser
        self._raw_disallows = []
        self._raw_allows = []
        for line in text.splitlines():
            line = line.split("#", 1)[0].strip()
            if not line:
                continue
            key, _sep, value = line.partition(":")
            value = value.strip()
            if key.lower() == "disallow" and value:
                self._raw_disallows.append(value)
            elif key.lower() == "allow" and value:
                self._raw_allows.append(value)
        # Set only after a successful fetch AND parse: a failed fetch
        # above returns early and stays retryable (the vukovic pattern).
        self._robots_loaded = True

    def _robots_allow(self, url: str) -> bool:
        """
        Whether robots.txt (once loaded) allows this URL.

        The verdict is the stricter of the standard parser and a raw
        pattern match on the file's own lines. The parser's matcher
        percent-encodes "=" inside rule patterns but not inside the URL
        query string (measured on CPython), which would silently let
        rules such as "Disallow: /*query=*" through; the raw check
        closes that gap. The raw check covers every User-agent block,
        which is the conservative reading of the published file (the
        jagatic pattern).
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

    # --- index page ------------------------------------------------------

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

    def _is_chain_url(self, url: str) -> bool:
        """True when the URL is HTTPS on the chain's own exact host, with
        no userinfo and no port other than the default HTTPS port (443).

        A userinfo (`user[:pass]@`) or a non-default port (`:8443`) would
        make the crawler connect to an unexpected service even on the
        chain's own host (the krapina `_is_chain_url` pattern; Luna FIX
        round 2 on PR #493); `:443` is the default HTTPS port and stays
        accepted, as does no port at all. A malformed port is rejected
        (it is not the default port)."""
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

    def get_index_page(
        self, html: str, date: datetime.date
    ) -> list[tuple[str, Store, datetime.date]]:
        """
        Return (download URL, store, publication date) for each branch.

        Only links resolving to the verified HTTPS host (ALLOWED_HOSTS)
        are accepted: a foreign host, a subdomain, plain HTTP, userinfo
        (`user[:pass]@`) or a non-default port (e.g. `:8443`) would let
        an attacker-controlled page supply the CSV that gets crawled. Among the accepted links, only dated ROBA goods files
        are read; the _USLUGA_ service files, the old-format files and
        the XML links are skipped. Files dated more than MAX_STALE_DAYS
        before ``date`` (or dated in the future) are stale leftovers and
        are rejected; when a branch appears more than once its newest
        file wins (the ROBA sequence is excluded from the branch
        identity).

        Raises:
            ValueError: If no current goods file is listed.
        """
        soup = BeautifulSoup(html, "html.parser")

        # stem -> (file date, generation time, ROBA sequence, URL). The
        # sequence breaks a full date+time tie (a re-upload of the same
        # stamp); the newest file wins.
        best: dict[str, tuple[datetime.date, str, int, str]] = {}
        for link in soup.select("a[href]"):
            href = str(link["href"])
            resolved = urljoin(self.INDEX_URL, href)
            if not self._is_chain_url(resolved):
                logger.debug(
                    f"Skipping index link not on a verified https host "
                    f"(foreign host, subdomain, userinfo, non-default port "
                    f"or plain http): {href}"
                )
                continue
            parts = urlsplit(resolved)
            path = unquote(parts.path)
            match = self.DOWNLOAD_PATH_PATTERN.match(path)
            if match is None:
                logger.debug(f"Skipping non-goods link: {href}")
                continue
            digits = match.group("date")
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
            seq = int(match.group("seq"))
            key = match.group("stem")
            current = best.get(key)
            stamp_key = (file_date, match.group("time"), seq)
            if current is None or stamp_key > current[:3]:
                best[key] = (*stamp_key, resolved)

        if not best:
            raise ValueError("No Ljekarna Šibenik goods file found on the index page")

        entries = []
        for stem, (_date, _time, _seq, url) in sorted(best.items()):
            store = self._make_store(stem)
            if store is None:
                continue
            entries.append((url, store, best[stem][0]))
        if not entries:
            raise ValueError("No Ljekarna Šibenik goods file found on the index page")
        return entries

    def _make_store(self, stem: str) -> Store | None:
        """
        Build the store for a branch from its file-name stem.

        The stem is the published address: the leading token is the
        branch name, the trailing token the publisher's stable branch
        code (the store ID), and the middle tokens the hyphen-separated
        street, postcode and city. The city is the last address token;
        the street is every token before the first repeat of the city
        name (and before the postcode, so a repeated city token does
        not leak into the street — the Varoš stem carries "22000"
        between street and city). A stem without a postcode (Pirovac,
        Primošten, Skradin, Tisno, Vodice) publishes no postcode: the
        empty value stays empty rather than guessed.

        The Centrala postcode is corrected to 22000: the file name
        carries 20000 (Zagreb's range) while the census places Centrala
        in Šibenik 22000 (issue #435 decision; the census row is the
        published store address, the file name a publisher typo).

        Coordinates are never invented (#93): lat/lon stay None and
        geocoding belongs to the deferred enrichment step (#464).

        Returns:
            The store, or None when the stem carries no branch code.
        """
        tokens = [t for t in stem.split("_") if t.strip()]
        if len(tokens) < 2:
            logger.warning(f"Branch stem carries no branch code: {stem}")
            return None
        store_id = tokens[-1]
        branch = tokens[0]
        address_tokens: list[str] = []
        for token in tokens[1:-1]:
            address_tokens.extend(part for part in token.split("-") if part)
        if not address_tokens:
            logger.warning(f"Branch stem carries no address: {stem}")
            return None

        zipcode = ""
        zip_idx = None
        for i, token in enumerate(address_tokens):
            if self.ZIPCODE_PATTERN.match(token):
                zipcode = token
                zip_idx = i
                break

        last = address_tokens[-1]
        city = "" if self.ZIPCODE_PATTERN.match(last) else last

        # The street ends before the first repeat of the city token and
        # before the postcode, whichever comes first.
        street_end = len(address_tokens)
        if zip_idx is not None:
            street_end = min(street_end, zip_idx)
        if city:
            for i, token in enumerate(address_tokens):
                if token == city:
                    street_end = min(street_end, i)
                    break
        street = "-".join(address_tokens[:street_end])

        # Issue #435 decision: Centrala's published postcode 20000 is
        # Zagreb's range; the census places it in Šibenik 22000.
        if zipcode == "20000" and city == "SIBENIK":
            zipcode = "22000"

        name = self.BRANCH_NAMES.get(branch, f"Ljekarna {branch.title()}")
        return Store(
            chain=self.CHAIN,
            store_id=store_id,
            name=name,
            store_type="pharmacy",
            city=city,
            street_address=street,
            zipcode=zipcode,
            lat=None,  # never invented (#93); geocoding deferred to #464
            lon=None,
        )

    # --- crawl -----------------------------------------------------------

    def iter_stores(self, date: datetime.date):
        """
        Yield the chain's stores for the date, each one when it is complete.

        A branch whose file cannot be downloaded or parsed marks the
        chain incomplete (the cakovec pattern): the blocked flag is set
        and CrawlerBlocked raised; the stores yielded before it are kept
        by crawl_chain. A file that parses to zero products is likewise
        a format break, not a normal gap (issue #435).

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
            logger.error(f"No Ljekarna Šibenik price list: {e}")
            self.blocked = True
            raise CrawlerBlocked(
                f"{self.CHAIN}: no goods file on the index page; chain incomplete"
            ) from e

        for url, store, published in entries:
            if not self._robots_allow(url):
                self.blocked = True
                raise CrawlerBlocked(f"{self.CHAIN}: robots.txt disallows {url}")
            try:
                # UTF-8 without BOM today (measured); utf-8-sig reads the
                # BOM and plain UTF-8 alike. NN 132/2026 fixes the CSV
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

            if not store.items:
                # An empty parsed file is a format break, not a branch
                # without products (issue #435).
                logger.error(f"Parsed file yielded no products: {url}")
                self.blocked = True
                raise CrawlerBlocked(
                    f"{self.CHAIN}: {url} parsed to zero products; chain incomplete"
                )

            # Per-price provenance (#581): the file's publication date
            # and URL are stated by the index/file name, never guessed.
            for product in store.items:
                product.published_date = published
                product.source_file = urlsplit(url).path.rsplit("/", 1)[-1] or None
                product.source_url = url

            logger.info(f"Ljekarna Šibenik {store.name}: {len(store.items)} products")
            yield store

    def get_all_products(self, date: datetime.date) -> list[Store]:
        """All stores for the date, for tests and __main__ blocks."""
        return list(self.iter_stores(date))

    # --- row parsing -----------------------------------------------------

    def parse_csv_row(self, row: dict) -> Product:
        """
        Parse one CSV row, applying the barcode preference.

        Ticket rule: prefer a VALID "ean_barkod", then "barkod", else
        the synthesized shibenik:<sifra> code. The preference is
        value-based and applied here because the base spec list matches
        on column presence, not value (the Istarske/Zadar/Vuković
        pattern); the base then clears anything that is not a valid GTIN
        and, with USE_CHAIN_ID_FOR_INVALID_GTIN, exports the chain
        product ID. Rows with more fields than the header put the extras
        under the None key (csv's restkey), which the base lowercasing
        can't handle; they are dropped rather than losing the whole row.

        Args:
            row: DictReader row mapping column names to values

        Returns:
            Parsed Product
        """
        row = {k.lower(): v for k, v in row.items() if k is not None}
        # Quote-stripped first: a value that is only quotes carries no
        # barcode.
        ean = (row.get("ean_barkod") or "").replace('"', "").replace("'", "").strip()
        barkod = (row.get("barkod") or "").replace('"', "").replace("'", "").strip()
        if is_valid_ean(ean):
            chosen = ean
        elif is_valid_ean(barkod):
            chosen = barkod
        else:
            # Both empty or invalid: the base clears invalid GTINs and
            # synthesizes shibenik:<sifra> (USE_CHAIN_ID_FOR_INVALID_GTIN).
            chosen = ean or barkod
        row["barkod"] = chosen
        return super().parse_csv_row(row)

    def keep_row(self, row: dict[str, str]) -> bool:
        """
        A row is a product to keep only if it carries a valid positive price.

        Rows with a price of 0 or below are not for sale; a missing or
        malformed price is rejected here (logged), so no product is ever
        emitted without a valid price (the jagatic pattern; measured on
        the Centrala file: 5 rows carry 0.00).

        Args:
            row: The row as read, keyed by the column names in the file

        Returns:
            True to parse the row, False to skip it
        """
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
        # reads the flag. Measured on the Centrala file the flag column
        # is published but empty, so the branch is armed but dormant.
        if on_special and data.get("special_price") is None:
            data["special_price"] = data["price"]

        return data


if __name__ == "__main__":
    logging.basicConfig(level=logging.DEBUG)
    crawler = SibenikCrawler()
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
            print("No products: no Ljekarna Šibenik branch file could be downloaded.")
        else:
            print(stores[0])
            if stores[0].items:
                print(stores[0].items[0])
