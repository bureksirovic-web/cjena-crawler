import datetime
import logging
import re
from typing import Generator
from urllib.parse import unquote, urljoin, urlsplit

from bs4 import BeautifulSoup

from crawler.store.models import Product, Store

from .base import BaseCrawler, CrawlerBlocked

logger = logging.getLogger(__name__)


class BigBangCrawler(BaseCrawler):
    """
    Crawler for Big Bang (electronics and home appliances).

    Big Bang publishes one national price list per day that covers all of its
    points of sale ("ZA_SVA_PRODAJNA_MJESTA" = "for all points of sale"), so
    the chain is modeled as a single store, like dm. Only the goods list
    ("ROBA") is read: the services list ("USLUGA") has a minimal header with
    no product identity, the same way Müller skips its services list.

    The index page is behind Cloudflare, which answers httpx's default
    User-Agent with a 403 but a browser User-Agent with a 200; the CSV
    downloads accept either. The base class builds its client without
    headers, so the User-Agent is set on the client in __init__.
    """

    CHAIN = "bigbang"
    BASE_URL = "https://www.bigbang.hr"
    INDEX_URL = BASE_URL + "/cjenici/"

    # A browser User-Agent: Cloudflare's WAF 403s the HTML index page for
    # httpx's default one but answers this with a 200 (2026-12-07). The CSV
    # downloads accept both, so the whole client uses it.
    USER_AGENT = (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
    )

    # At least 2 s between requests to the retailer.
    REQUEST_DELAY = 2.0

    # National single store: one price list for all points of sale
    STORE_ID = "all"
    STORE_NAME = "Big Bang"

    # 35409850545_ZA_SVA_PRODAJNA_MJESTA_ROBA_000008_20261207_0500.csv
    # The goods list ("ROBA"); the services list ("USLUGA") does not match.
    NATIONAL_ROBA_PATTERN = re.compile(
        r"_ZA_SVA_PRODAJNA_MJESTA_ROBA_(\d+)_(\d{8})_(\d{4})\.csv$"
    )

    PRICE_MAP = {
        "price": ("MALOPRODAJNA_CIJENA", False),
        "unit_price": ("CIJENA_ZA_JEDINICU_MJERE", False),
        "anchor_price": ("BAZNA_CIJENA", False),
    }

    FIELD_MAP = {
        "product": ("NAZIV", True),
        "product_id": ("SIFRA", True),
        "brand": ("MARKA", False),
        "quantity": ("NETO_KOLICINA", False),
        "unit": ("JEDINICA_MJERE", False),
        # BARKOD and EAN_BARKOD are mutually exclusive; parse_csv_row folds
        # EAN_BARKOD into BARKOD when BARKOD is empty, so the base parser (which
        # reads the first column present and does not fall through on an empty
        # value) never sees the second. Not required: a row with neither gets
        # the synthetic <chain>:<product_id> barcode at output time.
        "barcode": (("BARKOD", "EAN_BARKOD"), False),
        "category": ("", False),
    }

    # DA/NE. There is no separate special price and no name for the sale.
    BOOL_MAP = {
        "on_special": ("POSEBNI_OBLIK_PRODAJE", False),
    }

    # Without the sale flag, sale prices would pass as regular prices. At
    # least one of the two barcode columns must be present.
    REQUIRED_COLUMNS = [
        "NAZIV",
        "SIFRA",
        "MARKA",
        "JEDINICA_MJERE",
        "MALOPRODAJNA_CIJENA",
        "POSEBNI_OBLIK_PRODAJE",
        ("BARKOD", "EAN_BARKOD"),
        "BAZNA_CIJENA",
    ]

    # Both are published but empty in every row of the current national file.
    # Availability is not in the national file at all, so it is not listed
    # here: its absence is expected, not a warning (as with Kaufland).
    OPTIONAL_COLUMNS = [
        "NETO_KOLICINA",
        "CIJENA_ZA_JEDINICU_MJERE",
    ]

    # The "BAZNA_CIJENA" header states no date
    ANCHOR_PRICE_DATE = None

    def __init__(self):
        super().__init__()
        # The base client carries no User-Agent; Cloudflare 403s the index
        # page without a browser one.
        self.client.headers["User-Agent"] = self.USER_AGENT

    def get_index_links(self) -> list[str]:
        """
        Return the URLs of all links on the index page.

        Raises:
            CrawlerBlocked: Cloudflare answers the index page with a 403 even
                for the browser User-Agent.
        """
        content = self.fetch_text(self.INDEX_URL)
        soup = BeautifulSoup(content, "html.parser")
        return [
            urljoin(self.INDEX_URL, str(link["href"]))
            for link in soup.select("a[href]")
        ]

    def get_national_url(self, date: datetime.date) -> str | None:
        """
        Find the national goods list ("ROBA") for the date on the index page.

        Args:
            date: The date of the price lists

        Returns:
            The CSV URL, or None if the date has no national goods list
        """
        day_path = f"/cjenici/datoteke/{date:%Y-%m-%d}/"
        expected_date = f"{date:%Y%m%d}"

        # (time, sequence) -> URL, so a re-uploaded file replaces the earlier
        # one the same way Müller does.
        latest: dict[tuple[int, int], str] = {}
        for url in self.get_index_links():
            path = urlsplit(url).path
            if day_path not in path or not path.endswith(".csv"):
                continue

            filename = unquote(path.rsplit("/", 1)[-1])
            m = self.NATIONAL_ROBA_PATTERN.search(filename)
            if not m:
                continue

            seq, file_date, file_time = m.groups()
            # A day's folder can hold files of other days
            if file_date != expected_date:
                continue

            latest[(int(file_time), int(seq))] = url

        if not latest:
            return None

        if len(latest) > 1:
            logger.info(
                f"Big Bang has {len(latest)} national goods lists for {date}; "
                "using the latest"
            )

        return latest[max(latest)]

    def parse_csv_row(self, row: dict) -> Product:
        # BARKOD and EAN_BARKOD are mutually exclusive: exactly one is
        # populated per row (2,179 BARKOD and 27,562 EAN_BARKOD in the
        # 2026-12-07 file). The base parser reads the first column present,
        # which is BARKOD, so fold EAN_BARKOD into it when BARKOD is empty.
        if not (row.get("BARKOD") or "").strip():
            row = dict(row)
            row["BARKOD"] = (row.get("EAN_BARKOD") or "").strip()
        return super().parse_csv_row(row)

    def fix_product_data(self, data: dict) -> dict:
        on_special = data.pop("on_special", None)
        data = super().fix_product_data(data)

        # One price column plus a DA/NE flag: on sale rows the published price
        # is the sale price, and the regular price is not published. The
        # importer stores the published price as both regular and special
        # price, so sale rows arrive with special_price set (as with Müller
        # and Konzum).
        if on_special:
            data["special_price"] = data["price"]

        return data

    def iter_stores(self, date: datetime.date) -> Generator[Store, None, None]:
        url = self.get_national_url(date)
        if url is None:
            logger.info(f"No Big Bang national price list for {date}")
            return

        try:
            content = self.fetch_text(url, encodings=["utf-8"])
            products = self.parse_csv(content, delimiter=";")
        except CrawlerBlocked:
            raise
        except Exception as e:
            logger.error(f"Error processing Big Bang price list: {e}", exc_info=True)
            return

        store = Store(
            chain=self.CHAIN,
            store_id=self.STORE_ID,
            name=self.STORE_NAME,
            store_type="store",
            city="",
            street_address="",
            zipcode="",
            items=products,
        )
        yield store


if __name__ == "__main__":
    logging.basicConfig(level=logging.DEBUG)
    crawler = BigBangCrawler()
    stores = crawler.get_all_products(datetime.date.today())
    print(stores[0])
    print(stores[0].items[0])
