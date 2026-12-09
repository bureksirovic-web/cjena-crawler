import datetime
import logging
import re

from bs4 import BeautifulSoup

from crawler.store.models import Store

from .base import BaseCrawler, CrawlerBlocked

logger = logging.getLogger(__name__)


class JoukhadarCrawler(BaseCrawler):
    """
    Crawler for Ljekarne Joukhadar (incl. Avicenna) prices.

    The chain publishes one price list per pharmacy at
    https://www.ljekarne-joukhadar.hr/cjenik: the index page holds one
    block per branch (`div.block.pricelist-section`, id `pricelist-NNN`)
    with the branch name and address in the block title, a "Preuzmi CSV"
    link to the stable current file `/cjenik/NNN/latest.csv`, and an
    archive of the last 15 days. The census (issue #966) lists 49 feed
    URLs for the chain's ~43 pharmacies (the extra units are the
    webshop-facing Avicenna branches and partner outlets).

    Only the stable `latest.csv` per branch is read; the dated archive
    files are the same shape and not needed for a daily crawl.

    The CSV is UTF-8 (no BOM), CRLF, ";" delimiter, dot decimal prices,
    and has the same ERP shape as Ljekarne Srce: naziv, sifra, marka,
    neto_kolicina, jedinica_mjere, maloprodajna_cijena,
    poseban_oblik_prodaje, cijena_za_jedinicu_mjere, barkod,
    ean_barkod, bazna_cijena. "bazna_cijena" is the NN 132/2026 base
    (anchor) price; the header states no reference date, so
    ANCHOR_PRICE_DATE stays None. "poseban_oblik_prodaje" is the NN 101
    /2026 sale flag (DA/NE shape); the chain publishes it empty so far.
    No availability column is published.

    Unlike Ljekarne Srce, where "ean_barkod" duplicates "barkod", here
    the two columns disagree: "barkod" is sometimes a short chain-internal
    code (7-8 digits) or carries a leading apostrophe, while
    "ean_barkod" carries the full EAN wherever both are published. The
    full EAN wins when present; "barkod" is the fallback, and rows with
    neither get the synthesized chain code.

    Rows with a price of 0 are not for sale (the chain publishes them
    without a price); they are skipped, the same way Ljekarne Srce does.

    Scope per the census: OTC, cosmetics, supplements (Rx excluded).
    """

    CHAIN = "joukhadar"
    BASE_URL = "https://www.ljekarne-joukhadar.hr"
    INDEX_URL = f"{BASE_URL}/cjenik"

    # Polite to the retailer: at least two seconds between requests.
    REQUEST_DELAY = 2.0

    # The branch block id "pricelist-NNN"; NNN is the store id and the
    # directory of the branch's stable latest.csv.
    BLOCK_ID_PATTERN = re.compile(r"^pricelist-(\d+)$")

    # The block-title address "Ilica 229 10000 Zagreb": street, then the
    # 5-digit postcode, then the city. Non-greedy street so a street
    # carrying digits (e.g. "J J Strossmayera 49 B") still splits at the
    # first 5-digit run.
    ADDRESS_PATTERN = re.compile(
        r"^(?P<street>.+?)\s+(?P<zipcode>\d{5})\s+(?P<city>.+)$"
    )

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
        # Not a Product field; folded into the barcode in
        # fix_product_data (the full EAN wins over the short code).
        "ean_barcode": ("ean_barkod", False),
        "category": ("", False),  # not published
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
        "maloprodajna_cijena",
        "cijena_za_jedinicu_mjere",
        "bazna_cijena",
        "barkod",
    ]

    # Not required by NN 101/2026, so the chain may drop them when it
    # switches; a warning beats abandoning the file.
    OPTIONAL_COLUMNS = [
        "neto_kolicina",
        "jedinica_mjere",
        "poseban_oblik_prodaje",
        "ean_barkod",
    ]

    def get_index(self) -> list[tuple[str, Store]]:
        """
        Return (latest.csv URL, store) pairs for every branch block.

        The store metadata (name, address, postcode) comes from the index
        page block title, not from the file (the file carries no store
        information). The branch number from the block id is the store ID.

        Raises:
            ValueError: If no branch block with a latest.csv link exists.
        """
        content = self.fetch_text(self.INDEX_URL)
        soup = BeautifulSoup(content, "html.parser")

        entries: list[tuple[str, Store]] = []

        for block in soup.select("div.block.pricelist-section"):
            raw_id = block.get("id")
            block_id = raw_id if isinstance(raw_id, str) else ""
            m = self.BLOCK_ID_PATTERN.match(block_id)
            if m is None:
                logger.warning(f"Skipping block with unexpected id: {raw_id!r}")
                continue

            link = block.select_one('a[href$="latest.csv"]')
            if link is None or not link.has_attr("href"):
                logger.warning(f"No latest.csv link in block {m.group(1)}")
                continue

            store = self._store_from_block(block, m.group(1))
            if store is None:
                continue
            entries.append((str(link["href"]), store))

        if not entries:
            raise ValueError("No branch price list found on the index page")

        logger.info(f"Found {len(entries)} Joukhadar price list(s)")
        return entries

    def _store_from_block(self, block, store_id: str) -> Store | None:
        """
        Build the store from its index-page block title.

        Args:
            block: The branch's pricelist-section block.
            store_id: The branch number from the block id.

        Returns:
            Store without products, or None when the block carries no
            name or no parsable address.
        """
        name_el = block.select_one(".block-title strong")
        if name_el is None:
            logger.warning(f"Store block {store_id} has no name, skipping")
            return None

        addr_el = block.select_one(".block-title span")
        address = addr_el.get_text(strip=True).lstrip("·").strip() if addr_el else ""
        m = self.ADDRESS_PATTERN.match(address)
        if m is None:
            # An unparseable address would leave the store with empty
            # city and postcode and the full address in street_address,
            # so the app shows a malformed location (Luna finding 1,
            # PR #209). Skip the branch instead; the warning names it.
            logger.warning(
                f"Store block {store_id} has no parsable address: {address!r}"
            )
            return None
        street = m.group("street")
        zipcode = m.group("zipcode")
        city = m.group("city")

        return Store(
            chain=self.CHAIN,
            store_id=store_id,
            name=name_el.get_text(strip=True),
            store_type="pharmacy",
            city=city.strip(),
            street_address=street.strip(),
            zipcode=zipcode,
        )

    def iter_stores(self, date: datetime.date):
        """
        Yield the chain's stores for the date, each one when it is complete.

        The date argument is ignored: `latest.csv` is the chain's current
        published file per branch, refreshed every morning (the page states
        the archive holds the last 15 days). A branch whose file cannot be
        downloaded or parsed is logged and skipped; the stores yielded
        before it are kept.

        Raises:
            CrawlerBlocked: Upstream is refusing our requests.
            ValueError: The index page carries no branch block. An
                empty index result means the page markup changed (or
                the page is empty); raising fails the run visibly
                instead of silently yielding zero stores as success
                (Luna finding 2, PR #209).
        """
        try:
            entries = self.get_index()
        except ValueError:
            # An empty index is a format break, not a normal gap:
            # propagate so the run fails visibly (Luna finding 2,
            # PR #209) rather than logging and returning success.
            raise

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
            logger.info(f"Joukhadar {store.name}: {len(store.items)} products")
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

    def fix_product_data(self, data: dict) -> dict:
        on_special = data.pop("on_special", None)

        # The full EAN wins over the short chain-internal code in
        # "barkod"; "barkod" remains the fallback, and an empty barcode
        # falls through to the synthesized chain code (base contract).
        ean = data.pop("ean_barcode", "")
        if ean and (not data["barcode"] or data["barcode"] != ean):
            data["barcode"] = ean

        data = super().fix_product_data(data)

        # One price column plus a DA/NE flag: on sale rows the published
        # price is the sale price, and the regular price is not published.
        # Storing the price as both regular and special keeps sale rows in
        # the neutral NO_DISCOUNT state unless a reference contradicts the
        # claim (issue #37); the fake-sale check (#507) reads the flag.
        # The chain publishes the flag empty so far, so this branch is
        # armed but dormant.
        if on_special and data.get("special_price") is None:
            data["special_price"] = data["price"]

        return data


if __name__ == "__main__":
    logging.basicConfig(level=logging.DEBUG)
    crawler = JoukhadarCrawler()
    stores = crawler.get_all_products(datetime.date.today())
    print(stores[0])
    print(stores[0].items[0])
