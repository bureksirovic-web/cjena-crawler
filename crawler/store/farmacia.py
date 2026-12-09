import datetime
import logging
import re
import urllib.parse
from decimal import Decimal
from email.utils import parsedate_to_datetime
from typing import Generator

import httpx
from bs4 import BeautifulSoup

from crawler.store.models import Product, Store

from .base import BaseCrawler, CrawlerBlocked

logger = logging.getLogger(__name__)

# The retail-price column. Both published shapes spell it
# "maloprodajna_cijena": verified 2026-12-09 against the live files and the
# dated archives 2026-11-20..2026-12-08 of all 117 blocks (evidence
# farmacia-965), and no other retail-price spelling appears in that
# evidence. The space-separated spelling is the defensive alternate, not
# invented here: it is the real header another NN 101/2026 chain publishes
# (see auto_hrvatska.py). REQUIRED_COLUMNS, PRICE_MAP and keep_row all read
# this list, so a renamed price header needs one entry here and cannot
# reject the whole file (Luna finding 1, PR #216).
PRICE_COLUMNS = ("maloprodajna_cijena", "maloprodajna cijena")


class FarmaciaCrawler(BaseCrawler):
    """
    Crawler for Farmacia (Atlantic Group, incl. Deltis) prices.

    Farmacia publishes one CSV price list per branch on the price list page
    https://farmacia.hr/cjenik. The page renders one block per store: the
    66 regular pharmacies, the 50 specialty ("Spec") stores that sit inside
    shopping centres and supermarkets, and the webshop (FARMACIA-SPEC 938).
    NN 101/2026 requires pharmacies to publish daily price lists of
    non-prescription goods; the site serves the published files directly, so
    no product pages are scraped.

    Two CSV shapes are published, one per store kind, and both are read:

    * Branch and specialty stores publish a semicolon-delimited file with the
      columns sifra, naziv, vrsta, maloprodajna_cijena, jedinica_mjere,
      cijena_za_jedinicu_mjere, sidrena_cijena, sidrena_cijena_datum, barkod,
      dostupnost. The "vrsta" column marks goods ("proizvod") against services
      ("usluga"); the service rows are not products and are skipped, the same
      way Prima Pharme, Pevex and Mueller skip their service lists.
    * The webshop publishes a comma-delimited file with a different column
      set (brend, mjerna_jedinica, cijena_po_mjernoj_jedinici,
      poseban_oblik_prodaje, naziv_posebnog_oblika_prodaje) and no "vrsta"
      column. Its shape differs enough that the column specs below accept both
      spellings of the shared fields and simply read whichever is present.

    Each block links its current file as "latest.csv" plus a short archive of
    dated files. The dated file names carry the publication date
    ("..._2026-11-25_080013.csv"), so the wanted date is matched against them.
    The branch archives lag: as of 2026-12-09 the newest branch file was
    2026-11-25 while the webshop published daily. A store whose archive holds
    no file for the wanted date therefore falls back to its "latest.csv", the
    most recent list the chain publishes for it, so the chain stays complete
    on days the branches have not republished. A fallback file is never
    recorded as the wanted date's own list: its products carry the file's
    actual publication date — the date in the file name for dated archives,
    the server's Last-Modified for a latest.csv fallback, and None when the
    server states none. The date is never guessed (Luna finding, PR #216).
    The fallback is logged once per run, not per store.

    "sidrena_cijena" is the NN 132/2026 base (anchor) price. The branch shape
    states its reference date per row ("sidrena_cijena_datum"); the webshop
    shape states none, so ANCHOR_PRICE_DATE stays None rather than guessing.
    The branch shape publishes no sale flag and no sale-type name; the webshop
    publishes "poseban_oblik_prodaje" (DA/NE) and "naziv_posebnog_oblika_
    prodaje". Availability ("dostupnost", dostupno/nedostupno) is published by
    both shapes.
    """

    CHAIN = "farmacia"
    BASE_URL = "https://farmacia.hr"
    INDEX_URL = f"{BASE_URL}/cjenik"

    # Polite to the retailer: at least two seconds between requests.
    REQUEST_DELAY = 2.0

    # A browser User-Agent: Cloudflare's WAF 403s the index page for httpx's
    # default one but answers this with a 200 (verified 2026-12-09, the same
    # pattern as BigBang). The CSV downloads accept both, so the whole client
    # uses it.
    USER_AGENT = (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
    )

    def __init__(self):
        super().__init__()
        # The base client carries no User-Agent; Cloudflare 403s the index
        # page without a browser one.
        self.client.headers["User-Agent"] = self.USER_AGENT

    # The branch shape and the webshop shape spell the shared fields
    # differently; each spec lists the accepted names and reads the first one
    # present in the file.
    PRICE_MAP = {
        "price": (PRICE_COLUMNS, False),
        "unit_price": (
            ("cijena_za_jedinicu_mjere", "cijena_po_mjernoj_jedinici"),
            False,
        ),
        "anchor_price": ("sidrena_cijena", False),
    }

    FIELD_MAP = {
        "product": ("naziv", True),
        "product_id": ("sifra", True),
        "brand": ("brend", False),
        "quantity": ("", False),  # not published
        "unit": (("jedinica_mjere", "mjerna_jedinica"), False),
        "barcode": ("barkod", False),
        "category": ("", False),  # not published
        # The webshop names the special form of sale; the branch shape has no
        # such column, so it stays empty there.
        "special_sale_type": ("naziv_posebnog_oblika_prodaje", False),
        # The branch shape states the anchor date per row; the webshop does
        # not, so it stays empty there.
        "anchor_price_date": ("sidrena_cijena_datum", False),
    }

    # "poseban_oblik_prodaje" is the webshop's NN 101/2026 sale flag (DA/NE);
    # the branch shape publishes no sale flag. "dostupnost" is the availability
    # flag both shapes publish.
    BOOL_MAP = {
        "on_special": ("poseban_oblik_prodaje", False),
        "available": ("dostupnost", False),
    }

    # The three columns both shapes must carry; a file missing any of them is
    # abandoned rather than misread. The rest is optional so a shape change
    # warns instead of dropping the file. The price entry accepts every
    # spelling in PRICE_COLUMNS (Luna finding 1, PR #216).
    REQUIRED_COLUMNS = [
        "naziv",
        "sifra",
        PRICE_COLUMNS,
    ]

    OPTIONAL_COLUMNS = [
        "sidrena_cijena",
        "barkod",
        "dostupnost",
    ]

    # No column states the date of the anchor price in the webshop shape, and
    # the branch shape states it per row, so no chain-wide default is set.
    ANCHOR_PRICE_DATE = None

    # The publication date in a dated archive file name, e.g.
    # "..._001_1_2026-11-25_080013.csv" or "..._938_22_2026-12-08_050004.csv".
    # The date is only a publication date when it sits in the file name's date
    # position: immediately followed by the six-digit publication time and the
    # ".csv" suffix at the end of the URL. A date anywhere else in the URL — a
    # path segment, a query, another file — is not the file's publication
    # date, so an unrelated date substring cannot select the wrong price list
    # for a requested day (Luna FIX finding 2, PR #216). Verified 2026-12-09:
    # all 1180 dated archive links of the census carry this shape; none other.
    ARCHIVE_DATE_PATTERN = re.compile(r"(?:^|_)(\d{4}-\d{2}-\d{2})_\d{6}\.csv$")

    # The branch directory number in a per-branch "latest.csv" URL, e.g.
    # "https://farmacia.hr/cjenik/001/latest.csv". The webshop's is the root
    # "https://farmacia.hr/cjenik/latest.csv" and carries no directory.
    # These are the only two validated link shapes (the 2026-12-09 census
    # carries 116 numeric branch directories and the one root link, no other
    # shape); a latest.csv URL matching neither is an unrecognized path
    # shape and its block is rejected rather than given the shared
    # "webshop" ID (Luna finding 2, PR #216).
    BRANCH_DIR_PATTERN = re.compile(r"/cjenik/(\d+)/latest\.csv$")
    WEBSHOP_LATEST_PATTERN = re.compile(r"/cjenik/latest\.csv$")

    def parse_index(self, html: str) -> list[tuple[Store, str, dict[str, str]]]:
        """
        Parse the index page into per-store fetch descriptors.

        Each store block yields the store's metadata, the URL of its current
        "latest.csv", and a map of publication date to the URL of that date's
        archived file. The webshop block carries no directory number and is
        identified by its root "latest.csv" link; a block whose latest.csv URL
        matches neither the root nor a numeric branch directory is rejected
        rather than labeled as the webshop (Luna finding 2, PR #216).

        Args:
            html: The index page content.

        Returns:
            List of (store, latest_url, dated_urls) tuples, one per block.

        Raises:
            ValueError: If the page carries no price-list blocks, which means
                the page structure changed rather than the date being empty.
        """
        soup = BeautifulSoup(html, "html.parser")
        blocks = soup.select("div.block.pricelist-section")
        if not blocks:
            raise ValueError("No price-list sections found on the index page")

        descriptors: list[tuple[Store, str, dict[str, str]]] = []
        for block in blocks:
            descriptor = self._parse_block(block)
            if descriptor is None:
                continue
            descriptors.append(descriptor)

        if not descriptors:
            raise ValueError("No usable price-list blocks found on the index page")
        return descriptors

    def _parse_block(self, block) -> tuple[Store, str, dict[str, str]] | None:
        """
        Parse one store block into its metadata, current URL and archive.

        Returns:
            (store, latest_url, dated_urls), or None if the block carries no
            "latest.csv" link (not a price-list block) or its latest.csv URL
            matches neither validated shape (rejected, not guessed).
        """
        title_el = block.select_one(".block-title strong")
        subtitle_el = block.select_one(".block-title span")
        title = title_el.get_text(strip=True) if title_el else ""
        subtitle = subtitle_el.get_text(strip=True) if subtitle_el else ""

        latest_url = ""
        dated: dict[str, str] = {}
        for link in block.select("a[href]"):
            href = str(link["href"])
            if href.endswith("latest.csv"):
                # The first "latest.csv" link is the current file; a block
                # publishes only one.
                latest_url = latest_url or href
                continue
            # Only a date in the archive file name's date position matches
            # (the pattern is anchored to the "..._HHMMSS.csv" end); a date
            # substring anywhere else in the URL is not indexed, so a decoy
            # date cannot select the wrong price list for a requested day
            # (Luna FIX finding 2, PR #216).
            m = self.ARCHIVE_DATE_PATTERN.search(href)
            if m is not None:
                # The matched digits must also be a real calendar date: the
                # format is validated before indexing, not just the shape.
                try:
                    datetime.date.fromisoformat(m.group(1))
                except ValueError:
                    logger.debug(
                        f"Ignoring non-date {m.group(1)!r} in archive URL {href!r}"
                    )
                else:
                    # Several archive rows can carry the same date; the page
                    # lists them newest-first, so the first seen is the newest.
                    dated.setdefault(m.group(1), href)

        if not latest_url:
            logger.debug(f"Skipping block with no latest.csv link: {title!r}")
            return None

        dir_m = self.BRANCH_DIR_PATTERN.search(latest_url)
        if dir_m is not None:
            # A numeric branch directory: the store's own identity from the
            # validated link structure.
            is_webshop = False
            store_id = dir_m.group(1)
        elif self.WEBSHOP_LATEST_PATTERN.search(latest_url):
            # The root latest.csv with no directory is the webshop's.
            is_webshop = True
            store_id = "webshop"
        else:
            # An unrecognized path shape: the store's identity cannot be
            # validated, so the block is rejected rather than silently
            # assigned the shared "webshop" ID and mislabeled (Luna finding
            # 2, PR #216).
            logger.warning(
                f"Skipping block {title!r}: unrecognized latest.csv URL "
                f"{latest_url!r}; only the webshop root and numeric branch "
                f"directories are validated shapes"
            )
            return None

        if is_webshop:
            street, city, zipcode = "", "", ""
        else:
            street, city, zipcode = self._parse_address(subtitle)

        store = Store(
            chain=self.CHAIN,
            store_id=store_id,
            name=title,
            store_type="webshop" if is_webshop else "pharmacy",
            city=city,
            street_address=street,
            zipcode=zipcode,
        )
        return store, latest_url, dated

    @staticmethod
    def _parse_address(subtitle: str) -> tuple[str, str, str]:
        """
        Split a block subtitle into street, city and postcode.

        The subtitle is the address as the chain publishes it, e.g.
        "Mihanoviceva 8 43000 Bjelovar": the five-digit postcode separates the
        street from the city. A subtitle without a postcode is split on its
        last token (the city); one without any tokens leaves all parts empty.

        Args:
            subtitle: The block subtitle, middot included.

        Returns:
            (street, city, zipcode) tuple.
        """
        # The middot is a layout separator, not part of the address.
        text = subtitle.replace("·", "").replace("&middot;", "").strip()
        tokens = text.split()
        for i, token in enumerate(tokens):
            if re.fullmatch(r"\d{5}", token):
                return " ".join(tokens[:i]), " ".join(tokens[i + 1 :]), token
        if len(tokens) >= 2:
            return " ".join(tokens[:-1]), tokens[-1], ""
        return "", text, ""

    def _fetch_text_with_last_modified(
        self, url: str
    ) -> tuple[str, datetime.date | None]:
        """
        Download a text file and read the publication date the server states.

        The response's Last-Modified header is the time the file was last
        published by the retailer's server; it is parsed with
        parsedate_to_datetime. Returns None when the header is absent or
        unparseable — the date is never guessed. Pacing, retries and block
        detection run through the base _with_retry like every other request.

        Args:
            url: The file URL to download.

        Returns:
            (text, published_date) tuple; published_date is None when the
            server states no parseable Last-Modified.

        Raises:
            CrawlerBlocked: Upstream is refusing our requests.
            httpx.HTTPError: The download failed and is not worth retrying.
            ValueError: The content is not valid UTF-8.
        """

        def send() -> httpx.Response:
            response = self.client.get(url)
            response.raise_for_status()
            return response

        response = self._with_retry(url, send)

        # UTF-8, no BOM in either shape; utf-8-sig also reads a BOM if the
        # chain ever adds one.
        try:
            text = response.content.decode("utf-8-sig")
        except UnicodeDecodeError as e:
            raise ValueError(f"Error decoding {url}") from e

        published: datetime.date | None = None
        # str() keeps the type concrete: httpx types Headers.get as Any, and
        # parsedate_to_datetime is overloaded on None.
        header = response.headers.get("last-modified")
        if header:
            try:
                published = parsedate_to_datetime(str(header)).date()
            except (TypeError, ValueError):
                published = None

        return text, published

    @staticmethod
    def _stamp_publication(
        items: list[Product],
        url: str,
        published_date: datetime.date | None,
    ) -> None:
        """
        Tag parsed products with the file they came from (#581 pattern).

        source_file is the file name from the URL, source_url the URL itself,
        and published_date the file's actual publication date: the date in
        the file name for a dated archive file, the server's Last-Modified
        for a latest.csv fallback, None when the server states none. The
        date is never the wanted date by default and never guessed.

        Args:
            items: Products parsed from one price list.
            url: URL the price list was downloaded from.
            published_date: The file's actual publication date, or None.
        """
        file_name = urllib.parse.urlparse(url).path.rsplit("/", 1)[-1]
        for item in items:
            item.source_file = file_name or None
            item.source_url = url
            item.published_date = published_date

    def iter_stores(self, date: datetime.date) -> Generator[Store, None, None]:
        """
        Yield the chain's stores for the date, each one when it is complete.

        The index is fetched once; each store's file is then downloaded and
        parsed. A store whose download or parse fails is skipped, not the
        chain. Stores that fall back to "latest.csv" — because their archive
        holds no file for the date, or no files at all — are counted and
        reported once; the report runs in a finally block, so it is also
        logged when the run is interrupted (e.g. a CrawlerBlocked abort
        partway through the loop) (Luna FIX finding 1, PR #216). The products
        of a store read from an archive file carry that file's date; a store
        that falls back to "latest.csv" carries the file's Last-Modified date
        (None when the server states none), never the wanted date.

        Args:
            date: The date for which to fetch the price lists.

        Yields:
            Store objects, each with its products.

        Raises:
            CrawlerBlocked: Upstream is refusing our requests.
            ValueError: If the index page carries no price-list blocks.
        """
        html = self.fetch_text(self.INDEX_URL, encodings=["utf-8"])
        descriptors = self.parse_index(html)

        fallbacks = 0
        # The fallback report runs in a finally block, so an interrupted run —
        # e.g. a CrawlerBlocked abort partway through the loop — still logs
        # how many stores fell back; the report semantics are unchanged (once
        # per run, only when fallbacks occurred) (Luna FIX finding 1, PR
        # #216).
        try:
            for store, latest_url, dated in descriptors:
                dated_url = dated.get(date.isoformat())
                if dated_url is not None:
                    url = dated_url
                    # The archive is keyed by the publication date in the file
                    # name, so a file found here was published on the date.
                    published = date
                else:
                    # No archived file for the date; read the store's current
                    # latest.csv so it still contributes its most recent list.
                    # The file's real publication date is whatever the server
                    # states (Last-Modified), never the wanted date. Every
                    # fallback is counted, including a store whose archive
                    # holds no files at all: an unavailable archive must not
                    # pass silently (Luna finding 1, PR #216).
                    url = latest_url
                    published = None
                    fallbacks += 1

                try:
                    text, last_modified = self._fetch_text_with_last_modified(url)
                except CrawlerBlocked:
                    raise
                except Exception as e:
                    logger.error(f"Failed to download {url}: {e}", exc_info=True)
                    continue

                if published is None:
                    published = last_modified

                delimiter = self._detect_delimiter(text)
                try:
                    store.items = self.parse_csv(text, delimiter=delimiter)
                except ValueError as e:
                    logger.error(f"Failed to parse {url}: {e}", exc_info=True)
                    continue

                self._stamp_publication(store.items, url, published)

                logger.info(f"Farmacia {store.name}: {len(store.items)} products")
                yield store
        finally:
            if fallbacks:
                logger.info(
                    f"{fallbacks} Farmacia store(s) fell back to latest.csv: no "
                    f"archived file for {date}; their prices carry the file's "
                    f"Last-Modified date, not {date}"
                )

    @staticmethod
    def _detect_delimiter(text: str) -> str:
        """
        Detect the CSV delimiter from the header line.

        The branch and specialty shape is semicolon-delimited; the webshop
        shape is comma-delimited. The header carries no quoted field, so the
        delimiter that occurs in it is the file's delimiter.

        Args:
            text: The CSV content.

        Returns:
            ";" or ",".
        """
        header = next(iter(text.splitlines()), "")
        return ";" if ";" in header else ","

    def keep_row(self, row: dict[str, str]) -> bool:
        # The branch shape marks services with vrsta="usluga"; they are not
        # products for sale. The webshop shape has no vrsta column, so every
        # row is kept there.
        lowered = {str(k).lower(): v for k, v in row.items() if k}
        vrsta = (lowered.get("vrsta") or "").strip().lower()
        if vrsta and vrsta != "proizvod":
            return False

        # A zero-price row is skipped only when the source marks it
        # unavailable (Luna finding 2, PR #216). Every zero-price row in the
        # 2026-12-09 evidence is "nedostupno", so this changes nothing on
        # today's data; an available zero-price row is retained instead of
        # being silently hidden — fix_product_data then keeps its price an
        # honest 0 rather than substituting unit_price (Luna finding, PR
        # #216). The price is read from the same candidate headers PRICE_MAP
        # accepts, so a renamed price column cannot escape this check.
        price_text = next(
            (lowered[key] for key in PRICE_COLUMNS if key in lowered), None
        )
        if self.parse_price(price_text, required=False) == 0:
            if self.parse_bool(lowered.get("dostupnost")) is False:
                return False
        return True

    def fix_product_data(self, data: dict) -> dict:
        on_special = data.pop("on_special", None)

        # The base parser treats a 0 price as missing and substitutes
        # unit_price (base.py, fix_product_data). Farmacia's unit_price is
        # the per-litre/per-kilo price NN 101/2026 requires, not a retail
        # price: in the 2026-12-09 evidence it differs from the retail
        # price on 2,682 of the 2,722 priced rows of branch001 (a 12.05 EUR
        # spray is published as 301.25 EUR/L), so the substitution would
        # publish that unit price as the retail price — a false price
        # possibly hundreds of euros too high (Luna finding, PR #216). A 0
        # maloprodajna_cijena means the chain published no retail price;
        # keep it 0 — the "no price" value price_flags and the importer's
        # clean_price already read — instead of substituting. The chain
        # publishes either a price or 0, never an empty cell (verified
        # 2026-12-09), so only the zero case needs this guard.
        zero_price = data.get("price") == 0 and data.get("special_price") is None
        if zero_price and data.get("unit_price") is None:
            # Give the base something to substitute so it neither reads the
            # unit price nor raises "Price, special price, and unit price
            # are all missing"; the restore below puts the honest 0 back.
            data["unit_price"] = data["price"]
        data = super().fix_product_data(data)
        if zero_price:
            data["price"] = Decimal("0.00")

        # One price column plus a DA/NE flag (webshop shape): on sale rows the
        # published price is the current price, and the chain publishes no
        # separate discount amount. Mirroring the price into special_price on
        # every DA row would show an undiscounted price as a sale: the "sale
        # price" would equal the regular price with no lower reference to
        # discount from (Luna FIX finding, PR #216). The sale flag itself is
        # preserved through special_sale_type either way; a special_price is
        # stored only when the source actually provides a discount reference:
        # the anchor price (sidrena_cijena, the NN 132/2026 regular-price
        # figure) must be published and strictly above the current price, so
        # the stored special price is a real discount (the mandis rule). A DA
        # row with no anchor keeps the honest neutral state (special_price
        # None): the sale flag stands, no sale price is invented. The branch
        # shape publishes no sale flag, so this branch is dormant there.
        #
        # A 0 price means the chain published no retail price, and the base
        # parser reads a 0 special_price as none, so the mirror never runs on
        # a 0 either (Luna finding 3, PR #216).
        #
        # The gate is the explicit flag alone: sale handling runs only when
        # poseban_oblik_prodaje parsed True. OR-ing it with a populated
        # special_sale_type would treat a row the chain explicitly marked NE
        # (not a special form of sale) as on sale whenever the sale-type
        # column happens to be filled, and then store the price as a special
        # price from the anchor (Luna FIX finding, PR #216). special_sale_type
        # is still stored on every row that carries it, DA or NE; it is only
        # the sale handling that the flag gates.
        on_sale = on_special is True
        if on_sale and data.get("special_price") is None:
            price = data.get("price")
            anchor = data.get("anchor_price")
            if (
                price is not None
                and price > 0
                and anchor is not None
                and anchor > price
            ):
                data["special_price"] = price

        return data

    def get_all_products(self, date: datetime.date) -> list[Store]:
        """All stores for the date, for tests and __main__ blocks."""
        return list(self.iter_stores(date))


if __name__ == "__main__":
    logging.basicConfig(level=logging.DEBUG)
    crawler = FarmaciaCrawler()
    stores = crawler.get_all_products(datetime.date.today())
    print(stores[0])
    print(stores[0].items[0])
