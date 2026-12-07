import datetime
import logging
import re
from typing import Any, Generator, Optional

from crawler.store.models import Store

from .base import BaseCrawler, CrawlerBlocked

logger = logging.getLogger(__name__)


class IntersportCrawler(BaseCrawler):
    """
    Crawler for Intersport store and webshop prices.

    Intersport publishes one CSV per store per day plus one webshop CSV, under
    ``https://www.intersport.hr/media/pricelist/hr_hr/<YYYY-MM-DD>/<file>.csv``.
    The listing page (www.intersport.hr/cjenici) is a Cloudflare Turnstile JS
    SPA, but the ``/media/pricelist`` files and the ``fetchPriceLists`` API
    behind it are ungated (verified 2026-12-07: plain curl HTTP 200/206, no
    challenge). The file names change every day (they embed a sequence number
    and a publication time), so the file list is discovered through the API:

        POST https://www.intersport.hr/api/intersport/shared/Api/fetchPriceLists

    which answers with roughly the last 31 days, each a list of files with a
    URL, a store label and an ``isWebshop`` flag. The API ignores any date
    filter, so the entries are filtered client-side.

    The CSV is UTF-8 with BOM, semicolon-separated, and carries the NN
    101/2026 schema in ten columns:

        NAZIV PROIZVODA; ŠIFRA PROIZVODA; MARKA PROIZVODA; JEDINICA MJERE;
        CIJENA ZA JEDINICU MJERE; MPC ZA VRIJEME POSEBNOG OBLIKA PRODAJE;
        NAZIV POSEBNOG OBLIKA; SIDRENA CIJENA; BARKOD; DOSTUPNOST

    There is no plain "regular price" column and no boolean sale flag. The
    single price column ("MPC ZA VRIJEME POSEBNOG OBLIKA PRODAJE") holds the
    current selling price on every row: on a sale row it is the sale price and
    is lower than "SIDRENA CIJENA" (the anchor/reference price); on a non-sale
    row it equals the anchor. A row is on sale exactly when "NAZIV POSEBNOG
    OBLIKA" (the sale name, "Akcija" in every sale row measured) is non-empty,
    so the sale price is mirrored into ``special_price`` from the published
    price (the same pattern as Pevex and Mueller, issue #37).

    "CIJENA ZA JEDINICU MJERE" (the unit price) is published but empty on all
    but a handful of rows; when empty the base class falls back to the price.
    "JEDINICA MJERE" is "KOM" on every row. No quantity, no category and no
    anchor-price date are published, so they are left empty/None rather than
    invented. "DOSTUPNOST" is dostupno/nedostupno.
    """

    CHAIN = "intersport"
    # The published files live under this path (issue #543).
    BASE_URL = "https://www.intersport.hr/media/pricelist/hr_hr"
    # The ungated API the Turnstile SPA uses to list the files per day.
    API_URL = "https://www.intersport.hr/api/intersport/shared/Api/fetchPriceLists"

    # The site fronts everything with Cloudflare; send a browser user agent.
    USER_AGENT = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    )

    # Be polite: at least 1 s between requests to the same host (44 files/day).
    REQUEST_DELAY = 1.0

    # Cloudflare fronts the whole site and intermittently answers 403
    # "Just a moment..." challenges to non-browser clients (measured on CI:
    # the GitHub runner got a 403 on the API while the rig got 200, the same
    # pattern Pevex documents). A challenge 403 is transient, not a ban:
    # retry it like any other rate limit. A sustained 403 exhausts
    # MAX_RETRIES and fails the chain with the last status.
    BLOCKED_STATUS = frozenset()
    RETRY_STATUS = frozenset({408, 425, 429, 403})

    # NN 101/2026 fields. Intersport publishes no regular-price column and no
    # boolean sale flag; the sale is carried by the sale-name column and the
    # price column doubles as the sale price (see the class docstring).
    PRICE_MAP = {
        # The only price column: the current selling price on every row.
        "price": ("MPC ZA VRIJEME POSEBNOG OBLIKA PRODAJE", False),
        # Published but empty on almost every row; the base class falls back
        # to the price when it is empty.
        "unit_price": ("CIJENA ZA JEDINICU MJERE", False),
        "anchor_price": ("SIDRENA CIJENA", False),
    }

    FIELD_MAP = {
        "product": ("NAZIV PROIZVODA", True),
        "product_id": ("ŠIFRA PROIZVODA", True),
        "brand": ("MARKA PROIZVODA", False),
        "unit": ("JEDINICA MJERE", False),
        "barcode": ("BARKOD", False),
        # Not published by Intersport.
        "category": ("", False),
        # The sale name ("Akcija"); empty on non-sale rows.
        "special_sale_type": ("NAZIV POSEBNOG OBLIKA", False),
    }

    # Availability is dostupno/nedostupno. There is no boolean sale-flag
    # column, so no on_special entry here (see fix_product_data).
    BOOL_MAP = {
        "available": ("DOSTUPNOST", False),
    }

    # The columns a file must carry to be an Intersport price list. Losing one
    # is a breaking format change: the file is abandoned and an error logged.
    REQUIRED_COLUMNS = [
        "NAZIV PROIZVODA",
        "ŠIFRA PROIZVODA",
        "JEDINICA MJERE",
        "MPC ZA VRIJEME POSEBNOG OBLIKA PRODAJE",
        "BARKOD",
        "SIDRENA CIJENA",
    ]

    # Expected but processable without. Availability is deliberately optional:
    # a file that drops it must still parse with available=None (issue #543:
    # "available=None if no column"), not be abandoned.
    OPTIONAL_COLUMNS = [
        "MARKA PROIZVODA",
        "CIJENA ZA JEDINICU MJERE",
        "NAZIV POSEBNOG OBLIKA",
        "DOSTUPNOST",
    ]

    # "<PREFIX>_<store_id>_..." where the prefix is PRODAVAONICA (store) or
    # WEBTRGOVINA (webshop). The store id is the first numeric token.
    FILENAME_STORE_ID = re.compile(r"^(?:PRODAVAONICA|WEBTRGOVINA)_(?P<store_id>\d+)")

    def __init__(self):
        super().__init__()
        self.client.headers.update(
            {
                "User-Agent": self.USER_AGENT,
                "Accept-Language": "hr,en;q=0.9",
            }
        )

    def fix_product_data(self, data: dict[str, Any]) -> dict[str, Any]:
        """
        Clean and transform product data, Intersport specific.

        Intersport publishes no quantity and no category, so they are filled
        with empty strings (the Product model requires them).

        The chain publishes no boolean sale flag; the sale-name column marks a
        sale, and on a sale row the published price is the sale price, so it is
        mirrored into special_price (the Pevex/Mueller pattern, issue #37).
        """
        # Quantity and category are not published by this chain.
        data["quantity"] = ""

        data = super().fix_product_data(data)

        # A non-empty sale name means the row is on sale, and the published
        # price on such a row is the sale price.
        if data.get("special_sale_type"):
            data["special_price"] = data["price"]

        return data

    def get_index(self, date: datetime.date) -> list[dict[str, Any]]:
        """
        Return the file metadata for every published price list on the date.

        The fetchPriceLists API answers with roughly the last 31 days and
        ignores any date filter, so the entries are filtered client-side. Each
        returned dict is one file's metadata: "url", "fileName", "label" and
        "isWebshop".

        Raises:
            ValueError: If no files are published for the date.
        """
        entries = self.post_json(self.API_URL, {})

        files: list[dict[str, Any]] = []
        available: set[datetime.date] = set()
        for entry in entries:
            d = entry.get("date") or {}
            try:
                entry_date = datetime.date(d["year"], d["month"], d["day"])
            except (KeyError, TypeError, ValueError):
                continue
            available.add(entry_date)
            if entry_date != date:
                continue
            files.extend(entry.get("files") or [])

        if not files:
            raise ValueError(
                f"No Intersport price lists found for {date} "
                f"(available: {[d.isoformat() for d in sorted(available)]})"
            )

        logger.info(f"Found {len(files)} Intersport price lists for {date}")
        return files

    def build_store(self, file_info: dict[str, Any]) -> Store:
        """
        Build a Store from one file's API metadata (label, isWebshop, name).

        The store id is the numeric token after the file-name prefix. The
        store name and address come from the published "label"; the webshop
        file carries an empty label.
        """
        file_name = str(file_info.get("fileName", ""))
        m = self.FILENAME_STORE_ID.match(file_name)
        store_id = m["store_id"] if m else ""

        if file_info.get("isWebshop") or not (file_info.get("label") or []):
            return Store(
                chain=self.CHAIN,
                store_id=store_id or "webshop",
                name="Intersport webshop",
                store_type="webshop",
                city="",
                street_address="",
                zipcode="",
                items=[],
            )

        # The label is "NAME, street, zipcode city".
        segments = [s.strip() for s in str(file_info["label"][0]).split(",")]
        name = segments[0] if segments and segments[0] else self.CHAIN
        street = segments[1] if len(segments) > 1 else ""
        zipcode = ""
        city = ""
        if len(segments) > 2:
            m = re.match(r"(\d{5})\s+(.*)", segments[2])
            if m:
                zipcode, city = m.group(1), m.group(2)
            else:
                city = segments[2]

        return Store(
            chain=self.CHAIN,
            store_id=store_id,
            name=name,
            store_type="store",
            city=city,
            street_address=street,
            zipcode=zipcode,
            items=[],
        )

    def get_store_prices(self, file_info: dict[str, Any]) -> Optional[Store]:
        """
        Download and parse one store's CSV price list.

        Returns the store with its products, or None if the download or the
        CSV cannot be parsed.

        Raises:
            CrawlerBlocked: Upstream is refusing our requests.
        """
        url = str(file_info.get("url", ""))
        try:
            text = self.fetch_text(url, encodings=["utf-8-sig", "utf-8"])
        except CrawlerBlocked:
            raise
        except Exception as e:
            logger.error(f"Failed to download {url}: {e}", exc_info=True)
            return None

        try:
            store = self.build_store(file_info)
            store.items = self.parse_csv(text, delimiter=";")
        except Exception as e:
            logger.error(f"Failed to parse {url}: {e}", exc_info=True)
            return None

        return store

    def iter_stores(self, date: datetime.date) -> Generator[Store, None, None]:
        """
        Yield the chain's stores for the date, one at a time.

        crawl_chain writes each store as it comes and drops it, so only about
        one store is kept in memory.
        """
        try:
            files = self.get_index(date)
        except CrawlerBlocked as e:
            logger.error(f"Stopping the Intersport crawl: {e}")
            return

        for file_info in files:
            try:
                store = self.get_store_prices(file_info)
            except CrawlerBlocked as e:
                logger.error(f"Stopping the Intersport crawl: {e}")
                break
            if store:
                yield store

    def get_all_products(self, date: datetime.date) -> list[Store]:
        """
        Main method to fetch and parse all products from the price lists.

        Args:
            date: The date for which to fetch the price lists

        Returns:
            List of Store objects, each containing its products

        Raises:
            ValueError: If no price lists are found for the date
        """
        return list(self.iter_stores(date))


if __name__ == "__main__":
    logging.basicConfig(level=logging.DEBUG)
    crawler = IntersportCrawler()
    stores = crawler.get_all_products(datetime.date.today())
    print(stores[0])
    print(len(stores[0].items))
