import datetime
import logging
from urllib.robotparser import RobotFileParser

from common.barcodes import is_valid_ean

from crawler.store.models import Product, Store

from .base import BaseCrawler, CrawlerBlocked

logger = logging.getLogger(__name__)


class VukovicCrawler(BaseCrawler):
    """
    Crawler for Ljekarne Vuković (Makarska / Tučepi pharmacy chain) prices
    (bureksirovic-web/necesrazbojnice-crawler#444).

    The chain publishes one price-list CSV per pharmacy under
    https://www.ljekarne-vukovic.hr/cjenici/<branch>.csv (NN 132/2026). The
    URLs are stable per branch and carry no date: like the Čakovec and Zadar
    "latest" feeds, the requested date selects nothing — the file always
    resolves to the chain's current published list. Only the published CSVs
    are read; no product pages are scraped. The www host redirects to the
    apex host (measured 2026-12-12, HTTP 200 after redirect); the base client
    follows redirects.

    The census of 2026-12-11 holds four pharmacy records for the chain, but
    exactly two branches have verified price lists: makarska (S. Radića 7,
    Makarska) and tucepi (Donji Ratac 30, Tučepi). Exactly those two are
    crawled — the census count alone is not a download target, and Makarska
    prices are never copied to another location. The branch names are the
    ones the chain's own /hr/cjenik page publishes ("LJEKARNA MAKARSKA",
    "LJEKARNA TUČEPI", captured 2026-12-12); the store metadata (street,
    city, postcode, coordinates) comes from enrichment/stores.csv, the
    census-verified map (get_mapped_store).

    The CSV is UTF-8 BOM-prefixed, ";" delimited, dot decimal prices, and
    carries the ERP shape with "_robe"-suffixed product columns (measured
    byte for byte on the live makarska.csv, 2026-12-12, HTTP 200, 536,079
    bytes)::

        naziv_robe;sifra_robe;marka_robe;neto_kolicina;jedinica_mjere;
        maloprodajna_cijena;posebni_oblik_prodaje;
        cijena_za_jedinicu_mjere;barkod_robe;ean_barkod_robe;
        bazna_cijena_robe;datum_sidrene_cijene

    The BOM is stripped before header matching (utf-8-sig decoding removes
    it on fetch; parse_csv strips it as well, so raw text parses too).

    "bazna_cijena_robe" is the NN 132/2026 base (anchor) price; unlike the
    chains whose header states no reference date, this chain publishes the
    anchor reference date per row ("datum_sidrene_cijene", ISO), which is
    read as anchor_price_date (a per-product date wins over any chain-wide
    default; ANCHOR_PRICE_DATE stays None). "posebni_oblik_prodaje" is the
    NN 101/2026 sale flag (DA/NE shape); it is published empty on every
    measured row, so the sale-price branch is armed but dormant. No
    availability column is published, so #509 has nothing to read yet.

    Barcode: the ticket rule prefers a VALID "ean_barkod_robe", then
    "barkod_robe", else the synthesized vukovic:<sifra> code. On the
    measured file the two columns carry the same value wherever both are
    present (and both are empty together on rows the chain has no EAN for);
    the preference is value-based and applied in parse_csv_row, because the
    base spec list matches on column presence, not value (the Istarske /
    Zadar pattern). USE_CHAIN_ID_FOR_INVALID_GTIN is on: a barcode that is
    not a valid GTIN is replaced by the chain product ID (#416 pattern).

    "marka_robe", "neto_kolicina" and "cijena_za_jedinicu_mjere" are
    published empty on the measured rows; the base unit_price = price
    fallback applies. Rows with a missing, malformed or non-positive price
    are rejected in keep_row (logged), so no product is ever emitted
    without a valid price.

    Politeness: robots.txt is fetched once and consulted before every
    request (the Zadar pattern). The live site answers robots.txt with 404
    (measured 2026-12-12): no rules are published and all requests proceed;
    an unavailable robots.txt publishes no rules and allows all.
    REQUEST_DELAY is 1.0 s between requests (ticket: at least one second).

    Fails closed (the Čakovec rule): a branch whose file cannot be
    downloaded, fails to parse, or publishes no products marks the chain
    incomplete (blocked flag + CrawlerBlocked); the stores yielded before
    it are kept by crawl_chain.
    """

    CHAIN = "vukovic"
    BASE_URL = "https://www.ljekarne-vukovic.hr"

    # Polite to the retailer: at least one second between requests.
    REQUEST_DELAY = 1.0

    # "sifra_robe" is a pharmacy-internal code, not a GTIN; export it when
    # the barcode columns hold no valid EAN (the #416 pattern).
    USE_CHAIN_ID_FOR_INVALID_GTIN = True

    # The chain publishes the anchor reference date per row
    # ("datum_sidrene_cijene"); no chain-wide reference date is stated.
    ANCHOR_PRICE_DATE = None

    # The verified priced branches (the census holds four pharmacy records,
    # but only these two files are verified price lists). The store ID is
    # the branch code as published in the URL.
    STORE_CODES = ("makarska", "tucepi")

    # The branch names the chain's own /hr/cjenik page publishes
    # ("LJEKARNA MAKARSKA", "LJEKARNA TUČEPI", captured 2026-12-12).
    STORE_NAMES = {
        "makarska": "Ljekarna Makarska",
        "tucepi": "Ljekarna Tučepi",
    }

    PRICE_MAP = {
        # "maloprodajna_cijena" is the retail price; "bazna_cijena_robe"
        # is the NN 132/2026 anchor price the chain publishes beside it.
        "price": ("maloprodajna_cijena", False),
        "unit_price": ("cijena_za_jedinicu_mjere", False),
        "anchor_price": ("bazna_cijena_robe", False),
    }

    FIELD_MAP = {
        "product": ("naziv_robe", True),
        "product_id": ("sifra_robe", True),
        "brand": ("marka_robe", False),
        "quantity": ("neto_kolicina", False),
        "unit": ("jedinica_mjere", False),
        # The barcode preference (valid ean_barkod_robe, then barkod_robe)
        # is value-based and applied in parse_csv_row; the base reads the
        # chosen value from the "barkod_robe" slot.
        "barcode": ("barkod_robe", False),
        # The chain publishes no category (the Zadar/Skupnjak pattern).
        "category": ("", False),
        # The anchor reference date the chain publishes per row (ISO).
        "anchor_price_date": ("datum_sidrene_cijene", False),
    }

    BOOL_MAP = {
        # The NN 101/2026 sale flag (DA/NE); published empty so far.
        "on_special": ("posebni_oblik_prodaje", False),
    }

    # A file missing any of these is a breaking format change and is
    # abandoned, never parsed as one column. The barcode columns are
    # accepted under either spelling (the group is satisfied when at least
    # one of the two columns exists).
    REQUIRED_COLUMNS = [
        "naziv_robe",
        "sifra_robe",
        "maloprodajna_cijena",
        "bazna_cijena_robe",
        ["barkod_robe", "ean_barkod_robe"],
    ]

    # Not required by NN 132/2026 on every file, so a missing one is a
    # warning, not an abandoned file.
    OPTIONAL_COLUMNS = [
        "marka_robe",
        "neto_kolicina",
        "jedinica_mjere",
        "cijena_za_jedinicu_mjere",
        "posebni_oblik_prodaje",
        "datum_sidrene_cijene",
    ]

    def __init__(self):
        super().__init__()
        self._robots: RobotFileParser | None = None
        self._robots_loaded = False

    def _branch_url(self, code: str) -> str:
        return f"{self.BASE_URL}/cjenici/{code}.csv"

    def _ensure_robots(self) -> None:
        """
        Fetch and parse robots.txt once for this run.

        A robots.txt that cannot be fetched publishes no rules and all
        requests proceed for THIS run; a 403 on it is an upstream refusal
        and propagates as CrawlerBlocked (the Zadar pattern). The live site
        answers robots.txt with 404 (measured 2026-12-12): no rules, all
        allowed.

        A failed fetch stays retryable (Luna r1, PR #477): the "loaded"
        flag is only set after a successful fetch, so a later run on the
        same instance re-attempts robots.txt rather than proceeding
        unchecked forever on a cached failure. (zadar.py and skupnjak.py
        share this latent bug; fixed here only, per scope.)
        """
        if self._robots_loaded:
            return
        url = f"{self.BASE_URL}/robots.txt"
        try:
            text = self.fetch_text(url)
        except CrawlerBlocked:
            raise
        except Exception as e:
            logger.warning(f"{self.CHAIN}: robots.txt unavailable, allowing all: {e}")
            return
        parser = RobotFileParser()
        parser.parse(text.splitlines())
        self._robots = parser
        self._robots_loaded = True

    def _robots_allow(self, url: str) -> bool:
        """Whether robots.txt (once loaded) allows this URL."""
        if self._robots is None:
            return True
        return self._robots.can_fetch(self.USER_AGENT or "*", url)

    def parse_csv(self, content: str, delimiter: str = ",") -> list[Product]:
        """
        Parse a branch CSV, stripping the BOM before header matching.

        The chain publishes the files BOM-prefixed; utf-8-sig decoding
        removes the BOM on fetch, and this also covers raw text passed
        directly (the BOM would otherwise end up in the first column name
        and fail the column check).
        """
        return super().parse_csv(content.lstrip("\ufeff"), delimiter=delimiter)

    def parse_csv_row(self, row: dict) -> Product:
        """
        Parse one CSV row, applying the barcode preference.

        Ticket rule: prefer a VALID "ean_barkod_robe", then "barkod_robe",
        else the synthesized vukovic:<sifra> code. The preference is
        value-based and applied here because the base spec list matches on
        column presence, not value (the Istarske/Zadar pattern); the base
        then clears anything that is not a valid GTIN and, with
        USE_CHAIN_ID_FOR_INVALID_GTIN, exports the chain product ID. Rows
        with more fields than the header put the extras under the None key
        (csv's restkey), which the base lowercasing can't handle; they are
        dropped rather than losing the whole row.

        Args:
            row: DictReader row mapping column names to values

        Returns:
            Parsed Product
        """
        row = {k.lower(): v for k, v in row.items() if k is not None}
        # Quote-stripped first: a value that is only quotes carries no
        # barcode (the row with literal "" cells parses to a quote char).
        ean = (
            (row.get("ean_barkod_robe") or "").replace('"', "").replace("'", "").strip()
        )
        barkod = (
            (row.get("barkod_robe") or "").replace('"', "").replace("'", "").strip()
        )
        if is_valid_ean(ean):
            chosen = ean
        elif is_valid_ean(barkod):
            chosen = barkod
        else:
            # Both empty or invalid: the base clears invalid GTINs and
            # synthesizes vukovic:<sifra> (USE_CHAIN_ID_FOR_INVALID_GTIN).
            chosen = ean or barkod
        row["barkod_robe"] = chosen
        return super().parse_csv_row(row)

    def keep_row(self, row: dict[str, str]) -> bool:
        """
        A row is a product to keep only if it carries a valid positive price.

        Rows with a price of 0 or below are not for sale; a missing or
        malformed price is rejected here (logged), so no product is ever
        emitted without a valid price (the Zadar pattern).

        Args:
            row: The row as read, keyed by the column names in the file

        Returns:
            True to parse the row, False to skip it
        """
        try:
            price = self.parse_price(row.get("maloprodajna_cijena"), required=True)
        except (ValueError, TypeError):
            return False
        return price is not None and price > 0

    def fix_product_data(self, data: dict) -> dict:
        on_special = data.pop("on_special", None)
        data = super().fix_product_data(data)

        # One price column plus a DA/NE flag: on sale rows the published
        # price is the sale price, and the regular price is not published.
        # Storing the price as both regular and special keeps sale rows in
        # the neutral NO_DISCOUNT state unless a reference contradicts the
        # claim (issue #37); the fake-sale check (#507) reads the flag.
        # The chain publishes the flag empty on every measured row, so
        # this branch is armed but dormant.
        if on_special and data.get("special_price") is None:
            data["special_price"] = data["price"]

        return data

    def iter_stores(self, date: datetime.date):
        """
        Yield the chain's stores for the date, each one when it is complete.

        The date argument is ignored: the stable per-branch CSV is the
        chain's current published list, refreshed whenever the chain
        changes a price. A branch whose file cannot be downloaded, fails to
        parse, or publishes no products marks the chain incomplete (blocked
        flag + CrawlerBlocked, the Čakovec rule); the stores yielded before
        it are kept.

        Args:
            date: The date to crawl for (the files are "latest"; the date
                selects nothing)

        Yields:
            Store objects with items populated

        Raises:
            CrawlerBlocked: On a failed branch download or parse, an empty
                branch, or a robots.txt exclusion
        """
        # The blocked flag describes the current run: reset it so a second
        # call on the same instance is not refused by the previous run's
        # block (the base refuses requests once blocked).
        self.blocked = False
        self._ensure_robots()

        for code in self.STORE_CODES:
            url = self._branch_url(code)
            if not self._robots_allow(url):
                self.blocked = True
                raise CrawlerBlocked(f"{self.CHAIN}: robots.txt disallows {url}")
            try:
                # UTF-8 with a BOM today; utf-8-sig also reads a file
                # without one. NN 132/2026 fixes the CSV delimiter to ";".
                text = self.fetch_text(url, encodings=["utf-8-sig"])
            except CrawlerBlocked:
                raise
            except Exception as e:
                # A branch download error is not a silent gap (the Čakovec
                # rule): the run is incomplete instead.
                logger.error(f"Failed to download {url}: {e}", exc_info=True)
                self.blocked = True
                raise CrawlerBlocked(
                    f"{self.CHAIN}: {url} failed to download; chain incomplete"
                ) from e

            try:
                store = self.get_mapped_store(code, self.STORE_NAMES[code])
                store.items = self.parse_csv(text, delimiter=";")
            except CrawlerBlocked:
                raise
            except Exception as e:
                # A malformed file is not a per-branch gap (the Čakovec
                # rule): the run is incomplete instead.
                logger.error(f"Failed to parse {url}: {e}", exc_info=True)
                self.blocked = True
                raise CrawlerBlocked(
                    f"{self.CHAIN}: {url} failed to parse; chain incomplete"
                ) from e

            if not store.items:
                # An empty branch is not a silent gap either: the run is
                # incomplete, and the stores yielded before it are kept.
                logger.error(f"{url} published no products; chain incomplete")
                self.blocked = True
                raise CrawlerBlocked(
                    f"{self.CHAIN}: {url} published no products; chain incomplete"
                )

            # Per-price provenance (#581): the file the prices came from.
            # The files are "latest" and carry no publication date, so
            # published_date stays None rather than guessed.
            for product in store.items:
                product.source_file = f"{code}.csv"
                product.source_url = url

            logger.info(f"{store.name}: {len(store.items)} products")
            yield store

    def get_all_products(self, date: datetime.date) -> list[Store]:
        """All stores for the date, for tests and __main__ blocks."""
        return list(self.iter_stores(date))


if __name__ == "__main__":
    logging.basicConfig(level=logging.DEBUG)
    crawler = VukovicCrawler()
    try:
        stores = crawler.get_all_products(datetime.date.today())
    except CrawlerBlocked as e:
        # A branch download, parse or emptiness can fail (site down, WAF,
        # renamed file); the run is then incomplete. Report that instead
        # of crashing on stores[0] or claiming success.
        print(f"Chain incomplete: {e}")
    else:
        if not stores:
            # Defensive: no stores without a blocked run.
            print("No products: no Ljekarne Vuković branch file was crawled.")
        else:
            print(stores[0])
            if stores[0].items:
                print(stores[0].items[0])
