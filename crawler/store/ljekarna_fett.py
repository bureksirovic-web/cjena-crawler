import datetime
import logging
from typing import TypedDict
from urllib.robotparser import RobotFileParser

from crawler.store.models import Product, Store

from .base import BaseCrawler, CrawlerBlocked

logger = logging.getLogger(__name__)


class CensusStore(TypedDict):
    """One census-confirmed physical store (issue #450 DECISION)."""

    store_id: str
    name: str
    street_address: str
    city: str
    zipcode: str
    lat: float
    lon: float


class FettCrawler(BaseCrawler):
    """
    Crawler for Ljekarna Fett (Podravske Sesvete / Suhopolje pharmacy
    chain) prices.

    Ljekarna Fett publish ONE machine-readable, chain-wide price list at
    https://www.ljekarna-fett.hr/dplan_price_list/download/current/
    (NN 132/2026). The URL serves the CSV file directly — there is no
    index page and no per-branch file: the census of 2026-12-11
    (price_list_sources.csv) records this single URL for all of the
    chain's pharmacy rows, and the parent DECISION on issue #450 confirms
    the undifferentiated prices apply to every physical store. The file
    is downloaded once per run and loaded into both stores.

    The census of 2026-12-11 (pharmacies.csv, HZZO 2023 + OSM) recorded
    three pharmacy rows for the chain, but only TWO distinct physical
    addresses (issue #450 DECISION): the ``sjedište`` (HQ) row and the
    ``ljekarnička jedinica`` (dispensing-unit) row share S. Radića 8,
    Suhopolje (45.802276, 17.497005) and are ONE physical location;
    Ivana Mažuranića 1, Podravske Sesvete (46.002374, 17.211688) is the
    second. Both addresses are registered as stores with the census's own
    coordinates (the census is the store source here, per the DECISION);
    no third store is geocoded and no coordinate is invented (#93).
    Store identity uses a city slug as the store ID: the chain publishes
    no branch code (a single file serves the whole chain).

    The CSV is the spaced-header shape of the other dplan-style pharmacy
    exports (the Deichmann header family), measured byte for byte on the
    2026-12-12 capture (evidence/fett-450/price-list-current.csv,
    378,807 bytes, 2,633 data rows)::

        "Naziv";"Šifra";"Marka";"Neto količina";"Jedinica mjere";
        "Maloprodajna cijena";"Poseban oblik prodaje";
        "Naziv posebnog oblika prodaje";"Cijena za jedinicu mjere";
        "Barkod";"EAN barkod";"Bazna cijena";"Datum bazne cijene"

    UTF-8 without BOM, LF line endings, ";" delimiter, dot decimal prices,
    quoted names.

    Barcode: on the measured file the ``Barkod`` and ``EAN barkod``
    columns are empty on EVERY row, and ``Šifra`` is a pharmacy-internal
    code (7-digit numbers, or the product name itself on the Thymuskin
    rows) — never a valid GTIN. The guide (#445) preference is applied in
    parse_csv_row (the Istarske/Skupnjak/Zadar pattern): a populated
    ``EAN barkod`` wins, else ``Barkod``; ``USE_CHAIN_ID_FOR_INVALID_GTIN``
    then exports the chain product ID, so every row carries the
    synthesized ``fett:<Šifra>`` code (base contract, #719 charset).

    "Bazna cijena" is the NN 132/2026 anchor price, published on 2,517 of
    the 2,632 kept rows together with its own per-row date in "Datum bazne
    cijene" (2026-09-14); the 116 rows without an anchor price carry no
    date. "Poseban oblik prodaje" is the NN 101/2026 sale flag, published
    DA on 300 rows (measured: the retail price on those rows is below the
    anchor price, so it is the sale price) and NE on the rest; the sale
    name "Akcijska prodaja" is published in "Naziv posebnog oblika
    prodaje" on every DA row, so special_price is set to the price on
    sale rows (the Deichmann/Boso pattern — the regular price is not
    published separately, the anchor is the reference). No availability
    column is published, so #509 has nothing to read yet.

    Rows with a price of 0 or below are not for sale and are skipped (the
    measured file carries one 0.00 "GRATIS ..." row); a missing or
    malformed price is rejected in keep_row (logged), so no product is
    ever emitted without a valid price. A file missing a required column
    — the price header among them — is abandoned (ValueError from
    check_columns), never parsed as one column.

    Per-price provenance (#581): the chain publishes no date at the fixed
    download URL (the export timestamp lives only in the response's
    Content-Disposition header, which the shared text client does not
    expose), so products carry the source URL only; no publication date
    is guessed.

    Politeness: robots.txt is fetched once and consulted before the price
    list (the Istarske/Skupnjak/Zadar pattern); REQUEST_DELAY = 1.0 s
    between requests to the host (ticket: at least one second). The
    measured robots.txt (evidence/fett-450/robots-live.txt) disallows only
    Magento search/cart paths; the download URL is allowed.

    Fail-closed conventions (the Čakovec/Skupnjak/Zadar rule): a robots
    refusal, a failed download or an unparsable file marks the run
    incomplete (blocked flag + CrawlerBlocked) instead of crawling an
    empty chain.
    """

    CHAIN = "fett"
    BASE_URL = "https://www.ljekarna-fett.hr"
    # The chain-wide price list: the URL serves the CSV directly (there is
    # no index page and no per-branch file; one list serves both stores).
    PRICE_LIST_URL = "https://www.ljekarna-fett.hr/dplan_price_list/download/current/"

    # The chain is a small public file server; one request per second keeps
    # the crawl invisible to it (ticket #450: at least one second).
    REQUEST_DELAY = 1.0

    # "Šifra" is a pharmacy-internal code, not a GTIN; export it when the
    # barcode column holds no valid EAN (the #416 pattern). On the measured
    # file both barcode columns are empty on every row.
    USE_CHAIN_ID_FOR_INVALID_GTIN = True

    PRICE_MAP = {
        # "Maloprodajna cijena" is the retail price; "Bazna cijena" is the
        # NN 132/2026 anchor price the chain publishes beside it.
        "price": ("Maloprodajna cijena", False),
        "unit_price": ("Cijena za jedinicu mjere", False),
        "anchor_price": ("Bazna cijena", False),
    }

    FIELD_MAP = {
        "product": ("Naziv", True),
        "product_id": ("Šifra", True),
        "brand": ("Marka", False),
        "quantity": ("Neto količina", False),
        "unit": ("Jedinica mjere", False),
        # The barcode columns: on the measured file both are empty on every
        # row; parse_csv_row applies the EAN-over-Barkod preference (the
        # Istarske/Skupnjak pattern) in case the chain ever fills one.
        "barcode": (["Barkod", "EAN barkod"], False),
        # The chain publishes no category (the Skupnjak/VZZ pattern).
        "category": ("", False),
        # The NN 101/2026 sale name ("Akcijska prodaja" on every measured
        # DA row; the Boso mapping).
        "special_sale_type": ("Naziv posebnog oblika prodaje", False),
        # The anchor date, published per row ("Datum bazne cijene", the
        # Deichmann mapping); empty on the rows without an anchor price.
        "anchor_price_date": ("Datum bazne cijene", False),
    }

    BOOL_MAP = {
        # The NN 101/2026 sale flag, published DA/NE (measured: DA on 300
        # of the 2,633 rows, NE on the rest).
        "on_special": ("Poseban oblik prodaje", False),
    }

    # A file missing any of these is a breaking format change and is
    # abandoned, never parsed as one column. The barcode columns are
    # accepted under either spelling.
    REQUIRED_COLUMNS = [
        "Naziv",
        "Šifra",
        "Maloprodajna cijena",
        "Bazna cijena",
        "Datum bazne cijene",
        # The barcode field has a fallback ("Barkod" primary, "EAN barkod"
        # alternative); requiring one alone would reject a file that drops
        # the other before the fallback can work (the hgspot/ntl pattern).
        ["Barkod", "EAN barkod"],
    ]

    # Columns we expect but can process without, such as the ones empty in
    # the measured file (Marka on the Thymuskin rows, Neto količina /
    # Jedinica mjere / Cijena za jedinicu mjere on 401 rows). A missing one
    # is logged as a warning and parsing continues.
    OPTIONAL_COLUMNS = [
        "Marka",
        "Neto količina",
        "Jedinica mjere",
        "Cijena za jedinicu mjere",
        "Poseban oblik prodaje",
        "Naziv posebnog oblika prodaje",
    ]

    # The anchor date is published per row ("Datum bazne cijene"); there is
    # no chain-level reference date to fall back on.
    ANCHOR_PRICE_DATE = None

    # The two physical stores, as confirmed by the census of 2026-12-11
    # (pharmacies.csv) and the parent DECISION on issue #450: three census
    # rows dedupe to two distinct addresses (the HQ and the dispensing unit
    # share S. Radića 8, Suhopolje). The coordinates are the census's own
    # (HZZO 2023 + OSM match), not invented; no third store is geocoded.
    # The chain publishes no branch code (one file serves the whole chain),
    # so the store ID is a city slug.
    CENSUS_STORES: tuple[CensusStore, ...] = (
        {
            "store_id": "suhopolje",
            "name": "Ljekarna Fett",
            "street_address": "S. Radića 8",
            "city": "Suhopolje",
            "zipcode": "33410",
            "lat": 45.802276,
            "lon": 17.497005,
        },
        {
            "store_id": "podravske-sesvete",
            "name": "Ljekarna Fett",
            "street_address": "Ivana Mažuranića 1",
            "city": "Podravske Sesvete",
            "zipcode": "48363",
            "lat": 46.002374,
            "lon": 17.211688,
        },
    )

    def __init__(self):
        super().__init__()
        self._robots: RobotFileParser | None = None
        self._robots_loaded = False

    def _ensure_robots(self) -> None:
        """
        Fetch and parse robots.txt once for this run.

        A robots.txt that cannot be fetched publishes no rules and all
        requests proceed; a 403 on it is an upstream refusal and
        propagates as CrawlerBlocked (the Zadar/PR #468 convention: the
        fetch goes through the base client — shared request handling and
        politeness delay — so the 403-to-CrawlerBlocked behavior applies
        instead of being swallowed).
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
        # State complete only now: mark loaded last, so a failure above
        # leaves the next crawl eligible to retry (diabpharm convention).
        self._robots = parser
        self._robots_loaded = True

    def _robots_allow(self, url: str) -> bool:
        """Whether robots.txt (once loaded) allows this URL."""
        if self._robots is None:
            return True
        return self._robots.can_fetch(self.USER_AGENT or "*", url)

    def parse_csv_row(self, row: dict) -> Product:
        """
        Parse one CSV row into a Product, applying the barcode preference.

        On the measured file the ``Barkod`` and ``EAN barkod`` columns are
        empty on every row, but the guide (#445) preference — a populated
        ``ean_barkod`` first, then ``barkod`` — is applied here because the
        base spec list matches on column presence, not value (the
        Istarske/Skupnjak/Zadar pattern). The base then clears invalid
        GTINs and, with USE_CHAIN_ID_FOR_INVALID_GTIN, exports the chain
        product ID.

        Args:
            row: DictReader row mapping column names to values

        Returns:
            Parsed Product
        """
        # A row with more fields than the header puts the extras under the
        # None key (csv's restkey), which the base lowercasing can't handle;
        # drop them rather than lose the whole row (the Istarske pattern).
        data = {k.lower(): v for k, v in row.items() if k is not None}
        # Quote-stripped first: a value that is only quotes carries no
        # barcode, and the preference must fall through to barkod.
        ean = (data.get("ean barkod") or "").replace('"', "").replace("'", "").strip()
        if ean:
            data["barkod"] = ean
        return super().parse_csv_row(data)

    def keep_row(self, row: dict[str, str]) -> bool:
        """
        A row is a product to keep only if it carries a valid positive price.

        Rows with a price of 0 or below are not for sale (the measured file
        carries one 0.00 "GRATIS ..." row); a missing or malformed price is
        rejected here (logged by the base), so no product is ever emitted
        without a valid price. The header here is spaced/mixed-case (the
        row arrives with the file's own column names), so both spellings
        are tried.

        Args:
            row: The row as read, keyed by the column names in the file

        Returns:
            True to parse the row, False to skip it
        """
        value = row.get("Maloprodajna cijena") or row.get("maloprodajna cijena")
        try:
            price = self.parse_price(value, required=True)
        except (ValueError, TypeError):
            return False
        return price is not None and price > 0

    def fix_product_data(self, data: dict) -> dict:
        """
        Set the special price on sale rows (the Deichmann/Boso pattern).

        On sale rows the published retail price is the sale price (measured:
        the DA rows carry a price below the anchor price), so special_price
        equals the price there. The regular price is not published
        separately; the anchor price is the reference (NN 132/2026).
        """
        data = super().fix_product_data(data)
        on_special = data.pop("on_special", None)
        if on_special and data.get("special_price") is None:
            data["special_price"] = data["price"]
        return data

    def iter_stores(self, date: datetime.date):
        """
        Yield each census-confirmed store with the chain-wide price list.

        The date argument selects nothing: the fixed ``download/current/``
        URL is the chain's current list, and one file serves both physical
        stores (the DECISION: no per-branch price differences are invented).
        The file is downloaded exactly once per run and parsed separately
        for each store, so the two stores carry independent product lists.
        A download or parse failure marks the chain incomplete (blocked
        flag + CrawlerBlocked, the Čakovec/Skupnjak/Zadar rule); the stores
        yielded before a failure are kept.

        Args:
            date: The date to crawl for (recorded for the run only)

        Yields:
            Store objects with items populated

        Raises:
            CrawlerBlocked: robots.txt disallows the download, or the file
                failed to download or parse
        """
        self._ensure_robots()
        if not self._robots_allow(self.PRICE_LIST_URL):
            self.blocked = True
            raise CrawlerBlocked(
                f"{self.CHAIN}: robots.txt disallows {self.PRICE_LIST_URL}"
            )
        try:
            # UTF-8 without BOM on the measured file; utf-8-sig also reads
            # a BOM if the chain ever adds one.
            text = self.fetch_text(self.PRICE_LIST_URL, encodings=["utf-8-sig"])
        except CrawlerBlocked:
            raise
        except Exception as e:
            self.blocked = True
            raise CrawlerBlocked(
                f"{self.CHAIN}: {self.PRICE_LIST_URL} failed to download; "
                "chain incomplete"
            ) from e

        for info in self.CENSUS_STORES:
            store = Store(
                chain=self.CHAIN,
                store_id=info["store_id"],
                name=info["name"],
                store_type="pharmacy",
                city=info["city"],
                street_address=info["street_address"],
                zipcode=info["zipcode"],
                lat=info["lat"],
                lon=info["lon"],
            )
            try:
                # NN 132/2026 fixes the CSV delimiter to ";". A file that
                # changed it fails loudly in check_columns rather than
                # parsing as one column.
                store.items = self.parse_csv(text, delimiter=";")
            except Exception as e:
                self.blocked = True
                raise CrawlerBlocked(
                    f"{self.CHAIN}: {self.PRICE_LIST_URL} failed to parse; "
                    "chain incomplete"
                ) from e

            # Per-price provenance (#581): the source URL only — the chain
            # publishes no date at the fixed download URL, so none is
            # guessed.
            for product in store.items:
                product.source_url = self.PRICE_LIST_URL

            logger.info(f"{store.name} {store.city}: {len(store.items)} products")
            yield store


if __name__ == "__main__":
    logging.basicConfig(level=logging.DEBUG)
    crawler = FettCrawler()
    try:
        stores = crawler.get_all_products(datetime.date.today())
    except CrawlerBlocked as e:
        # The download can fail (site down, WAF, renamed file); the run is
        # then incomplete. Report that instead of crashing on stores[0] or
        # claiming success.
        print(f"Chain incomplete: {e}")
    else:
        if not stores:
            # Defensive: no stores without a blocked run.
            print("No products: the Ljekarna Fett price list could not be downloaded.")
        else:
            print(stores[0])
            if stores[0].items:
                print(stores[0].items[0])
