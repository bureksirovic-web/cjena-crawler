import datetime
import logging
import re
from typing import Generator
from urllib.parse import unquote, urljoin, urlparse
from urllib.robotparser import RobotFileParser

import httpx
from bs4 import BeautifulSoup

from crawler.store.models import Product, Store

from .base import BaseCrawler, CrawlerBlocked

logger = logging.getLogger(__name__)


class TalanCrawler(BaseCrawler):
    """
    Crawler for Ljekarne Talan pharmacy prices (issue #449).

    The chain publishes one CSV price list per pharmacy on its public
    price-list page https://ljekarnatalan.hr/Cjenik. Each file name carries
    the branch identity and the publication date, e.g.

        22020665555_prodavaonica_Cvjetna_cesta_9_Hr-10000_Zagreb_P-6_ROBA_16_20261211_0745.csv

    <oib>_<outlet>_<street>_Hr-<zipcode>_<city>_<branch>_ROBA_<seq>_<date>_
    <time>.csv — captured from the live site 2026-12-11 (the census
    records the chain at three pharmacies in Varaždin and Zagreb; the
    Varaždin HQ and the Varaždin pharmacy share one address, Trg slobode 1,
    and are deduplicated by address below).

    The captured file is UTF-8 with BOM, CRLF line endings, ";" delimiter
    and dot decimal prices; it is read as utf-8-sig so a BOM is stripped.
    The barcode columns (barkod, ean_barkod) are empty on every captured
    row, so with USE_CHAIN_ID_FOR_INVALID_GTIN the synthesized chain code
    carries the chain product ID (#416). poseban_oblik_prodaje is the
    NN 101/2026 sale flag (da/ne), published "ne" on every captured row;
    the sale semantics follow Čakovec (issue #973).

    The index page structure was only captured as far as its <head>, so
    the index parser scans every anchor for a .csv link on the chain's own
    host over HTTPS and derives the store from the file name alone. The
    file name carries no pharmacy name, so every store carries the chain
    name; nothing is invented per store.
    """

    CHAIN = "talan"
    BASE_URL = "https://ljekarnatalan.hr"
    INDEX_URL = f"{BASE_URL}/Cjenik"

    # Polite to the retailer: at least two seconds between requests, like
    # the other pharmacy chains (the issue asks for >= 1s).
    REQUEST_DELAY = 2.0

    # The barcode columns are empty on every captured row; the chain
    # product ID is exported instead of a synthetic blank (#416).
    USE_CHAIN_ID_FOR_INVALID_GTIN = True

    # The published file name pattern, verified against the 2026-12-11
    # capture. Street and city may contain underscores (multi-word names);
    # they are joined with spaces. Only ROBA (goods) files are price lists;
    # USLUGE (services) files do not match.
    FILE_PATTERN = re.compile(
        r"^(?P<oib>\d+)_"
        r"(?P<outlet>[^_]+)_"
        r"(?P<street>.+?)_Hr-(?P<zipcode>\d{5})_"
        r"(?P<city>.+?)_"
        r"(?P<branch>[^_]+)_ROBA_"
        r"(?P<seq>\d+)_(?P<date>\d{8})_(?P<time>\d{4})\.csv$",
        # The extension check above lowercases before comparing, so a
        # ".CSV" link must parse too (Skupnjak publishes ".CSV" feeds).
        re.IGNORECASE,
    )

    # Only the chain's own host may serve the price lists; a compromised or
    # attacker-controlled host (or a subdomain, none verified in real data)
    # must not supply the CSV that gets crawled. Same rule as Čakovec
    # (Luna findings, PR #213).
    ALLOWED_HOSTS = {"ljekarnatalan.hr"}

    # The file name carries no pharmacy name; the chain name is used for
    # every store rather than inventing per-store names (#93 pattern).
    STORE_NAME = "Ljekarne Talan"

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
        "unit": ("mjerna_jedinica", False),
        # Barkod and ean_barkod carry the barcode wherever published; both
        # are empty on every captured row (the synthesized chain code then
        # applies). barkod is the primary, ean_barkod the alternative
        # spelling used if the chain ever drops barkod (Čakovec pattern).
        "barcode": (["barkod", "ean_barkod"], False),
        # The chain publishes no category.
        "category": ("", False),
    }

    # "poseban_oblik_prodaje" is the NN 101/2026 sale flag (da/ne); it
    # feeds the fake-sale check (#507). The chain publishes it "ne" on
    # every captured row; the column is optional so a change there does
    # not abandon files.
    BOOL_MAP = {
        "on_special": ("poseban_oblik_prodaje", False),
    }

    REQUIRED_COLUMNS = [
        "naziv",
        "sifra",
        "marka",
        "maloprodajna_cijena",
        "jedinicna_cijena",
        "bazna_cijena",
        # The barcode field has a fallback (barkod primary, ean_barkod
        # alternative); requiring barkod alone would reject a file that
        # drops it before the fallback can work (Čakovec pattern).
        ["barkod", "ean_barkod"],
    ]

    # Not required by NN 132/2026, so the chain may drop them; a warning
    # beats abandoning the file.
    OPTIONAL_COLUMNS = [
        "neto_kolicina",
        "mjerna_jedinica",
        "poseban_oblik_prodaje",
    ]

    # No column states the date of the anchor price.
    ANCHOR_PRICE_DATE = None

    def __init__(self):
        super().__init__()
        # host -> robots parser; None means "no rules, allow all".
        self._robots: dict[str, RobotFileParser | None] = {}

    # -- robots.txt ---------------------------------------------------------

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
                robots.txt fetch failed closed (locator pattern: 403/429/
                5xx/network failures disallow everything; other 4xx allow
                everything).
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
        locator pattern: a 404 (or any 4xx except 403 and 429) means no
        rules and allows everything; 403/429/5xx/network failures fail
        closed, so a transient outage never turns into allow-all scraping.
        A 403 on robots.txt is an upstream refusal (the base block rule,
        BLOCKED_STATUS): _handle_request_error converts it to
        CrawlerBlocked before it can surface as an HTTPStatusError here,
        so the 403/429 check below is defence in depth for callers that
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
            # 403 is in the fail-closed set (Luna finding, PR #466): the
            # base block rule treats it as a refusal, so it joins 429/5xx
            # here instead of the allow-all 4xx branch.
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

    def get_index(self, date: datetime.date) -> list[tuple[str, Store]]:
        """
        Download the index page and return its (URL, store) pairs.

        Raises:
            ValueError: If no pharmacy price list for the date is listed.
            CrawlerBlocked: The index download is refused.
        """
        content = self.fetch_text(self.INDEX_URL)
        return self.get_index_page(content, date)

    def get_index_page(self, html: str, date: datetime.date) -> list[tuple[str, Store]]:
        """
        Return (download URL, store) pairs for every pharmacy on the page.

        The store identity comes from the file name, not the page: the
        branch token is the store ID, the street and city are parsed from
        the name, and the publication date selects the newest file per
        branch published on or before the wanted date (future-dated files
        are skipped; duplicate links collapse). Stores that share an
        address are deduplicated, keeping the newest file: the census
        records the Varaždin HQ and the Varaždin pharmacy at one address.

        Only links resolving to EXACTLY ljekarnatalan.hr over HTTPS are
        accepted (Čakovec Luna findings, PR #213): subdomains are
        rejected because none is verified in real data, and everything
        else is skipped.

        Raises:
            ValueError: If no recognized price list for the date is found.
        """
        soup = BeautifulSoup(html, "html.parser")

        candidates: list[tuple[datetime.date, str, str, Store]] = []
        seen_urls: set[str] = set()

        for link in soup.select("a[href]"):
            href = str(link["href"])
            resolved = urljoin(self.INDEX_URL, href)
            if not self._is_chain_url(resolved):
                logger.debug(f"Skipping index link not on the chain host: {href}")
                continue
            if not resolved.lower().endswith(".csv"):
                continue
            if resolved in seen_urls:
                continue
            seen_urls.add(resolved)

            # Percent-decode before parsing: servers commonly encode the
            # non-ASCII street/city characters (Vara%C5%BEdin); parsing the
            # encoded form would put literal percent-escapes into the store
            # metadata and break address dedup against unencoded links.
            file_name = unquote(resolved.rsplit("/", 1)[-1])
            parsed = self._parse_file_name(file_name)
            if parsed is None:
                # Not a recognized goods price-list name (services,
                # archives, or a malformed name): skipped, not fetched.
                logger.debug(f"Skipping non-price-list link: {href}")
                continue

            published, published_time, store = parsed
            if published > date:
                logger.debug(f"Skipping file published after {date}: {file_name}")
                continue
            candidates.append((published, published_time, resolved, store))

        if not candidates:
            raise ValueError(
                f"No Talan goods price list found on the index page for {date}"
            )

        # Newest list per branch on or before the wanted date.
        by_branch: dict[str, list[tuple[datetime.date, str, str, Store]]] = {}
        for cand in candidates:
            by_branch.setdefault(cand[3].store_id, []).append(cand)
        chosen = [
            max(group, key=lambda c: (c[0], c[1])) for group in by_branch.values()
        ]

        # Deduplicate stores sharing an address (the census records the
        # Varaždin HQ and the Varaždin pharmacy at Trg slobode 1), keeping
        # the newest file per address.
        by_address: dict[tuple[str, str, str], tuple] = {}
        for cand in chosen:
            store = cand[3]
            key = (store.street_address, store.zipcode, store.city)
            prev = by_address.get(key)
            if prev is None or (cand[0], cand[1]) > (prev[0], prev[1]):
                by_address[key] = cand

        entries = [(cand[2], cand[3]) for cand in by_address.values()]
        logger.info(f"Found {len(entries)} Ljekarne Talan price list(s) for {date}")
        return entries

    def _parse_file_name(
        self, file_name: str
    ) -> tuple[datetime.date, str, Store] | None:
        """
        Parse a published file name into (publication date, time, store).

        Returns None when the name does not match the chain's pattern or
        carries an impossible date. Street and city underscores are joined
        with spaces (multi-word names).
        """
        m = self.FILE_PATTERN.match(file_name)
        if m is None:
            return None
        date_str = m["date"]
        try:
            published = datetime.date(
                int(date_str[:4]), int(date_str[4:6]), int(date_str[6:])
            )
        except ValueError:
            logger.warning(f"File name carries an impossible date: {file_name}")
            return None
        store = Store(
            chain=self.CHAIN,
            store_id=m["branch"],
            name=self.STORE_NAME,
            store_type="pharmacy",
            city=m["city"].replace("_", " "),
            street_address=m["street"].replace("_", " "),
            zipcode=m["zipcode"],
        )
        return published, m["time"], store

    def _is_chain_url(self, url: str) -> bool:
        """True when the URL is HTTPS on the chain's own exact host, with
        no userinfo and no port other than the default HTTPS port (443).

        A userinfo (`user[:pass]@`) or a non-default port (`:8443`) would
        make the crawler connect to an unexpected service even on the
        chain's own host (Luna FIX, PR #466); `:443` is the default HTTPS
        port and stays accepted, as does no port at all."""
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

    # -- crawl ---------------------------------------------------------------

    def iter_stores(self, date: datetime.date) -> Generator[Store, None, None]:
        """
        Yield the chain's stores for the date, each one when it is complete.

        A branch whose file cannot be downloaded, or that fails to parse,
        marks the chain incomplete (CrawlerBlocked plus the blocked flag);
        the stores yielded before it are kept (the Čakovec pattern, Luna
        findings PR #213). An index with no recognized price list is a
        format break, not an empty crawl, and raises the same way.

        Raises:
            CrawlerBlocked: Upstream is refusing our requests, a branch
                file failed to download or to parse, or the index has no
                recognized price-list links (chain incomplete).
        """
        try:
            entries = self.get_index(date)
        except CrawlerBlocked:
            # A blocked index is an upstream refusal, not an empty crawl.
            raise
        except ValueError as e:
            logger.error(f"No Ljekarne Talan price list: {e}")
            self.blocked = True
            raise CrawlerBlocked(
                f"{self.CHAIN}: no pharmacy price list on the index page; "
                "chain incomplete"
            ) from e

        for url, store in entries:
            try:
                # The published files carry a UTF-8 BOM; utf-8-sig strips
                # it and also reads a file without one.
                text = self.fetch_text(url, encodings=["utf-8-sig"])
            except CrawlerBlocked:
                raise
            except Exception as e:
                # A branch download error is not a silent gap: the chain
                # is marked incomplete instead (Čakovec pattern).
                logger.error(f"Failed to download {url}: {e}", exc_info=True)
                self.blocked = True
                raise CrawlerBlocked(
                    f"{self.CHAIN}: {url} failed to download; chain incomplete"
                ) from e

            # NN 132/2026 fixes the CSV delimiter to ";". A malformed file
            # is not a per-branch gap: the chain is marked incomplete.
            try:
                store.items = self.parse_csv(text, delimiter=";")
            except Exception as e:
                logger.error(f"Failed to parse {url}: {e}", exc_info=True)
                self.blocked = True
                raise CrawlerBlocked(
                    f"{self.CHAIN}: {url} failed to parse; chain incomplete"
                ) from e
            logger.info(f"Ljekarne Talan {store.store_id}: {len(store.items)} products")
            yield store

    def get_all_products(self, date: datetime.date) -> list[Store]:
        """All stores for the date, for tests and __main__ blocks."""
        return list(self.iter_stores(date))

    # -- row handling ----------------------------------------------------------

    def keep_row(self, row: dict[str, str]) -> bool:
        # Rows the chain publishes without a price (0.00) are not for
        # sale; skipping them keeps them out of the per-row error log. A
        # missing or malformed price parses as None and is rejected here
        # too (the Čakovec pattern): the price column is row-optional in
        # the parser, so a None price would otherwise slip past the
        # zero-price check.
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

        The base spec list matches barcode columns on presence, not value:
        if the chain ever populates ``ean_barkod`` while leaving ``barkod``
        blank, the presence rule would stop at the blank column and never
        read the EAN. A populated ``ean_barkod`` wins, else ``barkod`` (the
        Istarske/Skupnjak/Zadar pattern).
        """
        data = dict(row)
        ean = next(
            (v for k, v in row.items() if k and k.lower() == "ean_barkod"),
            "",
        )
        if (ean or "").strip():
            data["barkod"] = ean
        return super().parse_csv_row(data)

    def fix_product_data(self, data: dict) -> dict:
        on_special = data.pop("on_special", None)
        data = super().fix_product_data(data)

        # One price column plus a da/ne flag: on sale rows the published
        # price is the sale price, and the regular price is not published
        # (the Čakovec semantics, issue #973). Storing the price as both
        # regular and special keeps sale rows in the neutral NO_DISCOUNT
        # state unless a reference contradicts the claim (#37); the
        # fake-sale check (#507) reads the flag. The chain publishes the
        # flag "ne" on every captured row, so this branch is armed but
        # dormant.
        if on_special and data.get("special_price") is None:
            data["special_price"] = data["price"]

        return data
