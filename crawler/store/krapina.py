"""
Ljekarna Krapinsko-zagorske županije pharmacy price lists (issue #441).

The chain publishes its price lists under https://ljekarna-kzz.hr/cijene/
("Datoteke s cjenicima"): one index page whose links point at dated files
named "<OIB>_<STORE>_<NN>_ROBA_001_<YYYYMMDD>_<HHMM>.CSV" in the same
directory. NN 132/2026 requires pharmacies to publish daily price lists of
non-prescription goods; the site serves the published files directly, so
no product pages are scraped.

The census of 2026-12-11 (issue #441) records six pharmacy rows for the
chain (HZZO 2023 + OSM) in Desinić, Hum na Sutli, Krapina, Sveti Križ
Začretje and Zabok; the live index probed 2026-12-12 publishes six
locations (the sixth, Krapinske Toplice, is not among the census towns).
Whatever the index publishes is the chain's own price data; all branches
are crawled.

The file schema is the NN schema family shared with Ljekarne LEPEŠ and
Istarske ljekarne (measured byte for byte on the census 2 KB range fetch
of the Desinić file, evidence/krapina/sample.csv — UTF-8 without BOM,
CRLF line endings, ";" delimited, dot decimal prices):

    naziv;sifra;marka;neto_kolicina;jedinica_mjere;maloprodajna_cijena;
    poseban_oblik_prodaje;cijena_za_jedinicu_mjere;barkod;ean_barkod;
    bazna_cijena

"bazna_cijena" is the NN 132/2026 anchor price; it is EMPTY on 18 of the
34 priced sample rows and never filled with an invented value (on the
rows that publish it, it equals the retail price except ABOUND VREĆICE
A 30: 70.16 vs 73.85). The header states no reference date, so
ANCHOR_PRICE_DATE stays None. "cijena_za_jedinicu_mjere" is published on
exactly two sample rows (the ABENA items sold per litre: 5.10 € / 0.25
litre = 20.40); every other row leaves it empty and the base contract
falls unit_price back to the retail price. "poseban_oblik_prodaje" is
the NN 101/2026 sale flag; the column exists but the chain publishes it
empty on every sample row, so the sale semantics are armed but dormant.
No availability column is published, so #509 has nothing to read yet.

Barcode preference (#441): ean_barkod when it carries a valid GTIN, else
barkod when it carries one, else empty — the base then synthesizes
"krapina:<sifra>" through USE_CHAIN_ID_FOR_INVALID_GTIN (the #416
mechanism), so an invalid GTIN is never exported. On every sample row the
two barcode columns carry the SAME value (six rows publish a valid
EAN-13 in both; 28 rows leave both empty), so the preference is dormant
but correct for either shape.

Discovery rules (issue #441 acceptance): files are discovered through the
Cjenik index, never through the hardcoded dated sample; only files whose
name matches the chain's pattern (which requires the ROBA (goods) token)
are price lists. Per store — the store token of the file name, e.g.
"DESINIC_TABORGRADSKA-8" — the newest file published on or before the
wanted date wins; future-dated files are skipped. The date and time come
from the file name and are recorded per price (#581), never guessed. The
store token maps one-to-one onto the unit number (NN) on every file the
live index lists as of 2026-12-12; if a token ever reappeared under a
different NN, the newest file per token wins (a republication of the same
location, the token carrying town and street).

The file name carries no pharmacy name, so every store carries the chain
name (nothing is invented per store). Addresses and coordinates belong
to enrichment/stores.csv via get_mapped_store — the geocoding and the
staging load are DEFERRED to tracker issue #464 (the issue #441
acceptance criteria "stores geocoded" and "staging load" are handled
there, not here); lat/lon stay None and no coordinate is ever invented
(issue #93).

Rows with a price of 0 or below are not for sale and are skipped; a
missing or malformed price is rejected in keep_row (logged), so no
product is ever emitted without a valid price. A file missing a required
column — the price header among them — is abandoned (ValueError from
check_columns), never parsed as one column.

Politeness: REQUEST_DELAY = 2.0 s between requests to the host (the
ticket asks for at least one second; the sibling pharmacy chains use two),
and the adapter checks the host's robots.txt before every fetch
(RFC 9309): a disallowed URL raises CrawlerBlocked; a 404 robots.txt
means "no rules" (allow all); 403, 429, 5xx and network errors fail
closed (disallow all for the run). The robots.txt is fetched once per
host.

Fail-closed conventions (the Čakovec/Skupnjak rule): an index with no
recognized goods lists, a branch file that fails to download, or a branch
file that fails to parse marks the chain incomplete: the blocked flag
plus CrawlerBlocked. The stores yielded before the failure are kept by
crawl_chain.

Links are validated before any fetch: only HTTPS on EXACTLY
ljekarna-kzz.hr (no subdomain — none verified in real data), no
userinfo, no non-default port, and no path traversal (a ".." segment in
the raw href, percent-decoding included) is fetched; everything else is
skipped (the Čakovec/Talan rule, PR #213/#466 findings).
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


class KrapinaCrawler(BaseCrawler):
    """
    Crawler for Ljekarna Krapinsko-zagorske županije price lists.
    """

    CHAIN = "krapina"
    BASE_URL = "https://ljekarna-kzz.hr"
    # The Cjenik index page; the dated price-list files are discovered
    # through it, never hardcoded (issue #441 acceptance).
    INDEX_URL = f"{BASE_URL}/cijene/"

    # Polite to the retailer: at least two seconds between requests (the
    # ticket asks for >= 1 s; the sibling pharmacy chains use two).
    REQUEST_DELAY = 2.0

    # "sifra" is a pharmacy-internal code (C0xxxxx), not a GTIN; rows
    # without a valid barcode synthesize as "krapina:<sifra>" (#416
    # mechanism) rather than exporting an invalid GTIN.
    USE_CHAIN_ID_FOR_INVALID_GTIN = True

    # The published file name pattern, verified against the census sample
    # provenance line and the live index of 2026-12-12:
    # <OIB>_<STORE>_<NN>_ROBA_001_<YYYYMMDD>_<HHMM>.CSV. The store token
    # may itself contain underscores (multi-word town/street names, e.g.
    # "DESINIC_TABORGRADSKA-8"); the greedy group plus the anchored tail
    # keeps the split unambiguous because "_ROBA_" occurs exactly once.
    # The date and time are anchored at the end of the name. Only ROBA
    # (goods) files are price lists; a services file (USLUGE) does not
    # match. The extension check is case-insensitive (the chain publishes
    # ".CSV").
    PRICE_FILE_PATTERN = re.compile(
        r"^(?P<oib>\d+)_(?P<store>.+)_(?P<nn>\d+)_ROBA_(?P<seq>\d+)_"
        r"(?P<date>\d{8})_(?P<time>\d{4})\.csv$",
        re.IGNORECASE,
    )

    # Only the chain's own host may serve the price lists; a compromised or
    # attacker-controlled host (or a subdomain, none verified in real data)
    # must not supply the CSV that gets crawled. Same rule as Čakovec
    # (Luna findings, PR #213) and Talan (PR #466).
    ALLOWED_HOSTS = {"ljekarna-kzz.hr"}

    # The file name carries no pharmacy name; the chain name is used for
    # every store rather than inventing per-store names (#93 pattern).
    STORE_NAME = "Ljekarna Krapinsko-zagorske županije"

    PRICE_MAP = {
        # "maloprodajna_cijena" is the retail price;
        # "cijena_za_jedinicu_mjere" is the published price per unit of
        # measure (empty on most rows; the base falls it back to the
        # retail price); "bazna_cijena" is the NN 132/2026 anchor price
        # (empty on 18 of the 34 priced sample rows — never invented).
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
        # The chain publishes no category (the Skupnjak/VZZ pattern).
        "category": ("", False),
    }

    BOOL_MAP = {
        # NN 101/2026 sale flag; the chain publishes it empty so far
        # (every sample row), so None — which must not be read as "not
        # on sale". No availability column is published, so "available"
        # stays None.
        "on_special": ("poseban_oblik_prodaje", False),
    }

    REQUIRED_COLUMNS = [
        "naziv",
        "sifra",
        "maloprodajna_cijena",
        "bazna_cijena",
        # The barcode field has a fallback (barkod primary, ean_barkod
        # alternative); requiring barkod alone would reject a file that
        # drops it before the fallback can work (Čakovec pattern).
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
    ]

    # No column states the date of the anchor price.
    ANCHOR_PRICE_DATE = None

    def __init__(self):
        super().__init__()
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
        Talan pattern: a 404 (or any 4xx except 403 and 429) means no
        rules and allows everything; 403/429/5xx/network failures fail
        closed, so a transient outage never turns into allow-all scraping.
        A 403 on robots.txt is an upstream refusal: the base block rule
        (BLOCKED_STATUS) converts it to CrawlerBlocked inside the retry
        machinery before it can surface as an HTTPStatusError here, so the
        explicit 403/429 check below is defence in depth for callers that
        do surface status errors; either path fails closed, and the
        disallow-all parser makes fetch_text raise CrawlerBlocked without
        fetching the URL.
        """
        parts = urlparse(url)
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
                parser = RobotFileParser()
                parser.parse(resp.text.splitlines())
        self._robots[host] = parser

    def _robots_allow(self, url: str) -> bool:
        parser = self._robots.get(urlparse(url).netloc)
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
        Select the price-list files from the Cjenik index page.

        Only links resolving to EXACTLY ljekarna-kzz.hr over HTTPS, with
        no userinfo, no non-default port and no path traversal (the raw
        href, percent-decoded, carries no ".." segment), whose file name
        matches PRICE_FILE_PATTERN are considered. Per store — the store
        token of the file name — the newest file published on or before
        the wanted date wins (date and time from the file name);
        future-dated files are skipped. A link whose date digits are not
        a real calendar date is skipped with a warning (the Lepes Luna
        finding, PR #467): one bad link must not mark the chain
        incomplete while valid files remain.

        Args:
            html: The index page content.
            date: The date for which the price lists are wanted.

        Returns:
            List of (file URL, store identifier, publication date) tuples,
            one entry per store, ordered by store identifier.

        Raises:
            ValueError: The page carries no recognized price-list links
                for the date (a format break, not an empty crawl).
        """
        soup = BeautifulSoup(html, "html.parser")

        best: dict[str, tuple[tuple[datetime.date, str], str, datetime.date]] = {}
        for link in soup.select("a[href]"):
            # An attribute read types as str | AttributeValueList; the
            # vzz/skupnjak pattern coerces with str().
            href = str(link["href"]).strip()
            if not href:
                continue
            # Path traversal: a ".." segment in the raw href (percent
            # decoding included) escapes the price-list directory; the
            # link is rejected before any resolution can normalize it
            # away. Fail closed.
            if ".." in unquote(href).replace("\\", "/").split("/"):
                logger.debug(f"Skipping index link with path traversal: {href}")
                continue
            url = urljoin(self.INDEX_URL, href)
            if not self._is_chain_url(url):
                logger.debug(f"Skipping index link not on the chain host: {href}")
                continue
            if not url.lower().endswith(".csv"):
                continue
            file_name = unquote(url.rsplit("/", 1)[-1])
            m = self.PRICE_FILE_PATTERN.match(file_name)
            if m is None:
                # Not a recognized goods price-list name (services files,
                # documents, malformed names): skipped, not fetched.
                logger.debug(f"Skipping non-price-list link: {href}")
                continue
            try:
                published = datetime.date(
                    int(m.group("date")[:4]),
                    int(m.group("date")[4:6]),
                    int(m.group("date")[6:8]),
                )
            except ValueError:
                # The pattern matches any 8 digits, but not every 8-digit
                # string is a real calendar date (month 13). One bad link
                # is skipped with a warning; the chain's other valid files
                # are still selected. If nothing valid remains, the
                # ValueError below still marks the chain incomplete.
                logger.warning(
                    f"{self.CHAIN}: skipping {file_name!r}: invalid date "
                    f"{m.group('date')}"
                )
                continue
            if published > date:
                logger.debug(f"Skipping file published after {date}: {file_name}")
                continue
            store_id = m.group("store")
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

    def _is_chain_url(self, url: str) -> bool:
        """True when the URL is HTTPS on the chain's own exact host, with
        no userinfo and no port other than the default HTTPS port (443).

        A userinfo (`user[:pass]@`) or a non-default port (`:8443`) would
        make the crawler connect to an unexpected service even on the
        chain's own host (Talan Luna FIX, PR #466); `:443` is the default
        HTTPS port and stays accepted, as does no port at all."""
        parts = urlparse(url)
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
        # Rows the chain publishes without a price (0.00) are not for
        # sale; skipping them keeps them out of the per-row error log. A
        # missing or malformed price parses as None and is rejected here
        # too (the Talan pattern): the price column is row-optional in the
        # parser, so a None price would otherwise slip past the zero-price
        # check. The truncated last row of the census capture is rejected
        # here for the same reason.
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
        """Parse one CSV row, applying the barcode preference.

        ean_barkod when it carries a valid GTIN, else barkod when it
        carries one, else empty — the base then synthesizes
        "krapina:<sifra>" (USE_CHAIN_ID_FOR_INVALID_GTIN). On every
        sample row the two columns carry the same value, but the
        preference keeps the row correct if the chain ever populates only
        one (the Lepes #448 pattern). A row with more fields than the
        header puts the extras under the None key (csv's restkey), which
        the base lowercasing can't handle; drop them rather than lose the
        whole row.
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

    def fix_product_data(self, data: dict) -> dict:
        on_special = data.pop("on_special", None)
        data = super().fix_product_data(data)

        # One price column plus a sale flag: on sale rows the published
        # price is the sale price, and the regular price is not published.
        # Storing the price as both regular and special keeps sale rows in
        # the neutral NO_DISCOUNT state unless a reference contradicts the
        # claim (issue #37); the fake-sale check (#507) reads the flag.
        # The chain publishes the flag empty so far (census sample,
        # 2026-12-11), so this branch is armed but dormant.
        if on_special and data.get("special_price") is None:
            data["special_price"] = data["price"]

        return data

    # -- store iteration --------------------------------------------------------

    def iter_stores(self, date: datetime.date) -> Generator[Store, None, None]:
        """
        Yield the chain's stores for the date, each one when it is complete.

        The index is fetched once; each store's file is then downloaded and
        parsed. A file that fails to download or parse — or an index with
        no recognized goods lists — marks the chain incomplete: the blocked
        flag plus CrawlerBlocked, the Čakovec pattern. The stores yielded
        before the failure are kept by crawl_chain.

        Each store is keyed by the store token of its file name (e.g.
        "DESINIC_TABORGRADSKA-8"). The file name carries no pharmacy name,
        so every store carries the chain name; addresses and coordinates
        come from enrichment/stores.csv via get_mapped_store — the
        geocoding and the staging load are deferred to tracker issue #464
        — and lat/lon stay None until then, never fabricated (issue #93).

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
                # The published files are UTF-8 (no BOM measured); the
                # utf-8-sig decoder strips a BOM if one ever appears.
                text = self.fetch_text(url, encodings=["utf-8-sig"])
                store = self.get_mapped_store(store_id, self.STORE_NAME)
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
    crawler = KrapinaCrawler()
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
