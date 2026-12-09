import datetime
import logging
from urllib.parse import urljoin, urlsplit

from bs4 import BeautifulSoup

from crawler.store.models import Store

from .base import BaseCrawler, CrawlerBlocked

logger = logging.getLogger(__name__)


class VasezdravljeCrawler(BaseCrawler):
    """
    Crawler for ZU Ljekarne Vaše zdravlje (Oktal Pharma) prices.

    The chain publishes one national price list on the price list page
    https://webljekarna.vasezdravlje.com/sidrene-cijene (which redirects
    to /objava-cjenika): a stable "aktualni.csv" for the webshop's goods
    ("roba") list, refreshed in place, with no per-branch files. The page
    also links a services list ("usluge") and dated export files; the
    services list is not a product list and the dated exports are the
    same content under a name, so only the stable "aktualni.csv" outside
    the /usluge/ directory is read. NN 101/2026 requires pharmacies to
    publish daily price lists of non-prescription goods; the site serves
    the published file directly, so no product pages are scraped.

    The webshop is the chain's only store in this feed: it serves the
    whole country (the 38 physical units sell through it), so the crawl
    yields one store, the same way Prima Pharme does for its webshop
    list. The file carries no address, so the store keeps empty address
    details rather than an invented one.

    The CSV is UTF-8 with BOM, ";" delimiter, comma decimal prices.
    Columns: naziv, sifra, marka, neto_kolicina, jedinica_mjere,
    maloprodajna_cijena, posebni_oblik_prodaje,
    cijena_po_jedinici_mjere, barkod, ean_barkod, sidrena_cijena,
    naziv_posebnog_oblika_prodaje, dostupnost,
    datum_sidrene_cijene. "sidrena_cijena" is the NN 132/2026 anchor
    price and "datum_sidrene_cijene" its reference date, published per
    row. "posebni_oblik_prodaje" is the NN 101/2026 sale flag (0/1) with
    the sale name in "naziv_posebnog_oblika_prodaje" ("Kataloška
    akcija"); on sale rows the published price is the sale price.
    "dostupnost" is the availability flag (dostupno/nedostupno).

    Both barcode columns ("barkod", "ean_barkod") are empty today on
    every row, so every product gets the synthetic
    "vasezdravlje:<sifra>" code; "sifra" is never empty, so no row is
    lost to the #719 synthesis rule. "neto_kolicina" and "ean_barkod"
    are published as empty columns; a chain that drops them keeps a
    usable file (a warning beats abandoning it).

    Rows with a price of 0 are not for sale (the chain publishes them
    without a price); they are skipped, the same way Prima Pharme skips
    bundled free items.
    """

    CHAIN = "vasezdravlje"
    BASE_URL = "https://webljekarna.vasezdravlje.com"
    # Redirects to /objava-cjenika; the crawler follows the redirect.
    INDEX_URL = f"{BASE_URL}/sidrene-cijene"

    # Polite to the retailer: at least two seconds between requests.
    REQUEST_DELAY = 2.0

    PRICE_MAP = {
        "price": ("maloprodajna_cijena", False),
        "unit_price": ("cijena_po_jedinici_mjere", False),
        "anchor_price": ("sidrena_cijena", False),
    }

    FIELD_MAP = {
        "product": ("naziv", True),
        "product_id": ("sifra", True),
        "brand": ("marka", False),
        "quantity": ("neto_kolicina", False),
        "unit": ("jedinica_mjere", False),
        "barcode": ("barkod", False),
        "category": ("", False),  # not published
        "special_sale_type": ("naziv_posebnog_oblika_prodaje", False),
        # The anchor price date is published per row, not in a header
        "anchor_price_date": ("datum_sidrene_cijene", False),
    }

    # "posebni_oblik_prodaje" is the NN 101/2026 sale flag (0/1) and
    # "dostupnost" the availability flag (dostupno/nedostupno); both feed
    # the fake-sale check (#507) and the stock search (#509).
    BOOL_MAP = {
        "available": ("dostupnost", False),
        "on_special": ("posebni_oblik_prodaje", False),
    }

    REQUIRED_COLUMNS = [
        "naziv",
        "sifra",
        "marka",
        "jedinica_mjere",
        "maloprodajna_cijena",
        "cijena_po_jedinici_mjere",
        "sidrena_cijena",
        "barkod",
    ]

    # The quantity, the duplicate EAN column, the sale name, the sale
    # flag, the availability flag and the anchor date are published
    # today but are not required by NN 101/2026, so a chain that drops
    # one still has usable prices; a warning beats abandoning the file.
    OPTIONAL_COLUMNS = [
        "neto_kolicina",
        "ean_barkod",
        "naziv_posebnog_oblika_prodaje",
        "posebni_oblik_prodaje",
        "dostupnost",
        "datum_sidrene_cijene",
    ]

    def get_index(self) -> str:
        """
        Return the URL of the stable goods ("roba") list.

        The page links the stable "aktualni.csv" of the webshop's goods
        list and, separately, of its services list; only the goods one
        is read. The dated export files under the same directory carry
        the same content, so the stable link is the canonical one.

        Raises:
            ValueError: If no goods "aktualni.csv" is linked.
        """
        content = self.fetch_text(self.INDEX_URL)
        soup = BeautifulSoup(content, "html.parser")

        for link in soup.select("a[href]"):
            # The link carries a cache-busting query (?v=...), so the
            # path, not the whole href, decides the match.
            href = urljoin(self.INDEX_URL, str(link["href"]))
            path = urlsplit(href).path
            if not path.endswith("/aktualni.csv"):
                continue
            if "/usluge/" in path:
                # The services list is not a product list.
                continue
            logger.info(f"Found Vaše zdravlje price list: {href}")
            return href

        raise ValueError("No goods 'aktualni.csv' linked on the price list page")

    def iter_stores(self, date: datetime.date):
        """
        Yield the chain's store for the date, complete.

        The stable "aktualni.csv" is the chain's current list; it carries
        no publication date to match against `date`, so the file linked
        today is the list for `date` (the same way a webshop list works
        for Prima Pharme).

        Raises:
            CrawlerBlocked: Upstream is refusing our requests.
        """
        try:
            url = self.get_index()
        except ValueError as e:
            # No link on the page is a normal gap, not a format break.
            logger.info(f"No Vaše zdravlje price list link: {e}")
            return

        try:
            # UTF-8 with BOM today; utf-8-sig also reads a file without
            # one, so a BOM change does not break the parse.
            text = self.fetch_text(url, encodings=["utf-8-sig"])
        except CrawlerBlocked:
            raise
        except Exception as e:
            logger.error(f"Failed to download {url}: {e}", exc_info=True)
            return

        store = Store(
            chain=self.CHAIN,
            store_id="webshop",
            name="Ljekarne Vaše zdravlje webshop",
            store_type="webshop",
            city="",
            street_address="",
        )

        # NN 132/2026 fixes the CSV delimiter to ";". A file that
        # changed it fails loudly in check_columns rather than
        # parsing as one column.
        store.items = self.parse_csv(text, delimiter=";")
        logger.info(f"Vaše zdravlje {store.name}: {len(store.items)} products")
        yield store

    def get_all_products(self, date: datetime.date) -> list[Store]:
        """All stores for the date, for tests and __main__ blocks."""
        return list(self.iter_stores(date))

    def keep_row(self, row: dict[str, str]) -> bool:
        # Rows the chain publishes without a price (0) are not for
        # sale; skipping them keeps them out of the per-row error log.
        if self.parse_price(row.get("maloprodajna_cijena"), required=False) == 0:
            return False
        return True

    def fix_product_data(self, data: dict) -> dict:
        on_special = data.pop("on_special", None)
        data = super().fix_product_data(data)

        # One price column plus a 0/1 sale flag: on sale rows the
        # published price is the sale price, and the regular price is
        # not published. Storing the price as both regular and special
        # keeps sale rows in the neutral NO_DISCOUNT state unless a
        # reference contradicts the claim (issue #37); the fake-sale
        # check (#507) reads the flag.
        if on_special and data.get("special_price") is None:
            data["special_price"] = data["price"]

        return data


if __name__ == "__main__":
    logging.basicConfig(level=logging.DEBUG)
    crawler = VasezdravljeCrawler()
    stores = crawler.get_all_products(datetime.date.today())
    print(stores[0])
    print(stores[0].items[0])
