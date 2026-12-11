import datetime
import logging
import re
from urllib.parse import urljoin

from bs4 import BeautifulSoup

from crawler.store.models import Product, Store

from .base import BaseCrawler, CrawlerBlocked

logger = logging.getLogger(__name__)


class LjekarnesmzCrawler(BaseCrawler):
    """
    Crawler for Ljekarne Sisačko-moslavačke županije (SMŽ county pharmacy
    chain) prices.

    The chain publishes daily price lists on https://ljekarnesmz.hr/bazne-
    cijene/: one collapsible block per pharmacy, each with a "current"
    download link (a stable query URL, ?bazna_cijena_vazeci=<oznaka>&
    vrsta=roba) and an archive of the roughly last 15 days. Only the
    published files are read; product pages are never scraped.

    The index page states the company name and OIB in a header, and per
    pharmacy the location name (the block's h2, which may carry a town,
    e.g. "Ljekarna 5 · Lekenik"), the full street address and postcode in
    a meta span ("Zagrebačka ulica 77, 44272 Lekenik · Oznaka: Ljekarna5")
    and the chain's own store code after "Oznaka:". A pharmacy that is
    closed or has published nothing carries no current link and is
    skipped. The census counts 11 pharmacies; the page carried 7 feeds
    plus one closed location on 2026-12-08.

    The site 403s some non-browser clients (measured 2026-12-08: curl's
    UA 403, httpx's default UA 200), so a browser user agent is set and a
    403 is retried as a rate limit rather than treated as a ban (Pevex
    convention).

    The CSVs are UTF-8 without BOM, CRLF, ";" delimiter, dot decimal
    prices, and carry the NN 101/2026 header plus two extra columns:

        naziv; sifra; marka; neto_kolicina; jedinica_mjere;
        maloprodajna_cijena; poseban_oblik_prodaje;
        cijena_za_jedinicu_mjere; barkod; ean_barkod; bazna_cijena;
        datum_bazne_cijene

    "bazna_cijena" is the NN 132/2026 base (anchor) price; unlike
    Ljekarne Srce, this chain publishes its reference date per row in
    "datum_bazne_cijene" (ISO), which parse_anchor_date reads per row, so
    ANCHOR_PRICE_DATE stays None. "poseban_oblik_prodaje" is the NN
    101/2026 sale flag (DA/NE shape); the chain publishes it NE on every
    row measured so far. No availability column is published, so it stays
    None rather than being read as false. "neto_kolicina" is published
    empty on every row measured so far.

    "ean_barkod" mostly duplicates "barkod" but not always: on 6 rows of
    the 7 files of 2026-12-08 the two differ and "barkod" carries a
    truncated or internal code while "ean_barkod" carries a valid
    EAN-13 (e.g. barkod "889425032" vs ean_barkod "3859889425032", the
    latter the last nine digits' parent GTIN with a valid check digit).
    The EAN form is preferred whenever both are present and differ; where
    only "barkod" is present it is kept as published.

    Rows with a price of 0 are not for sale (the chain publishes them
    without a price); they are skipped, the same way Ljekarne Srce skips
    them. None of the 2026-12-08 files carries one, so the skip path is
    armed but dormant.
    """

    CHAIN = "ljekarne_smz"
    USE_CHAIN_ID_FOR_INVALID_GTIN = True
    BASE_URL = "https://ljekarnesmz.hr"
    INDEX_URL = f"{BASE_URL}/bazne-cijene/"

    # Polite to the retailer: at least two seconds between requests.
    REQUEST_DELAY = 2.0

    # The site answers some non-browser clients with a plain 403 page.
    USER_AGENT = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    )

    # A 403 here is a client filter, not a ban: retry it like any other
    # rate limit. A sustained 403 exhausts MAX_RETRIES and fails the chain
    # with the last status (Pevex convention).
    BLOCKED_STATUS = frozenset()
    RETRY_STATUS = frozenset({408, 425, 429, 403})

    # The current file name ends with "_YYYYMMDD_HHMM.csv"; the date
    # selects the day's file for a pharmacy.
    FILE_DATE_PATTERN = re.compile(r"_(\d{8})_\d{4}\.csv$", re.IGNORECASE)
    # The meta span's address ends with "<postcode> <city>", e.g.
    # "Zagrebačka ulica 77, 44272 Lekenik".
    ZIP_CITY_PATTERN = re.compile(r"^(\d{5})\s+(.+)$")
    # The store code is stated after "Oznaka:" in the meta span.
    OZNAKA_PATTERN = re.compile(r"^Oznaka:\s*(.+)$", re.IGNORECASE)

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
        "barcode": ("barkod", False),
        "category": ("", False),  # not published
        # The anchor price date is published per row, not in a header
        "anchor_price_date": ("datum_bazne_cijene", False),
    }

    # "poseban_oblik_prodaje" is the NN 101/2026 sale flag (DA/NE); it
    # feeds the fake-sale check (#507). The chain publishes no
    # availability column today, so #509 has nothing to read yet; the
    # flag column is optional so a change there does not abandon files.
    BOOL_MAP = {
        "on_special": ("poseban_oblik_prodaje", False),
    }

    REQUIRED_COLUMNS = [
        "naziv",
        "sifra",
        "marka",
        "maloprodajna_cijena",
        "cijena_za_jedinicu_mjere",
        "bazna_cijena",
        "barkod",
        "jedinica_mjere",
    ]

    # Not required by NN 101/2026, or empty in every measured file: a
    # warning beats abandoning the file. "ean_barkod" mostly duplicates
    # "barkod" and is row-optional; "datum_bazne_cijene" is row-optional
    # even though every measured row carries it.
    OPTIONAL_COLUMNS = [
        "neto_kolicina",
        "poseban_oblik_prodaje",
        "ean_barkod",
        "datum_bazne_cijene",
    ]

    # No header states an anchor date; each row carries one in
    # datum_bazne_cijene, which parse_anchor_date reads per row.
    ANCHOR_PRICE_DATE = None

    def __init__(self):
        super().__init__()
        self.client.headers.update(
            {
                "User-Agent": self.USER_AGENT,
                "Accept-Language": "hr,en;q=0.9",
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            }
        )

    def get_index(self, date: datetime.date) -> list[tuple[str, Store]]:
        """
        Return (download URL, store) pairs for the date's files.

        The store metadata (name, address, postcode, store code) comes
        from the index page's pharmacy block, not from the file name: the
        page states the address in full, the file name only a
        diacritic-free slug. The store code (Oznaka) is the store ID.

        Raises:
            ValueError: If no file for the date is linked.
        """
        day = f"{date:%Y%m%d}"
        content = self.fetch_text(self.INDEX_URL)
        soup = BeautifulSoup(content, "html.parser")

        entries: list[tuple[str, Store]] = []
        available: set[str] = set()

        for block in soup.select("details[data-sid-location]"):
            link = block.select_one(".sid-current__file a[href]")
            if link is None:
                # Closed, or no list published: nothing to read.
                continue

            filename = link.get_text(strip=True)
            m = self.FILE_DATE_PATTERN.search(filename)
            if m is None:
                logger.warning(f"Skipping {filename}: no date in file name")
                continue
            file_day = m.group(1)
            available.add(file_day)
            if file_day != day:
                continue

            store = self._store_from_block(block, filename)
            if store is None:
                continue
            # Resolve the link against INDEX_URL (Luna #215 finding): the
            # page publishes absolute URLs today (measured 2026-12-09),
            # but the crawler docs describe the download link as a
            # query-only URL (?bazna_cijena_vazeci=<oznaka>&vrsta=roba),
            # which would fail to download passed through unchanged.
            # urljoin leaves absolute URLs untouched and resolves a
            # query-only href against the index, so both forms work.
            entries.append((urljoin(self.INDEX_URL, str(link["href"])), store))

        if not entries:
            raise ValueError(
                f"No price list found for {date} "
                f"(available: {sorted(available, reverse=True)})"
            )

        logger.info(f"Found {len(entries)} Ljekarne SMŽ price list(s) for {date}")
        return entries

    def _store_from_block(self, block, filename: str) -> Store | None:
        """
        Build the store from its index-page block.

        Args:
            block: The pharmacy's details element on the index page.
            filename: The current file name from the link text; only used
                for the log message.

        Returns:
            Store without products, or None when the block carries no
            address.
        """
        name_el = block.select_one("h2")
        if name_el is None:
            logger.warning(f"Pharmacy block has no name, skipping: {filename}")
            return None

        meta_el = block.select_one(".sid-object__meta")
        meta = meta_el.get_text(" ", strip=True) if meta_el else ""

        # "Zagrebačka ulica 77, 44272 Lekenik · Oznaka: Ljekarna5"
        address_part, _, oznaka_part = meta.partition("·")
        street, _, city_part = address_part.strip().rpartition(",")
        city, zipcode = "", ""
        m = self.ZIP_CITY_PATTERN.match(city_part.strip())
        if m:
            zipcode, city = m.group(1), m.group(2).strip()
        elif city_part.strip():
            city = city_part.strip()

        oznaka = ""
        m = self.OZNAKA_PATTERN.match(oznaka_part.strip())
        if m:
            oznaka = m.group(1).strip()
        if not oznaka:
            # Fall back to the block attribute, which carries the same code.
            oznaka = block.get("data-sid-location", "")

        if not street.strip():
            logger.warning(
                f"Pharmacy {oznaka} block has no address, skipping: {filename}"
            )
            return None

        return Store(
            chain=self.CHAIN,
            store_id=oznaka,
            name=name_el.get_text(strip=True),
            store_type="pharmacy",
            city=city,
            street_address=street.strip(),
            zipcode=zipcode,
        )

    def iter_stores(self, date: datetime.date):
        """
        Yield the chain's pharmacies for the date, each one when complete.

        Raises:
            CrawlerBlocked: Upstream is refusing our requests.
        """
        try:
            entries = self.get_index(date)
        except ValueError as e:
            # No file for the date is a normal gap, not a format break.
            logger.info(f"No Ljekarne SMŽ price list for {date}: {e}")
            return

        for url, store in entries:
            try:
                # UTF-8 without BOM today; utf-8-sig also reads a BOM if
                # the chain ever adds one.
                text = self.fetch_text(url, encodings=["utf-8-sig"])
            except CrawlerBlocked:
                raise
            except Exception as e:
                logger.error(f"Failed to download {url}: {e}", exc_info=True)
                continue

            # NN 101/2026 fixes the CSV delimiter to ";". A file that
            # changed it fails loudly in check_columns rather than
            # parsing as one column.
            store.items = self.parse_csv(text, delimiter=";")
            logger.info(f"Ljekarne SMŽ {store.name}: {len(store.items)} products")
            yield store

    def get_all_products(self, date: datetime.date) -> list[Store]:
        """All stores for the date, for tests and __main__ blocks."""
        return list(self.iter_stores(date))

    def keep_row(self, row: dict[str, str]) -> bool:
        # Rows the chain publishes without a price (0.00) are not for
        # sale; skipping them keeps them out of the per-row error log.
        if self.parse_price(row.get("maloprodajna_cijena"), required=False) == 0:
            return False
        return True

    def parse_csv_row(self, row: dict) -> Product:
        # "ean_barkod" carries the full EAN where the chain publishes one;
        # "barkod" sometimes carries a truncated or internal code instead
        # (measured 2026-12-08: 6 rows across 7 files). Prefer the EAN
        # form whenever it is present and the two differ; keep "barkod"
        # as published when the EAN column is empty.
        row = dict(row)
        ean = (row.get("ean_barkod") or "").strip()
        barkod = (row.get("barkod") or "").strip()
        if ean and (not barkod or ean != barkod):
            row["barkod"] = ean
        return super().parse_csv_row(row)

    def fix_product_data(self, data: dict) -> dict:
        on_special = data.pop("on_special", None)
        data = super().fix_product_data(data)

        # One price column plus a DA/NE flag: on sale rows the published
        # price is the sale price, and the regular price is the anchor
        # price. Storing the price as both regular and special keeps sale
        # rows in the neutral NO_DISCOUNT state unless a reference
        # contradicts the claim (issue #37); the fake-sale check (#507)
        # reads the flag. The chain publishes the flag NE so far, so this
        # branch is armed but dormant.
        if on_special and data.get("special_price") is None:
            data["special_price"] = data["price"]

        return data


if __name__ == "__main__":
    logging.basicConfig(level=logging.DEBUG)
    crawler = LjekarnesmzCrawler()
    stores = crawler.get_all_products(datetime.date.today())
    print(stores[0])
    print(stores[0].items[0])
