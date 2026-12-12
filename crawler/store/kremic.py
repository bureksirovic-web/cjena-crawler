"""
Crawler for Ljekarna Kremić price list (necesrazbojnice-crawler#446).

Discovery
---------
The chain publishes its price list on its website page
https://www.ljekarna-kremic.hr/ljekarna_kremic.html. The page's footer
("Preuzimanje .csv cjenika") carries exactly ONE CSV download link
(measured 2026-12-12, evidence/impl-446-kremic/ljekarna_kremic.html):

    /cjenici/LJEKARNA-KREMIC_ZADAR_3_001_20261117T091918.CSV

The link is DISCOVERED dynamically from the page on every run; the
November sample file name is never pinned as the production feed. The
directory /cjenici/ itself answers 403 (no listing, the same posture as
Ljekarna Šibenik's /cijene/), so the page is the only discovery entry
point. Only .csv links on the publisher's own https host are accepted;
a foreign host, a non-default port, userinfo or a path traversal is
rejected. Missing or ambiguous discovery (no link, or two DIFFERENT
links) blocks the run: which list is current cannot be established.
Only links under the /cjenici/ directory are accepted, and the path is
percent-decoded before the traversal check, so an encoded "/cjenici/%2e%2e/
other.csv" cannot walk out of the directory (Luna FIX round 1, #446).

Coverage decision (parent DECISION on #446, 2026-12-12): THREE retail
outlets, not four. One shared CSV accompanies the three publisher-listed
outlets — the ljekarnička jedinice Nin, Posedarje and Privlaka. The
census holds four records, but the Zadar V.Novaka 6 record is the
chain's sjedište (registered seat); it is not a HZZO-confirmed retail
pharmacy and gets NO store row (the same ruling shape as PharmAD #442
and Ljekarna Sl. Brod #432). One shared chain-wide price list applies to
all three outlet store rows; the file name's ZADAR token and the
publisher's own "ZADAR" list naming identify the shared publication, not
a fourth outlet. The census (pharmacies-20261211) is the authority on
outlet identity; the publisher's addresses support geocoding, they are
not identity (census "Ante Starčevića 13A" Posedarje == publisher
"Ante Starčevića 3" — one store, no variant row).

The requested date selects nothing: the page publishes the chain's
CURRENT list at a stable URL (the PharmAD/Vuković "latest feed"
pattern). The file name's publication timestamp (20261117T091918 ->
2026-11-17) is the publisher's explicit date field (the page publishes
no date of its own) and is stamped as each product's published_date;
the sample file is never relabeled with the crawl date. A file name
without a parsable timestamp fails the run closed (CrawlerBlocked)
instead of silently stamping None (Luna FIX round 1, #446).

Schema (measured byte-for-byte on the live file 2026-12-12,
evidence/impl-446-kremic/sample.csv: 8,197 data rows, 8,197 unique
sifra, every row vrsta "proizvod")
--------------------------------------------------------------------------
";"-delimited, CRLF line endings, UTF-8 (no BOM on the captured file;
the decoder tolerates one anyway), dot decimal prices. The header:

    sifra;naziv;vrsta;maloprodajna_cijena;jedinica_mjere;
    cijena_za_jedinicu_mjere;sidrena_cijena;sidrena_cijena_datum;
    barkod;dostupnost

"maloprodajna_cijena" is the retail price (required); every row
publishes one (2,358 "dostupno", 5,839 "nedostupno"; 5,185 blank
jedinica_mjere; neither price column contains "/"). "sidrena_cijena"
is the NN 132/2026 anchor price, published per row together with its
reference date in "sidrena_cijena_datum" (ISO dates, e.g.
"2026-09-10"; the base parse_anchor_date normalizes per row, so
ANCHOR_PRICE_DATE stays None). "dostupnost" is the NN 101/2026
availability flag (dostupno -> True; the base TRUE vocabulary); both
populations are kept. "jedinica_mjere" is empty on 5,185 rows and
otherwise carries published unit codes (L, KOM, KG, TBL, CPS, ML, ...);
empty units are kept as published. "cijena_za_jedinicu_mjere" is
published on 3,012 rows; the base unit_price = price fallback covers
the rest. No fraction parser, no invented promotion fields: the schema
carries no special-form-of-sale column, so no sale semantics are armed.

Barcode: "barkod" carries valid GTINs on 4,230 rows (including 126
leading-zero UPC-A values such as "079573109748" — string values,
never parsed as numbers), is empty on 3,882 rows and carries
pharmacy-internal non-GTIN codes on 85 rows (e.g. "843008575").
USE_CHAIN_ID_FOR_INVALID_GTIN clears the invalid/empty values and the
base synthesizes kremic:<sifra> (the #416 pattern); valid GTINs are
preserved as published.

Rows with vrsta != "proizvod" are services, not products for sale, and
are skipped (the Farmacia convention: an EMPTY vrsta is kept — absence
of the marker is not evidence of a service; the measured file marks
every row "proizvod"). Rows with a missing, malformed or non-positive
retail price are rejected in keep_row BEFORE the base unit_price
fallback: a valid unit price does not rescue them, and a zero price is
not for sale. Rows with an empty sifra are rejected (logged): the sifra
is the product identity and the barcode synthesis needs it (the
Marušić empty-SifraArtikla pattern). One bad row never abandons the
file; a missing required column, a malformed header, a download
failure or zero usable products fail the run closed (CrawlerBlocked).

Politeness
----------
robots.txt is fetched once per run and consulted before the page and
the CSV download. The live robots.txt answers HTTP 404 (measured
2026-12-12, evidence/impl-446-kremic/robots.txt): the definitive
"no rules published" posture (RFC 9309) — all requests proceed. A BOM
is stripped before the rules are parsed. A robots.txt that cannot be
fetched fails closed for THIS run (blocked flag + CrawlerBlocked) and
leaves the "loaded" flag unset, so a later run on the same instance
re-attempts rather than proceeding unchecked forever on a cached
failure (the retryable-state pattern of PharmAD/Marušić). A 403
remains a refusal. REQUEST_DELAY = 1.0: at least one second between
requests to the host.
"""

import datetime
import logging
import re
from io import BytesIO
from pathlib import PurePosixPath
from urllib.parse import unquote, urljoin, urlsplit
from urllib.robotparser import RobotFileParser

import httpx
from bs4 import BeautifulSoup

from .base import BaseCrawler, CrawlerBlocked
from .models import Product, Store

logger = logging.getLogger(__name__)


class KremicCrawler(BaseCrawler):
    CHAIN = "kremic"
    BASE_URL = "https://www.ljekarna-kremic.hr"

    # The page that publishes the current CSV download link. The link is
    # discovered from it on every run; the November sample file name is
    # never pinned.
    PUBLISHER_PAGE = f"{BASE_URL}/ljekarna_kremic.html"

    ALLOWED_HOSTS = frozenset({"www.ljekarna-kremic.hr"})

    # Polite to the retailer: at least one second between requests.
    REQUEST_DELAY = 1.0

    # Descriptive client identification (the base sends its own default
    # otherwise; the site answers both, measured 2026-12-12).
    USER_AGENT = (
        "cjena-hr-crawler/1.0 "
        "(+https://github.com/bureksirovic-web/necesrazbojnice-crawler; "
        "pharmacy price-list research, issue #446)"
    )

    # barkod carries pharmacy-internal codes (85 non-GTIN rows measured);
    # an invalid value is cleared and the base synthesizes kremic:<sifra>
    # (the #416 mechanism). Valid GTINs — including the 126 leading-zero
    # UPC-A values — are preserved as published.
    USE_CHAIN_ID_FOR_INVALID_GTIN = True

    # The anchor date is published per row (sidrena_cijena_datum, ISO);
    # the header states no date of its own, so it stays None and the
    # per-row date wins.
    ANCHOR_PRICE_DATE = None

    # The DECISION ruling on #446: three retail outlets. The census's
    # fourth record (Zadar, V.Novaka 6) is the chain's sjedište — not a
    # HZZO-confirmed retail pharmacy — and gets no store row.
    STORE_ORDER = ("nin", "posedarje", "privlaka")

    STORE_NAMES = {
        "nin": "Ljekarna Kremić Nin",
        "posedarje": "Ljekarna Kremić Posedarje",
        "privlaka": "Ljekarna Kremić Privlaka",
    }

    PRICE_MAP = {
        "price": ("maloprodajna_cijena", True),
        "unit_price": ("cijena_za_jedinicu_mjere", False),
        "anchor_price": ("sidrena_cijena", False),
    }

    FIELD_MAP = {
        "product_id": ("sifra", True),
        "product": ("naziv", True),
        "brand": ("", False),  # not published
        "quantity": ("", False),  # not published
        "unit": ("jedinica_mjere", False),
        "barcode": ("barkod", False),
        "category": ("", False),  # not published
        # The anchor reference date is published per row.
        "anchor_price_date": ("sidrena_cijena_datum", False),
    }

    BOOL_MAP = {
        # NN 101/2026 availability: dostupno -> True, nedostupno -> False;
        # unknown or blank stays None, which must not be read as
        # "unavailable".
        "available": ("dostupnost", False),
    }

    REQUIRED_COLUMNS = [
        "sifra",
        "naziv",
        "vrsta",
        "maloprodajna_cijena",
    ]

    OPTIONAL_COLUMNS = [
        "jedinica_mjere",
        "cijena_za_jedinicu_mjere",
        "sidrena_cijena",
        "sidrena_cijena_datum",
        "barkod",
        "dostupnost",
    ]

    # The file name's publication timestamp:
    # "LJEKARNA-KREMIC_ZADAR_3_001_20261117T091918.CSV". Matched
    # case-insensitively; the date part is the publication date.
    FILENAME_DATE_PATTERN = re.compile(r"(\d{8})T\d{6}", re.IGNORECASE)

    def __init__(self):
        super().__init__()
        # Descriptive client identification (the BigBang/Farmacia
        # pattern); the site answers both the default and this UA.
        self.client.headers["User-Agent"] = self.USER_AGENT
        self._robots_parser: RobotFileParser | None = None
        self._robots_loaded = False
        """True once robots.txt has been fetched, regardless of content."""

    def _ensure_robots(self) -> None:
        """
        Load robots.txt once, through the throttled base fetch.

        An HTTP 404 is the definitive "no rules published" posture (the
        live file answers 404; Aromatica's convention): parsing is
        skipped and the run proceeds under allow-all. Any other failure
        fails THIS run closed — blocked flag plus CrawlerBlocked — and
        leaves _robots_loaded unset, so a later run on the same instance
        re-attempts the fetch instead of proceeding unchecked forever on
        a cached failure (the retryable-state pattern of PharmAD and
        Marušić; an instance whose robots.txt answers 500 three times in
        a row must not be allowed to ignore robots forever).
        """
        if self._robots_loaded:
            return

        url = f"{self.BASE_URL}/robots.txt"
        logger.info(f"{self.CHAIN}: loading robots.txt")
        try:
            text = self.fetch_text(url)
            parser = RobotFileParser()
            # Strip a UTF-8 BOM before parsing: a leading \ufeff makes the
            # first line an unrecognised field and could silently discard
            # the first rule (aromatica's finding).
            parser.parse(text.lstrip("\ufeff").splitlines())
            self._robots_parser = parser
            self._robots_loaded = True
        except CrawlerBlocked:
            # A 403/429 on robots.txt is an upstream refusal: fail closed.
            raise
        except httpx.HTTPStatusError as e:
            if e.response.status_code == 404:
                # No robots.txt published: every request is allowed.
                logger.info(f"{self.CHAIN}: no robots.txt ({url}); allowing all")
                self._robots_loaded = True
            else:
                logger.warning(
                    f"{self.CHAIN}: robots.txt request failed "
                    f"({e.response.status_code}); failing run closed"
                )
                self.blocked = True
                raise CrawlerBlocked(
                    f"{self.CHAIN}: robots.txt request failed "
                    f"({e.response.status_code}); refusing to crawl "
                    f"{self.BASE_URL} without knowing the rules"
                ) from e
        except Exception as e:
            logger.warning(
                f"{self.CHAIN}: robots.txt fetch failed ({e}); failing run closed"
            )
            self.blocked = True
            raise CrawlerBlocked(
                f"{self.CHAIN}: robots.txt fetch failed; refusing to crawl "
                f"{self.BASE_URL} without knowing the rules"
            ) from e

    def _robots_allow(self, url: str) -> bool:
        """True when robots.txt allows fetching url; False when it
        refuses. A failed robots load never reaches here (_ensure_robots
        already ended the run)."""
        if self._robots_parser is None:
            # No rules published (404): allow, like Aromatica.
            return True
        return self._robots_parser.can_fetch(self.USER_AGENT or "*", url)

    def parse_price_list(self, content: bytes) -> list[Product]:
        """
        Parse the published price-list file.

        Args:
            content: The raw file bytes (UTF-8, BOM tolerated)

        Returns:
            The list of products; an empty list means the file carried no
            usable row (the run level turns that into CrawlerBlocked)

        Raises:
            ValueError: The header is missing a required column, or the
                content is not decodable UTF-8 (a malformed file: the
                run level turns this into CrawlerBlocked)
        """
        text = content.decode("utf-8-sig")
        return self.parse_csv(text, delimiter=";")

    def keep_row(self, row: dict[str, str]) -> bool:
        """
        Keep only product rows with a finite positive retail price.

        The "vrsta" column marks goods ("proizvod") against services
        ("usluga"); service rows are not products for sale and are
        skipped (the Farmacia convention). An EMPTY vrsta is kept:
        absence of the marker is not evidence of a service. The lookup
        is case-insensitive, like every other header lookup here.

        The retail price is re-checked here so a missing or malformed
        "maloprodajna_cijena" is rejected BEFORE the base unit_price
        fallback runs: a valid unit price does not rescue the row, and a
        non-positive price is not for sale (the Skupnjak pattern; none
        appear in the measured file, but the guard keeps a future 0 from
        logging a warning per row).

        A blank (empty or whitespace-only) sifra is rejected here, before
        the price check (SOL DIAGNOSIS, cr#525): the sifra is the product
        identity and the barcode synthesis needs it, and the documented
        contract above requires skipping and logging blank IDs. The base
        parser rejects blank IDs downstream too, but the early guard
        keeps the log message here and the rejection before the price
        parse, matching the documented contract.
        """
        lowered = {str(k).lower(): v for k, v in row.items() if k}

        vrsta = (lowered.get("vrsta") or "").strip().lower()
        if vrsta and vrsta != "proizvod":
            return False

        sifra = (lowered.get("sifra") or "").strip()
        if not sifra:
            logger.warning(f"{self.CHAIN}: dropping row with blank sifra: {row}")
            return False

        price = self.parse_price(lowered.get("maloprodajna_cijena"), required=False)
        if price is None or price <= 0:
            return False

        return True

    def fix_product_data(self, data: dict) -> dict:
        """
        The schema publishes no special-form-of-sale column, so there is
        no promotion to arm: the base fixups apply unchanged (invalid or
        empty barcodes cleared for the kremic:<sifra> synthesis, anchor
        date normalized per row, unit_price = price where no unit price
        is published).
        """
        return super().fix_product_data(data)

    def _is_chain_url(self, url: str) -> bool:
        """True only for an https URL on one of the publisher's own
        hosts, with no userinfo, no non-default port, no path traversal
        and a path under the price-list directory (restricting discovery
        to the publisher host and its /cjenici/ files).

        The path is percent-decoded before the traversal check: a link
        like /cjenici/%2e%2e/other.csv carries no literal ".." segment,
        but the server decodes it and walks out of the directory (Luna
        FIX round 1, #446). The decoded path must also stay under
        /cjenici/, the directory the publisher's own links use.
        """
        parts = urlsplit(url)
        if parts.scheme != "https":
            return False
        if parts.hostname not in self.ALLOWED_HOSTS:
            return False
        if parts.username or parts.password:
            return False
        if parts.port not in (None, 443):
            return False
        path = unquote(parts.path)
        # Reject traversal before a join can erase a directory segment.
        if any(seg == ".." for seg in PurePosixPath(path).parts):
            return False
        # The final URL must stay under the price-list directory.
        return path.startswith("/cjenici/")

    def _csv_links(self, html: str) -> list[str]:
        """
        The price-list CSV links on the publisher page, in page order,
        deduplicated by resolved URL.

        Only links whose path ends in .csv (case-insensitive — the
        publisher serves ".CSV") and that resolve to the publisher's own
        https host are kept; anything else is logged and skipped.
        """
        soup = BeautifulSoup(html, "html.parser")
        found: list[str] = []
        seen: set[str] = set()
        for anchor in soup.select("a[href]"):
            raw = anchor.get("href")
            if not isinstance(raw, str):
                continue
            href = raw.strip()
            if not href:
                continue
            path = urlsplit(href).path
            # A percent-encoded ".CSV" extension still names a price
            # list (Luna FIX round 1, #446): check the decoded path too.
            if not (
                path.lower().endswith(".csv") or unquote(path).lower().endswith(".csv")
            ):
                continue
            url = urljoin(self.PUBLISHER_PAGE, href)
            if not self._is_chain_url(url):
                logger.warning(f"{self.CHAIN}: skipping non-publisher link: {url}")
                continue
            if url not in seen:
                seen.add(url)
                found.append(url)
        return found

    @staticmethod
    def _published_date_from_file_name(file_name: str) -> datetime.date | None:
        """
        The publication date encoded in the file name, or None when the
        name carries no parsable timestamp.

        The file name timestamp is the publisher's explicit date field
        (the publisher page publishes no date of its own, measured
        2026-12-12). None is never a valid date on its own: the caller
        fails closed when this returns None (Luna FIX round 1, #446),
        so a guessed or absent date is never silently stamped.
        """
        match = KremicCrawler.FILENAME_DATE_PATTERN.search(file_name)
        if match is None:
            return None
        try:
            return datetime.datetime.strptime(match.group(1), "%Y%m%d").date()
        except ValueError:
            return None

    def iter_stores(self, date: datetime.date):
        """
        Yield the chain's stores for the date, each one when it is complete.

        The shared price list is downloaded and parsed exactly once per
        run and distributed to the three retail outlets (the DECISION
        ruling); each store carries its own copy of the item list. A
        download failure, a malformed file, a blocked robots state, a
        missing or ambiguous discovery, or zero usable products fails the
        run closed (blocked flag + CrawlerBlocked) instead of yielding an
        incomplete chain.
        """
        self.blocked = False
        try:
            # Robots first: every request this run makes is checked
            # against the published rules before it is sent.
            self._ensure_robots()
            if self._robots_allow(self.PUBLISHER_PAGE) is False:
                self.blocked = True
                raise CrawlerBlocked(
                    f"{self.CHAIN}: robots.txt disallows {self.PUBLISHER_PAGE}"
                )

            # Discover the current CSV from the publisher page; never
            # pinned to the November sample.
            page = self.fetch_text(self.PUBLISHER_PAGE, encodings=["utf-8-sig"])
            csv_urls = self._csv_links(page)
            if not csv_urls:
                self.blocked = True
                raise CrawlerBlocked(
                    f"{self.CHAIN}: no price list linked from {self.PUBLISHER_PAGE}"
                )
            if len(csv_urls) > 1:
                self.blocked = True
                raise CrawlerBlocked(
                    f"{self.CHAIN}: ambiguous price-list discovery on "
                    f"{self.PUBLISHER_PAGE}: {len(csv_urls)} different CSV "
                    f"links ({', '.join(csv_urls)})"
                )
            url = csv_urls[0]
            if self._robots_allow(url) is False:
                self.blocked = True
                raise CrawlerBlocked(f"{self.CHAIN}: robots.txt disallows {url}")

            # Download and parse the shared CSV exactly once.
            logger.info(f"Downloading price list from {url}")
            buffer = BytesIO()
            try:
                self.fetch_binary(url, buffer)
                content = buffer.getvalue()
            except Exception as e:
                self.blocked = True
                raise CrawlerBlocked(
                    f"{self.CHAIN}: failed to download {url}: {e}"
                ) from e

            try:
                products = self.parse_price_list(content)
            except ValueError as e:
                self.blocked = True
                raise CrawlerBlocked(
                    f"{self.CHAIN}: malformed price list {url}: {e}"
                ) from e

            if not products:
                self.blocked = True
                raise CrawlerBlocked(f"{self.CHAIN}: no usable products in {url}")

            # Provenance (#581): the file name and the publication date
            # encoded in it. The file name's timestamp is the publisher's
            # explicit date field; it is never relabeled with the
            # requested crawl date. When the name carries no parsable
            # timestamp the date cannot be established: fail closed
            # instead of silently stamping None (Luna FIX round 1, #446).
            file_name = PurePosixPath(urlsplit(url).path).name or url
            published = self._published_date_from_file_name(
                PurePosixPath(unquote(urlsplit(url).path)).name or file_name
            )
            if published is None:
                self.blocked = True
                raise CrawlerBlocked(
                    f"{self.CHAIN}: cannot establish the publication date "
                    f"from the file name {file_name!r}; refusing to stamp "
                    f"a guessed or absent date"
                )
            for product in products:
                product.source_file = file_name
                product.source_url = url
                product.published_date = published

            # Distribute the shared list to the three retail outlets.
            for code in self.STORE_ORDER:
                store = self.get_mapped_store(code, self.STORE_NAMES[code])
                # The chain is pharmacies end to end (census, NN 132/2026);
                # the store type is a chain-level fact, not location data.
                store.store_type = "pharmacy"
                store.items = list(products)
                logger.info(f"{store.name}: {len(store.items)} products")
                yield store

        except Exception:
            # Any failure here (including CrawlerBlocked from a nested
            # call) marks the chain incomplete; crawl_chain keeps the
            # stores delivered before it.
            self.blocked = True
            raise

    def get_all_products(self, date: datetime.date) -> list[Store]:
        """All stores for the date, for tests and __main__ blocks."""
        return list(self.iter_stores(date))


if __name__ == "__main__":
    import sys

    logging.basicConfig(level=logging.DEBUG)
    crawler = KremicCrawler()
    try:
        stores = crawler.get_all_products(datetime.date.today())
    except CrawlerBlocked as e:
        print(f"CRAWLER_BLOCKED: {e}", file=sys.stderr)
        sys.exit(2)
    for store in stores:
        print(store)
        if store.items:
            print(f"  first item: {store.items[0]}")
