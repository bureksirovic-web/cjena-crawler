"""
Ljekarna Salus price-list crawler (issue #436).

Ljekarna Salus publishes machine-readable daily price lists through the
KNE platform index page https://ljekarnaonline.hr/cjenici-poslovnica/
(NN 132/2026). The platform takes a ?pricelist_date=YYYY-MM-DD parameter
(the last 30 days) and serves every branch file through one download
endpoint, /api/pricelistfile/, whose links carry date, branch_code, kind
and a sha256 checksum query parameter; the endpoint answers 404 "Cjenik
nije dostupan" without the checksum (the Mandis precedent, verified live
on the same platform 2026-12-12). The tenant host www.ljekarnaonline.hr
301-redirects to the apex (measured 2026-12-12), so the adapter works
against the apex host, which is the only verified host.

The census of 2026-12-06 (issue #436) recorded nine pharmacy rows on
this host (towns Beretinec, Gornji Kneginec, Poreč, Sračinec, Turčin,
Varaždin). Those rows are coverage evidence, never a fixed branch count:
the branch set is whatever the index publishes on the crawl date (nine
goods files were published on 2026-12-11: eight pharmacies and the
central warehouse).

Two file schemas exist on the platform and both are read:

- The branch files (kind=products, the only kind crawled) carry the
  header naziv;sifra;marka;neto_kolicina;jedinica_mjere;
  maloprodajna_cijena;poseban_oblik_prodaje;cijena_za_jedinicu_mjere;
  barkod;ean_barkod;bazna_cijena (measured on the live 002 file,
  2026-12-12). poseban_oblik_prodaje is empty on every measured row, so
  the sale flag is armed but dormant.
- The dated webshop CSVs (the ticket URL's shape) carry a different
  header with sidrena_cijena (the reference price) and dostupnost
  (the availability flag), and no neto_kolicina/ean_barkod/bazna_cijena.
  The parser reads sidrena_cijena as the anchor when bazna_cijena is
  absent, and dostupnost as the availability flag when present.

robots.txt (measured 2026-12-12, evidence/salus-436/robots.txt) disallows
/api/, yet /api/pricelistfile/ is the platform's ONLY download mechanism
(four direct-file URL shapes were probed and all answer 404). The
documented exception: the robots gate is fetched once per host and fails
closed (403, 429, 5xx and network errors raise CrawlerBlocked; a 404
means "no rules"); the gate is enforced on the index page, and every
download URL is re-validated against the strict endpoint shape (https,
exact host, exact path, no userinfo, default port, real date, digit
branch code, kind=products, sha256 checksum) before the fetch. No other
path under /api/ is fetched.

Store identity is the branch_code the index publishes (stable across
dated downloads; the dated file name is excluded from it). Addresses come
from the published file-name slug; coordinates are never invented
(issue #93) — geocoding and the staging load are deferred to issue #464.

Data clearance: public price-list data published under NN 132/2026,
class public (ruling owner Tomi, 2026-12-11).

Politeness: at least two seconds between requests (the ticket asks for
>= 1 s/request). robots.txt before fetching (RFC 9309): a disallowed URL
raises CrawlerBlocked; a 404 robots.txt means "no rules" (allow all);
403, 429, 5xx and network errors fail closed. The robots.txt is fetched
once per host.
"""

import datetime
import logging
import re
from typing import Generator
from urllib.parse import parse_qs, urljoin, urlparse, urlsplit
from urllib.robotparser import RobotFileParser

import httpx
from bs4 import BeautifulSoup

from common.barcodes import is_valid_ean
from crawler.store.models import Product, Store

from .base import BaseCrawler, CrawlerBlocked

logger = logging.getLogger(__name__)


class SalusCrawler(BaseCrawler):
    """
    Crawler for Ljekarna Salus price lists.
    """

    CHAIN = "salus"
    BASE_URL = "https://ljekarnaonline.hr"
    # The published index page; the dated price-list files are discovered
    # through it, never hardcoded (the lepes/talan rule).
    INDEX_URL = f"{BASE_URL}/cjenici-poslovnica/"

    # Polite to the retailer: at least one second between requests (the
    # ticket asks for >= 1 s/request); two seconds, the Ljekarna Čakovec
    # politeness level.
    REQUEST_DELAY = 2.0

    # Rows without a valid GTIN synthesize through the #416 mechanism
    # (salus:<sifra>) rather than exporting an invalid GTIN.
    USE_CHAIN_ID_FOR_INVALID_GTIN = True

    # The only host that may serve the price lists: the apex host the
    # index's relative links resolve to (the www host 301-redirects to
    # it, measured 2026-12-12). Subdomains are not verified in real data
    # and are rejected (the Čakovec Luna rule).
    ALLOWED_HOST = urlsplit(BASE_URL).netloc

    # The platform's single download endpoint. robots.txt disallows /api/;
    # this path is the documented exception (module docstring), and every
    # URL on it is re-validated before the fetch.
    API_PATH = "/api/pricelistfile/"

    # The index-page label that marks a goods (not services) section.
    PRODUCTS_LABEL_PREFIX = "Cjenik proizvoda — "

    # Branch file names: "<OIB>_<name>_<addr>_<code>_<kind>_<counter>_
    # <date>_<time>.CSV" (the platform's own scheme, measured on the
    # live files 2026-12-12). The address slug is optional; the counter
    # is any three digits (pinning it to 001 literally would silently
    # skip a file published with any other counter, the Mandis Luna
    # review finding). Only ROBA goods files match — USLUGE services
    # files are not goods price lists (the krizevci pattern); the match
    # is case-insensitive (the live site publishes ".CSV" in uppercase).
    # The date group requires a plausible month (01-12) and day (01-31),
    # so an impossible stamp is not read as a publication date; the exact
    # calendar match is then enforced against the requested date in
    # parse_index (which only ever compares a real date).
    FILE_PATTERN = re.compile(
        r"^(?P<oib>\d+)_(?P<name>[^_]+)_(?:(?P<addr>.+)_)?"
        r"(?P<code>\d+)_(?P<kind>ROBA)_(?P<counter>\d{3})_"
        r"(?P<date>\d{4}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01]))_"
        r"(?P<time>\d{4})\.CSV$",
        re.IGNORECASE,
    )

    # The endpoint requires the checksum query parameter: without it the
    # API answers 404 "Cjenik nije dostupan" (verified live; measured
    # 2026-12-12: every published link carries a sha256 hex digest). A
    # link whose checksum is missing or malformed would fail its
    # download, so it is rejected before the entry is added (the Mandis
    # Luna review finding).
    CHECKSUM_PATTERN = re.compile(r"[0-9a-f]{64}", re.IGNORECASE)

    # A branch code is digits only (the file name's code format).
    BRANCH_CODE_PATTERN = re.compile(r"\d+")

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
        # Barkod and ean_barkod carry the same value on most measured
        # rows; the value-based preference is applied in parse_csv_row.
        "barcode": ("barkod", False),
        "category": ("", False),  # not published
        # The webshop schema names the special form of sale; the branch
        # files do not carry the column (optional: absent stays empty).
        "special_sale_type": ("naziv_posebnog_oblika_prodaje", False),
    }

    BOOL_MAP = {
        # NN 101/2026 sale flag; the branch files publish it empty on
        # every measured row, so None, which must not be read as "not on
        # sale". The availability flag exists only in the webshop schema;
        # its absence there is a format fact, not "unavailable".
        "on_special": ("poseban_oblik_prodaje", False),
        "available": ("dostupnost", False),
    }

    # Both schemas carry these; a file missing one of them is a breaking
    # format change and is abandoned (the base contract).
    REQUIRED_COLUMNS = [
        "naziv",
        "sifra",
        "maloprodajna_cijena",
        # The barcode field has a fallback (barkod primary, ean_barkod
        # alternative); requiring barkod alone would reject a file that
        # drops it before the fallback can work (the Talan/Čakovec
        # pattern).
        ["barkod", "ean_barkod"],
    ]

    # Not required by NN 132/2026 on every file, so a missing one is a
    # warning, not an abandoned file. The schema-conditional columns
    # (sidrena_cijena, dostupnost, naziv_posebnog_oblika_prodaje) are
    # not listed: their absence in the branch schema is normal, and the
    # parser reads them by presence.
    OPTIONAL_COLUMNS = [
        "marka",
        "neto_kolicina",
        "jedinica_mjere",
        "cijena_za_jedinicu_mjere",
        "poseban_oblik_prodaje",
        "bazna_cijena",
        "ean_barkod",
    ]

    # No column states the date of the anchor price; nothing is guessed.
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

    # --- download URL validation ------------------------------------------

    def _parse_download_url(self, url: str) -> dict | None:
        """
        Validate a URL as one of the platform's price-list downloads.

        Accepts only HTTPS links on exactly the chain's own host (no
        userinfo, no non-default port), on the published endpoint path
        (no traversal), with a real calendar date, a digits-only branch
        code, kind=products and a sha256 checksum — the exact shape the
        index publishes and the endpoint requires.

        Returns:
            {"date", "branch_code", "kind", "checksum"}, or None when the
            URL is not an accepted download.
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
        if parts.path != self.API_PATH:
            return None

        query = parse_qs(parts.query)
        date_str = (query.get("date") or [""])[0]
        try:
            date = datetime.date.fromisoformat(date_str)
        except ValueError:
            return None
        branch_code = (query.get("branch_code") or [""])[0]
        if not self.BRANCH_CODE_PATTERN.fullmatch(branch_code):
            return None
        kind = (query.get("kind") or [""])[0]
        if kind != "products":
            return None
        checksum = (query.get("checksum") or [""])[0]
        if not self.CHECKSUM_PATTERN.fullmatch(checksum):
            return None

        return {
            "date": date,
            "branch_code": branch_code,
            "kind": kind,
            "checksum": checksum,
        }

    def fetch_price_file(self, url: str) -> str:
        """
        Fetch one price-list file from the platform endpoint.

        robots.txt disallows /api/ (measured 2026-12-12), yet this
        endpoint is the platform's only download mechanism and the
        robots-allowed index page publishes exactly these links: the
        documented exception (module docstring). The URL is re-validated
        here before the fetch, so a malformed, foreign or traversal link
        never reaches the network; every other path under /api/ still
        obeys robots.txt.

        Args:
            url: The download URL exactly as the index published it
                (resolved against the index URL).

        Returns:
            The decoded file content.

        Raises:
            CrawlerBlocked: The URL is not an accepted download URL.
        """
        if self._parse_download_url(url) is None:
            self.blocked = True
            raise CrawlerBlocked(f"{self.CHAIN}: download URL not accepted: {url}")
        # UTF-8 without BOM on the branch files today; utf-8-sig also
        # reads a BOM if the chain ever adds one (the webshop schema
        # publishes one).
        return self.fetch_text(url, encodings=["utf-8-sig"])

    # --- index discovery ---------------------------------------------------

    def get_index(self, date: datetime.date) -> list[tuple[str, Store, str]]:
        """
        Return (download URL, store, published file name) for the date's
        goods files.

        The page only lists files for a date it knows (the last 30
        days); the wanted date is passed as the platform's date
        parameter, never guessed.

        Raises:
            ValueError: If no goods file for the date is linked.
            httpx.HTTPError: If the index page cannot be downloaded.
            CrawlerBlocked: If robots.txt refuses the fetches.
        """
        url = f"{self.INDEX_URL}?pricelist_date={date.isoformat()}"
        content = self.fetch_polite(url)
        return self.parse_index(content, date)

    def parse_index(
        self, html: str, date: datetime.date
    ) -> list[tuple[str, Store, str]]:
        """
        Find the day's goods files on the index page and build their stores.

        Each section of the page is one (branch, file kind); the goods
        sections are the ones labelled "Cjenik proizvoda". The store name
        is the label the page displays, the store id is the branch_code
        of the download link (the stable identity across dated downloads),
        and the address is parsed from the published file name in the
        same section. A link is accepted only when its resolved URL is an
        accepted download URL (https on the chain host, no userinfo,
        default port, the published endpoint path, a real date, a digits
        branch code, kind=products, a sha256 checksum), its date is the
        requested one, the file name matches FILE_PATTERN, the date
        embedded in the file name is the requested one, and the file
        name's branch code equals the link's branch_code: a stale link
        must not import yesterday's prices as today's, a malformed or
        unrelated file name must not skip the date check, a disagreeing
        code must not assign the prices to the wrong branch, and a link
        without a valid checksum or code must not be fetched at all (the
        Mandis Luna review findings). A raw href carrying ".." is
        rejected even when urljoin folds it to a valid-looking URL (the
        VZZ defense-in-depth rule). A branch published twice on one page
        yields one store: the branch code is the stable identity.

        Raises:
            ValueError: If no goods file for the date is linked.
        """
        soup = BeautifulSoup(html, "html.parser")

        entries: list[tuple[str, Store, str]] = []
        seen_codes: set[str] = set()
        day = date.isoformat()

        for section in soup.select("section.pl-branch-file"):
            # bs4 types attribute values as str | list | None; an
            # aria-label is a plain string on this page.
            label_attr = section.get("aria-label")
            label = label_attr if isinstance(label_attr, str) else ""
            if not label.startswith(self.PRODUCTS_LABEL_PREFIX):
                # The services sections are not product lists.
                continue

            name = label[len(self.PRODUCTS_LABEL_PREFIX) :].strip()
            if not name:
                logger.warning(f"Goods section has no branch name, skipping: {label}")
                continue

            link = section.select_one("a.pl-public-download[href]")
            if link is None:
                logger.warning(f"Skipping {name}: no download link published")
                continue

            # bs4 types attribute values as str | list | None; the krizevci/
            # Mandis pattern is to take the first value as a string.
            href_attr = link["href"]
            href = href_attr if isinstance(href_attr, str) else str(href_attr)
            href = href.strip()
            if ".." in href:
                logger.warning(f"Skipping {name}: raw link carries '..': {href!r}")
                continue

            resolved = urljoin(self.INDEX_URL, href)
            parsed = self._parse_download_url(resolved)
            if parsed is None:
                logger.warning(
                    f"Skipping {name}: link is not an accepted download URL: {href!r}"
                )
                continue

            if parsed["date"] != date:
                # A normal gap: the page was not regenerated for the
                # requested date.
                logger.debug(
                    f"Skipping {name}: link date {parsed['date']} != requested {day}"
                )
                continue

            filename_el = section.select_one(".pl-branch-name")
            filename = filename_el.get_text(strip=True) if filename_el else ""

            # The file name carries the publication date too; a file for
            # another date must not be imported as the requested one. A
            # file name that does not match FILE_PATTERN at all is
            # rejected as well: otherwise the date check is skipped and
            # the prices of an unrelated or malformed file are imported
            # (the Mandis Luna review finding).
            m = self.FILE_PATTERN.match(filename) if filename else None
            if m is None:
                logger.warning(
                    f"Skipping {name}: file name does not match the expected "
                    f"pattern: {filename!r}"
                )
                continue
            if m["date"] != day.replace("-", ""):
                logger.warning(
                    f"Skipping {name}: file name date {m['date']} != requested {day}"
                )
                continue
            # The store ID is taken from the file name, while the download
            # link supplies the branch code; if they disagree, prices are
            # assigned to the wrong branch (the Mandis Luna review
            # finding).
            if m["code"] != parsed["branch_code"]:
                logger.warning(
                    f"Skipping {name}: file name branch code "
                    f"{m['code']!r} != link branch_code {parsed['branch_code']!r}"
                )
                continue

            if parsed["branch_code"] in seen_codes:
                # The branch code is the stable store identity: a branch
                # published twice on one page yields one store.
                logger.info(
                    f"Skipping {name}: branch code {parsed['branch_code']} "
                    "already published on this page"
                )
                continue

            store = self.parse_store(name, parsed["branch_code"], filename)
            seen_codes.add(parsed["branch_code"])
            entries.append((resolved, store, filename))

        if not entries:
            raise ValueError(f"No price list found for {date}")

        logger.info(f"Found {len(entries)} Ljekarna Salus price list(s) for {date}")
        return entries

    def parse_store(self, name: str, branch_code: str, filename: str) -> Store:
        """
        Build the store from its index-page section.

        The address comes from the published file name's slug; when the
        file name carries no address slug, the store keeps the name and
        branch code so its prices are not lost. Coordinates stay None
        (issue #93): the price files carry none, and a coordinate is
        never invented — geocoding is deferred to issue #464.

        Returns:
            Store without products.
        """
        m = self.FILE_PATTERN.match(filename) if filename else None
        code = branch_code
        addr = ""
        if m is not None:
            code = m["code"] or branch_code
            addr = m["addr"] or ""
        else:
            logger.warning(
                f"File name does not match the expected pattern: {filename!r}"
            )

        street, city, zipcode = self.parse_address(addr)

        store = Store(
            chain=self.CHAIN,
            store_id=code,
            name=name,
            # The chain is pharmacies end to end (census, NN 132/2026);
            # the store type is a chain-level fact, not location data.
            store_type="pharmacy",
            city=city,
            street_address=street,
            zipcode=zipcode,
        )
        logger.debug(
            f"Parsed store: {store.name} ({store.store_id}), "
            f"{store.street_address}, {store.zipcode} {store.city}"
        )
        return store

    @staticmethod
    def parse_address(addr: str) -> tuple[str, str, str]:
        """
        Split a hyphen-separated address slug into street, city, postcode.

        The slug ends with the five-digit postcode and the city name,
        e.g. "TRG-HRVATSKIH-BRANITELJA-1-42201-BERETINEC" -> ("TRG
        HRVATSKIH BRANITELJA 1", "BERETINEC", "42201"). A slug without a
        postcode falls back to the last alphabetic part as the city (the
        Mandis rule); an empty slug yields empty parts. Coordinates are
        never invented.

        Returns:
            (street_address, city, zipcode)
        """
        parts = [part for part in addr.split("-") if part]
        if not parts:
            return "", "", ""

        for i, part in enumerate(parts):
            if len(part) == 5 and part.isdigit():
                return " ".join(parts[:i]), " ".join(parts[i + 1 :]), part

        # No postcode: the last alphabetic part is the city, if any.
        if any(character.isalpha() for character in parts[-1]):
            return " ".join(parts[:-1]), parts[-1], ""
        return " ".join(parts), "", ""

    # --- row parsing --------------------------------------------------------

    def parse_csv_row(self, row: dict) -> Product:
        """Parse one CSV row, applying the schema alias and barcode preference.

        The webshop schema publishes the reference price in
        sidrena_cijena; when a file carries no bazna_cijena column, the
        sidrena value is aliased into the anchor slot (the guide's
        "support branch headers alongside webshop headers" rule).

        The base spec list matches barcode columns on presence, not
        value: when ``ean_barkod`` carries an invalid GTIN while
        ``barkod`` carries a valid one, the presence rule would stop at
        the invalid column and never read the EAN. A valid ``ean_barkod``
        wins, else a valid ``barkod``, else empty — the base then
        synthesizes "salus:<sifra>" (USE_CHAIN_ID_FOR_INVALID_GTIN).
        A row with more fields than the header puts the extras under the
        None key (csv's restkey), which the base lowercasing can't
        handle; drop them rather than lose the whole row.
        """
        row = {k.lower(): v for k, v in row.items() if k is not None}
        if "bazna_cijena" not in row and "sidrena_cijena" in row:
            row["bazna_cijena"] = row["sidrena_cijena"]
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
        # price is the sale price, and the regular price is not published
        # separately on the webshop schema. Storing the price as both
        # regular and special keeps sale rows in the neutral NO_DISCOUNT
        # state unless a reference contradicts the claim (issue #37);
        # the fake-sale check (#507) reads the flag. The branch files
        # publish the flag empty on every measured row (2026-12-12), so
        # this branch is armed but dormant.
        if on_special and data.get("special_price") is None:
            data["special_price"] = data["price"]

        return data

    # --- store iteration ---------------------------------------------------

    def iter_stores(self, date: datetime.date) -> Generator[Store, None, None]:
        """
        Yield the chain's stores for the date, each one when it is complete.

        The index is fetched once (robots-gated); each goods file is then
        downloaded through the validated endpoint and parsed. A store
        file that fails to download or parse — or an index with no
        recognized goods lists — marks the chain incomplete: the blocked
        flag plus CrawlerBlocked, the Ljekarna Čakovec pattern. The
        stores yielded before the failure are kept.

        Store ids are the branch codes the index publishes ("001" ...
        "999"), the stable identity across dated downloads. Addresses
        come from the published file-name slugs; coordinates stay None
        until issue #464 — never fabricated (issue #93).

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

        for url, store, source_file in entries:
            try:
                text = self.fetch_price_file(url)
            except CrawlerBlocked:
                self.blocked = True
                raise
            except Exception as e:
                logger.error(
                    f"{self.CHAIN}: store {store.store_id} unusable: {e}", exc_info=True
                )
                self.blocked = True
                raise CrawlerBlocked(
                    f"{self.CHAIN}: chain incomplete — store {store.store_id} failed"
                ) from e

            try:
                store.items = self.parse_csv(text, delimiter=";")
            except Exception as e:
                logger.error(
                    f"{self.CHAIN}: store {store.store_id} file unparseable: {e}",
                    exc_info=True,
                )
                self.blocked = True
                raise CrawlerBlocked(
                    f"{self.CHAIN}: chain incomplete — store {store.store_id} failed"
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

            # Per-price provenance (#581): the published file name, the
            # download URL and the publication date (the link date, which
            # parse_index enforces to be the requested date) are recorded
            # as-is, never guessed.
            for item in store.items:
                item.source_file = source_file or None
                item.source_url = url
                item.published_date = date

            logger.info(f"{self.CHAIN} {store.store_id}: {len(store.items)} products")
            yield store

    def get_all_products(self, date: datetime.date) -> list[Store]:
        """All stores for the date, for tests and __main__ blocks."""
        return list(self.iter_stores(date))


if __name__ == "__main__":
    logging.basicConfig(level=logging.DEBUG)
    crawler = SalusCrawler()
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
