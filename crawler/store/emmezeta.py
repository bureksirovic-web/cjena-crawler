import datetime
import logging
import re
from decimal import Decimal
from typing import Generator
from urllib.parse import unquote, urljoin, urlsplit

from bs4 import BeautifulSoup

from crawler.store.models import Product, Store

from .base import BaseCrawler, CrawlerBlocked

logger = logging.getLogger(__name__)


class EmmezetaCrawler(BaseCrawler):
    """
    Crawler for Emmezeta (DIY and electronics stores).

    Emmezeta publishes one CSV per store per day on an S3 bucket, listed on a
    static index page. The files follow the NN 132/2026 column names ("Šifra
    robe", "Marka robe", "Bazna cijena") and keep the two dated "Sidrena
    cijena" columns of NN 101/2026 beside them. The catalogue is national:
    the per-store files differ only trivially (one row between two stores on
    2026-12-07), and the store is identified by the code in the file name.

    The chain publishes no availability column, so `available` stays None and
    is never read as "unavailable" (NN 132/2026, issue #509).
    """

    CHAIN = "emmezeta"
    BASE_URL = "https://www.emmezeta.hr"
    INDEX_URL = "https://s3.emmezeta.hr/csv/csv_list.html"

    # Emmezeta__30777726033_Specijalizirana-prodavaonica-neprehrambenih-
    #   proizvoda_Vukovarska-26_DU_ROBA_23_20261207_0013.csv
    # Since 2026-11-20 the name carries a double underscore after "Emmezeta";
    # single-underscore files from 2026-11-18/19 must match too, so the
    # pattern anchors on the tail, not the head. "ROBA" is the goods list;
    # the "USLUGE" (services) twin does not match and is skipped. The store
    # code may be percent-encoded (%C5%BDI = ŽI); the location part carries
    # hyphens, never underscores.
    FILE_PATTERN = re.compile(r"_([^_]+)_ROBA_(\d+)_(\d{8})_(\d{4})\.csv$")

    # The dated anchor columns of NN 101/2026 and its amendment. A row fills
    # at most one of them (29 rows the 2025 one, 212,825 the 2026 one on
    # 2026-12-07), which states the NN reference date of the row.
    ANCHOR_2025_COLUMN = "Sidrena cijena na 02.05.2025"
    ANCHOR_2026_COLUMN = "Sidrena cijena na 10.09.2026"
    ANCHOR_2025_DATE = "2025-05-02"
    ANCHOR_2026_DATE = "2026-09-10"

    # Loyalty-card activations, gift bags and displays (0,01-0,03 € on
    # 2026-12-07), as in Mueller.
    MIN_PRICE = Decimal("0.05")

    # Politeness: at most one request per ~2 s towards the bucket.
    REQUEST_DELAY = 2.0

    PRICE_MAP = {
        "price": ("Maloprodajna cijena robe", False),
        "unit_price": ("Cijena za jedinicu mjere robe", False),
        # The NN 132/2026 anchor column, filled on every row: on sale rows it
        # is the pre-sale regular price (3,659 of 3,659 DA rows on
        # 2026-12-07), on the others it equals the current price
        # (213,939 of 213,939 NE rows). The header states no date; the
        # reference date comes from the dated sidrena columns per row.
        "anchor_price": ("Bazna cijena robe", False),
    }

    FIELD_MAP = {
        "product": ("Naziv robe", True),
        "product_id": ("Šifra robe", True),
        # The brand is empty on 63% of the rows (2026-12-07).
        "brand": ("Marka robe", False),
        "quantity": ("Neto količina", False),
        "unit": ("Jedinica mjere robe", False),
        # 2,506 rows have a Barkod but no EAN, never the reverse
        # (2026-12-07), so Barkod is the primary; EAN is kept as the
        # accepted alternative spelling of the same field.
        "barcode": ("Barkod robe", False),
        "category": ("", False),
    }

    # DA/NE. There is no separate special price and no name for the sale.
    BOOL_MAP = {
        "on_special": ("Posebni oblik prodaje", False),
    }

    # Without the flag, sale prices would pass as regular prices.
    REQUIRED_COLUMNS = [
        "Naziv robe",
        "Šifra robe",
        "Marka robe",
        "Jedinica mjere robe",
        "Maloprodajna cijena robe",
        "Posebni oblik prodaje",
        "Barkod robe",
        "Bazna cijena robe",
    ]

    # The chain may drop the columns NN 101/2026 made optional, or the
    # alternative barcode spelling; parsing continues without them.
    OPTIONAL_COLUMNS = [
        "Neto količina",
        "Cijena za jedinicu mjere robe",
        "EAN barkod robe",
        ANCHOR_2025_COLUMN,
        ANCHOR_2026_COLUMN,
    ]

    # The "Bazna cijena robe" header states no date; the NN reference dates
    # come from the per-row sidrena columns (see parse_csv_row).
    ANCHOR_PRICE_DATE = None

    def __init__(self):
        super().__init__()
        self._skipped_low_price = 0

    def get_index_links(self) -> list[str]:
        """Return the URLs of all links on the index page."""
        content = self.fetch_text(self.INDEX_URL)
        soup = BeautifulSoup(content, "html.parser")
        return [
            urljoin(self.INDEX_URL, str(link["href"]))
            for link in soup.select("a[href]")
        ]

    def get_store_urls(self, date: datetime.date) -> dict[str, str]:
        """
        Find the goods CSV of each store for the date on the index page.

        The USLUGE (services) files do not match FILE_PATTERN and are
        skipped; the index keeps several days of files, so the date in the
        name filters them. A store exported twice a day keeps its latest
        file, by export time then sequence number.

        Args:
            date: The date of the price lists

        Returns:
            CSV URL by store code; empty if the date has no price lists
        """
        expected_date = f"{date:%Y%m%d}"

        latest: dict[str, tuple[tuple[str, int], str]] = {}
        other_dates = 0
        for url in self.get_index_links():
            path = urlsplit(url).path
            if not path.endswith(".csv"):
                continue

            filename = unquote(path.rsplit("/", 1)[-1])
            m = self.FILE_PATTERN.search(filename)
            if not m:
                # USLUGE files, and anything the format does not describe
                continue

            store_id, number, file_date, time = m.groups()

            if file_date != expected_date:
                other_dates += 1
                continue

            version = (time, int(number))

            # A changed price list for the same day replaces the earlier one
            if store_id in latest:
                logger.info(f"Emmezeta {store_id} has more than one file for {date}")
                if version < latest[store_id][0]:
                    continue
            latest[store_id] = (version, url)

        if other_dates:
            logger.warning(
                f"Emmezeta: skipped {other_dates} file(s) on the index "
                f"that are not for {date}"
            )

        return {store_id: url for store_id, (_, url) in latest.items()}

    def keep_row(self, row: dict[str, str]) -> bool:
        # Loyalty-card activations, gift bags, displays. An empty or
        # unreadable price is kept, so parse_csv_row reports it.
        price = self.parse_price(row.get("Maloprodajna cijena robe"), required=False)
        if price is not None and price < self.MIN_PRICE:
            self._skipped_low_price += 1
            return False

        return True

    def _row_anchor_date(self, row: dict) -> str | None:
        """The NN reference date the row's anchor refers to, if it states one.

        A row fills at most one of the two dated sidrena columns; the bazna
        column itself carries no date. Caveat (2026-12-07): on 5,156 rows the
        bazna value differs from the dated sidrena value — bazna is the
        current regular price, the sidrena column the historical reference —
        so the date states the NN reference date, not necessarily the exact
        date of the bazna value.
        """
        lowered = {k.lower(): v for k, v in row.items()}
        for column, iso in (
            (self.ANCHOR_2025_COLUMN, self.ANCHOR_2025_DATE),
            (self.ANCHOR_2026_COLUMN, self.ANCHOR_2026_DATE),
        ):
            if (lowered.get(column.lower()) or "").strip():
                return iso
        return None

    def parse_csv_row(self, row: dict) -> Product:
        product = super().parse_csv_row(row)

        # The NN reference date is stated per row by which sidrena column is
        # filled; fix_product_data leaves the date empty, and here it is set
        # from the row. Rows with no anchor keep no date.
        if product.anchor_price is not None:
            product.anchor_price_date = self._row_anchor_date(row)

        return product

    def fix_product_data(self, data: dict) -> dict:
        on_special = data.pop("on_special", None)
        data = super().fix_product_data(data)

        # One price column plus a DA/NE flag: on sale rows the published
        # price is the sale price, and Bazna cijena is the regular price.
        # Mirror the sale price into special_price to keep the "on sale"
        # signal for the fake-sale checks (issue #507).
        if on_special:
            data["special_price"] = data["price"]

        return data

    def iter_stores(self, date: datetime.date) -> Generator[Store, None, None]:
        store_urls = self.get_store_urls(date)
        if not store_urls:
            logger.info(f"No Emmezeta price list for {date}")
            return

        for store_id, url in sorted(store_urls.items()):
            try:
                content = self.fetch_text(url, encodings=["utf-8-sig", "windows-1250"])
                # PostgreSQL rejects NUL in text. The files carry none today
                # (2026-12-07), but the strip is cheap and Mueller needs it.
                products = self.parse_csv(content.replace("\x00", ""), delimiter=";")
            except CrawlerBlocked:
                raise
            except Exception as e:
                logger.error(
                    f"Error processing Emmezeta store {store_id}: {e}", exc_info=True
                )
                continue

            # enrichment/stores.csv has no emmezeta rows yet, so the stores
            # come out with empty details and a warning (follow-up issue).
            store = self.get_mapped_store(store_id, f"Emmezeta {store_id}")
            store.items = products
            yield store

        logger.info(
            f"Emmezeta: skipped {self._skipped_low_price} rows priced below "
            f"{self.MIN_PRICE} € (loyalty-card activations, gift bags, displays)"
        )


if __name__ == "__main__":
    logging.basicConfig(level=logging.DEBUG)
    crawler = EmmezetaCrawler()
    stores = crawler.get_all_products(datetime.date.today())
    print(stores[0])
    print(stores[0].items[0])
