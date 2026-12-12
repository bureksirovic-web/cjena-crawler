import datetime
import fnmatch
import logging
import re
from urllib.parse import unquote, urljoin, urlsplit
from urllib.robotparser import RobotFileParser

from bs4 import BeautifulSoup, Tag

from crawler.store.models import Product, Store

from .base import BaseCrawler, CrawlerBlocked

logger = logging.getLogger(__name__)


class JagaticCrawler(BaseCrawler):
    """
    Crawler for Ljekarne Jagatić (Zagreb/Karlovac-area pharmacy chain)
    prices.

    Ljekarne Jagatić publish machine-readable daily price lists as CSV
    downloads behind the platform index page
    https://www.pharmacy.hr/cjenik/ (NN 132/2026). The tenant host
    www.ljekarne-jagatic.hr 301-redirects to the platform host for
    /cjenik/, the CSV downloads and robots.txt (measured 2026-12-12;
    the pages are byte-identical and the platform host serves them with
    the default client user agent, so no browser UA is needed), and the
    adapter works against the platform host while accepting links on
    either verified host. The census of 2026-12-06 (issue #434) recorded
    ten pharmacy rows in six towns (Belovar, Gornja Rijeka, Karlovac,
    Radovan, Sesvete, Zagreb); two of those rows are the same address
    (sjedište/jedinica pair at A.Mihanovića 1), so the chain has fewer
    distinct addresses than census rows. Only the published files are
    read; no product pages are scraped.

    The download files carry the publisher's own naming scheme, verified
    byte for byte for the ticket's file on 2026-12-11::

        47025616118_prodavaonica_Srednjaci_14_10000_Zagreb_000000001_ROBA_67_20261211_0745.csv

    The leading digits are the retailer OIB (every new-format basename
    measured on 2026-12-12 carries 47025616118_), "prodavaonica_" marks
    a physical branch, and the trailing ``_ROBA_<seq>_<YYYYMMDD>_<HHMM>``
    is the goods-list sequence and generation timestamp. The ROBA
    sequence changes with every regeneration (59–67 across the nine
    captured dates), so branch identity is the stable stem — the
    normalized street, postcode and city tokens — and the sequence is
    excluded from it; the newest file per stem wins. The trailing token
    of the stem is the publisher's stable branch code (e.g. "000000001",
    "P-43") and is kept as the store ID, leading zeros preserved.

    The index page was captured live on 2026-12-12
    (evidence/jagatic-434/index.html): every table row carries exactly
    one CSV link (plus one XML link, ignored); the old-format files
    (``DD.MM.YYYY`` stamps, 26.11–01.12.2026) and the undated
    ``/cjenik-aktualni/`` links sit outside the dated table and are
    skipped — only dated ROBA files are read. The web shop
    (``internet-trgovina_`` stem) is excluded per the ticket: it is not
    a physical branch. Eleven stems exist, ten physical branches.

    The CSV is UTF-8 with BOM, CRLF, ";" delimited, dot decimal prices,
    and has the ERP shape shared with Ljekarne Srce, Čakovec, Istarske
    ljekarne and Skupnjak: naziv, sifra, marka, neto_kolicina,
    mjerna_jedinica, maloprodajna_cijena, poseban_oblik_prodaje,
    jedinicna_cijena, barkod, ean_barkod, bazna_cijena. Note this chain
    spells the quantity unit "mjerna_jedinica" and the per-unit price
    "jedinicna_cijena" (different from Skupnjak's "jedinica_mjere" and
    "cijena_za_jedinicu_mjere"). "bazna_cijena" is the NN 132/2026 base
    (anchor) price; the header states no reference date, so
    ANCHOR_PRICE_DATE stays None. "poseban_oblik_prodaje" is the NN
    101/2026 sale flag (DA/NE) and is ACTIVE on this chain: 857 of
    7,418 measured rows carry "da". No availability column is published,
    so #509 has nothing to read yet.

    Barcode: the guide (#434) prefers a populated "ean_barkod", then
    "barkod". The base spec list matches on column presence, not value,
    so the preference is applied in parse_csv_row (the Istarske
    pattern). The ean_barkod column measured empty in every row of the
    captured file, so the preference is armed but dormant today.
    "sifra" is a pharmacy-internal code, and some "barkod" values are
    internal codes too (686 of 689 measured values are GTIN-shaped, 600
    pass the EAN checksum), so USE_CHAIN_ID_FOR_INVALID_GTIN exports the
    existing chain SKU whenever the barcode column holds no valid GTIN;
    rows with no barcode get the synthesized jagatic:<sifra> code (base
    contract).

    Rows with a price of 0 or below are not for sale and are skipped; a
    missing or malformed price is rejected in keep_row (logged), so no
    product is ever emitted without a valid price. A file missing a
    required column — the price header among them — is abandoned
    (ValueError from check_columns), never parsed as one column.

    Store identity and address come from the file name: the street
    tokens, the first five-digit token (postcode) and the city token are
    taken as published; a file name without a postcode (Bedenica)
    publishes no postcode, and the empty value stays empty rather than
    guessed. Coordinates are never invented (#93): lat/lon stay None and
    geocoding the published addresses belongs to the deferred
    enrichment step (#464), where the census mismatches are also
    resolved — Karlovac's file name says "Trg hrvatskih branitelja 2"
    while the census says "... 46"; Gornja Rijeka's file name says "Trg
    S. Rubido 3" while the census says "Trg Sidonije Rubido 3";
    Lovrečan's file name carries the town Lovrečan while the census
    town is Radovan (naselje Lovrečan); the census has two rows for
    A.Mihanovića 1 (sjedište/jedinica) while the file name says "Trg
    Antuna Mihanovića 1 Dubec"; and Bedenica has no census row at all.

    Scope per the census: OTC, cosmetics, supplements, Rx.
    """

    CHAIN = "jagatic"
    BASE_URL = "https://www.pharmacy.hr"
    # The tenant host 301-redirects to the platform host (measured
    # 2026-12-12); its CSV links are accepted too.
    TENANT_URL = "https://www.ljekarne-jagatic.hr"
    INDEX_URL = f"{BASE_URL}/cjenik/"

    # The two verified HTTPS hosts. A foreign host, a subdomain or plain
    # HTTP would let an attacker-controlled page supply the CSV that gets
    # crawled, so links outside this set are rejected (the cakovec Luna
    # pattern, widened to the tenant host).
    ALLOWED_HOSTS = {"www.pharmacy.hr", "www.ljekarne-jagatic.hr"}

    # Polite to the retailer: at least one second between requests; the
    # most recent adapters use two.
    REQUEST_DELAY = 2.0

    # Pharmacy-internal identifiers may land in the barcode column; when
    # there is no valid GTIN there, export the chain SKU (base support,
    # #416).
    USE_CHAIN_ID_FOR_INVALID_GTIN = True

    # A goods download link is "/cjenici/<OIB>_prodavaonica_<...>_ROBA_<seq>_<YYYYMMDD>_<HHMM>.csv".
    # The body must start with "prodavaonica_": the web shop stem
    # ("internet-trgovina_...") is not a physical branch and is excluded
    # per the ticket. The old-format files (DD.MM.YYYY stamps) and the
    # undated /cjenik-aktualni/ links carry no ROBA stamp and are
    # skipped; the XML links are ignored (only CSV hrefs are read).
    DOWNLOAD_PATH_PATTERN = re.compile(
        r"^/cjenici/\d+_prodavaonica_.+_ROBA_\d+_\d{8}_\d{4}\.csv$"
    )
    # The branch stem: the stable part of the file name (street, postcode
    # and city tokens plus the branch code), with the changing ROBA
    # sequence and timestamp excluded — branch identity per the ticket.
    STEM_PATTERN = re.compile(
        r"^/cjenici/\d+_(?P<stem>prodavaonica_.+)_ROBA_\d+_\d{8}_\d{4}\.csv$"
    )
    # The generation timestamp at the end of the file name.
    STAMP_PATTERN = re.compile(r"_ROBA_\d+_(\d{8})_(\d{4})\.csv$")
    # A five-digit token in a file name is a postcode.
    ZIPCODE_PATTERN = re.compile(r"^\d{5}$")

    # The chain regenerates its downloads daily; a file dated more than
    # this many days before the requested date is a leftover link, not
    # the current list.
    MAX_STALE_DAYS = 2

    PRICE_MAP = {
        "price": ("maloprodajna_cijena", False),
        "unit_price": ("jedinicna_cijena", False),
        "anchor_price": ("bazna_cijena", False),
    }

    FIELD_MAP = {
        "product": ("naziv", True),
        "product_id": ("sifra", True),
        "brand": ("marka", False),
        "quantity": ("neto_kolicina", False),
        # This chain spells the quantity unit "mjerna_jedinica" (the
        # measured column carries "4,5g", "200ml", "1 par", ...).
        "unit": ("mjerna_jedinica", False),
        # The ean_barkod preference is applied in parse_csv_row (see the
        # class docstring); the barcode field reads the barkod slot.
        "barcode": ("barkod", False),
        # The chain publishes no category.
        "category": ("", False),
    }

    # "poseban_oblik_prodaje" is the NN 101/2026 sale flag (DA/NE); it
    # feeds the fake-sale check (#507). Unlike the Skupnjak sample, this
    # chain publishes it populated: 857 of 7,418 measured rows carry
    # "da", so the sale-price branch is armed and live.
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
        "mjerna_jedinica",
        "jedinicna_cijena",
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

        The published robots.txt carries a UTF-8 BOM (measured
        2026-12-12): the BOM is stripped before parsing, or the first
        line's user-agent rule and every Disallow rule silently stop
        matching. The parser's own matcher is also kept from silently
        letting rules through: it percent-encodes "=" inside Disallow
        patterns but not inside the URL query string (measured), so
        patterns such as "/*query=*" would never match. The raw rules
        are kept and matched as a strict floor alongside the parser
        (see _robots_allow). A robots.txt that cannot be fetched
        publishes no rules and all requests proceed; a 403 on it is an
        upstream refusal and propagates as CrawlerBlocked.
        """
        if self._robots_loaded:
            return
        self._robots_loaded = True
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

    def _robots_allow(self, url: str) -> bool:
        """
        Whether robots.txt (once loaded) allows this URL.

        The verdict is the stricter of the standard parser and a raw
        pattern match on the file's own lines. The parser's matcher
        percent-encodes "=" inside rule patterns but not inside the URL
        query string (measured on CPython), which would silently let
        rules such as "Disallow: /*query=*" through; the raw check
        closes that gap. The raw check covers every User-agent block,
        which is the conservative reading of the published file.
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

        Only links resolving to one of the two verified HTTPS hosts
        (ALLOWED_HOSTS) are accepted: a foreign host, a subdomain or
        plain HTTP would let an attacker-controlled page supply the CSV
        that gets crawled. Among the accepted links, only dated ROBA
        goods files of physical branches ("prodavaonica_" stems) are
        read; the web shop stem, the old-format files and the undated
        links are skipped. Files dated more than MAX_STALE_DAYS before
        ``date`` (or dated in the future) are stale leftovers and are
        rejected; when a branch appears more than once its newest file
        wins (the ROBA sequence is excluded from the branch identity).

        Raises:
            ValueError: If no current goods file is listed.
        """
        soup = BeautifulSoup(html, "html.parser")

        # stem -> (file date, generation time, URL, branch name)
        best: dict[str, tuple[datetime.date, str, str, str]] = {}
        for link in soup.select("a[href]"):
            href = str(link["href"])
            resolved = urljoin(self.INDEX_URL, href)
            parts = urlsplit(resolved)
            host = (parts.hostname or "").lower()
            if parts.scheme != "https" or host not in self.ALLOWED_HOSTS:
                logger.debug(
                    f"Skipping index link not on a verified https host: {href}"
                )
                continue
            path = unquote(parts.path)
            if not self.DOWNLOAD_PATH_PATTERN.match(path):
                logger.debug(f"Skipping non-goods link: {href}")
                continue
            stem = self.STEM_PATTERN.match(path)
            stamp = self.STAMP_PATTERN.search(path)
            assert stem is not None and stamp is not None  # pattern matched above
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
            name = ""
            row = link.find_parent("tr")
            if isinstance(row, Tag):
                first_cell = row.find("td")
                if isinstance(first_cell, Tag):
                    name = first_cell.get_text(strip=True)
            key = stem.group("stem")
            current = best.get(key)
            if current is None or (file_date, stamp.group(2)) > (
                current[0],
                current[1],
            ):
                best[key] = (file_date, stamp.group(2), resolved, name)

        if not best:
            raise ValueError("No Ljekarne Jagatić goods file found on the index page")

        entries = []
        for stem, (file_date, _time, url, name) in sorted(best.items()):
            store = self._make_store(stem, name)
            if store is None:
                continue
            entries.append((url, store, file_date))

        if not entries:
            raise ValueError(
                "No Ljekarne Jagatić goods file with a parsable branch name "
                "found on the index page"
            )
        logger.info(f"Found {len(entries)} Ljekarne Jagatić price list(s)")
        return entries

    def _make_store(self, stem: str, name: str) -> Store | None:
        """
        Build the store for a branch from its file-name stem.

        The stem is the published address: the tokens before the first
        five-digit token are the street, the first five-digit token is
        the postcode, and the last token is the publisher's stable branch
        code (the store ID). When a postcode is present, the city is
        every token after the LAST postcode up to the branch code, so a
        multiword city (e.g. "Gornja Rijeka") keeps all of its tokens and
        a repeated postcode (the real Zagreb–Dubec stem carries "10040"
        twice) does not leak into the city.
        A stem without a postcode (Bedenica) publishes no postcode: the
        city stays the last token when it is not the postcode itself,
        and the empty value stays empty rather than guessed. Coordinates
        are never invented (#93): lat/lon stay None and geocoding belongs
        to the deferred enrichment step (#464).

        Returns:
            The store, or None when the stem carries no branch code.
        """
        tokens = [t for t in stem.split("_") if t.strip()]
        # Drop the "prodavaonica" marker; the rest is the address plus the
        # trailing branch code.
        tokens = tokens[1:] if tokens and tokens[0] == "prodavaonica" else tokens
        if len(tokens) < 2:
            logger.warning(f"Branch stem carries no branch code: {stem}")
            return None
        store_id = tokens[-1]
        rest = tokens[:-1]

        zipcode = ""
        zip_idx = None
        for i, token in enumerate(rest):
            if self.ZIPCODE_PATTERN.match(token):
                zipcode = token
                zip_idx = i
                break

        city = ""
        if zip_idx is not None:
            # A postcode is present: the city is every token after the
            # LAST postcode up to (not including) the branch code, so a
            # multiword city keeps all of its tokens and a repeated
            # postcode does not leak into it. The published postcode
            # stays the FIRST one (`zipcode` above).
            last_zip_idx = zip_idx
            for i in range(zip_idx + 1, len(rest)):
                if self.ZIPCODE_PATTERN.match(rest[i]):
                    last_zip_idx = i
            city = " ".join(rest[last_zip_idx + 1 :])
        elif rest and not self.ZIPCODE_PATTERN.match(rest[-1]) and rest[-1] != zipcode:
            city = rest[-1]

        if zip_idx is not None:
            street_tokens = rest[:zip_idx]
        elif city:
            street_tokens = rest[:-1]
        else:
            street_tokens = rest
        street_address = " ".join(street_tokens)

        return Store(
            chain=self.CHAIN,
            store_id=store_id,
            name=name or f"Ljekarne Jagatić {store_id}",
            store_type="pharmacy",
            city=city,
            street_address=street_address,
            zipcode=zipcode,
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
            logger.error(f"No Ljekarne Jagatić price list: {e}")
            self.blocked = True
            raise CrawlerBlocked(
                f"{self.CHAIN}: no goods file on the index page; chain incomplete"
            ) from e

        for url, store, published in entries:
            if not self._robots_allow(url):
                self.blocked = True
                raise CrawlerBlocked(f"{self.CHAIN}: robots.txt disallows {url}")
            try:
                # UTF-8 with BOM today (measured); utf-8-sig reads the BOM
                # and plain UTF-8 alike. NN 132/2026 fixes the CSV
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

            logger.info(f"Ljekarne Jagatić {store.name}: {len(store.items)} products")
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
        # reads the flag. This chain publishes the flag populated (857 of
        # 7,418 measured rows "da"), so the branch is live.
        if on_special and data.get("special_price") is None:
            data["special_price"] = data["price"]

        return data


if __name__ == "__main__":
    logging.basicConfig(level=logging.DEBUG)
    crawler = JagaticCrawler()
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
            print("No products: no Ljekarne Jagatić branch file could be downloaded.")
        else:
            print(stores[0])
            if stores[0].items:
                print(stores[0].items[0])
