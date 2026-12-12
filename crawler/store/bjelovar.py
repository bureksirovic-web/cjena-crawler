"""
Crawler for Ljekarna "Bjelovar" Bjelovar price list (necesrazbojnice-crawler#437).

Discovery
---------
The chain publishes ONE price list for the whole chain: the flat CSV
https://ljekarna-bjelovar.hr/sidrena-cijena-robe.csv ("sidrena cijena robe"
= the NN 132/2026 anchor-price list). Per the DECISION ruling on #437
(2026-12-12) the single file is the anchor for ALL census branches and no
per-branch pricing exists — one shared price list applies to every store
row. The file carries no date in its name and no publication date inside,
so the ``date`` argument selects nothing (the Joukhadar "latest feed"
pattern) and ANCHOR_PRICE_DATE stays None.

Branch identity
---------------
The census (pharmacies-20261211) holds eight records for the chain; per
the DECISION they collapse to seven distinct physical locations: the
Preradovićeva 4 pair (line 10 sjedište + line 11 ljekarnička jedinica,
same address and owner) is ONE store — the geocoded sjedište row is kept.
Store metadata (street, postcode, city) is the census record; coordinates
are exactly the census/OSM geocodings the census publishes (issue #93),
plus the coordinates the DECISION records for V.Paljetka 1
(Ulica Vlahe Paljetka 1, Bjelovar: 45.90473, 16.85167, OSM-confirmed).
A.Šenoe 12 has NO coordinates: OSM resolves "Augusta Šenoe" only in
Daruvar, not Bjelovar (census/OSM discrepancy, hr#1650); the DECISION
defers its precise coordinates to the hr#1650 store-mapping pass and
forbids inventing them. The store codes are address slugs (the Vuković
town-slug pattern, extended to the street level because four branches
share the city of Bjelovar). The enrichment/stores.csv rows are deferred
to that same mapping pass (the owned-file scope of this lane excludes
the shared enrichment file).

Schema (verified live 2026-12-12, 4048 data rows; the capture is retained
under evidence/impl-437-bjelovar/sidrena-cijena-robe.csv)
---------------------------------------------------------
The CSV is UTF-8 WITH a BOM, CRLF line endings, ";" delimited (NN
132/2026) and comma decimal prices ("16,99"). Columns: naziv, sifra,
marka, neto_kolicina, jedinica_mjere, maloprodajna_cijena,
poseban_oblik, cijena_jedinice_mjere, barkod, ean_barkod, bazna_cijena.

maloprodajna_cijena is the retail price (required). bazna_cijena is the
NN 132/2026 anchor price; no column states its reference date, so
ANCHOR_PRICE_DATE stays None and anchor_price_date is None. Measured
2026-12-12: 31 rows carry an empty price AND an empty anchor (rejected by
keep_row, logged); 11 rows carry a 0 price (not for sale, skipped
silently); 513 rows are repriced against the anchor (the anchor is parsed
as published, never copied from the price).

poseban_oblik is the NN 101/2026 sale flag (DA/NE), published DA on 304
rows: the Čakovec sale semantics apply — on sale rows the published price
is the sale price, so it is stored as both regular and special (issue
#37); the fake-sale check (#507) reads the flag.

Barcode handling: barkod and ean_barkod are NEVER both populated on the
same row (measured 2026-12-12: 3257 rows carry ean_barkod, 247 carry only
barkod, 544 carry neither, 0 rows carry both). The full EAN wins (the
Joukhadar fold in fix_product_data); barkod remains the fallback; rows
with neither get the synthesized chain code (base contract). 5 of the
3257 EANs are invalid GTINs, so USE_CHAIN_ID_FOR_INVALID_GTIN clears them
in favour of the chain product ID (the #416 pattern).

marka, neto_kolicina and cijena_jedinice_mjere are published empty on
every measured row (one row carries jedinica_mjere "ML"); the base
unit_price = price fallback applies. The chain publishes no availability
column, so #509 has nothing to read yet.

Politeness
----------
robots.txt is fetched once per run and consulted before the CSV download
(RFC 9309). The live robots.txt disallows shop-cart and feed paths but
NOT the price-list CSV (measured 2026-12-12,
evidence/impl-437-bjelovar/robots.txt). A robots.txt that cannot be
fetched fails closed for THIS run (blocked flag + CrawlerBlocked) and
leaves the "loaded" flag unset, so a later run re-attempts rather than
proceeding unchecked forever on a cached failure (the Vuković/Marušić
retryable-state pattern). A 404 robots.txt is the definitive "no rules
published" posture (RFC 9309) and allows all. REQUEST_DELAY is 1.0 s
between requests (ticket: at least one second); the CSV is fetched once
per crawl.

Fails closed (the Čakovec rule): a download failure, a wrong schema or a
file with no usable products marks the chain incomplete (blocked flag +
CrawlerBlocked); a single bad product row is logged and skipped. There is
one publisher file, so a failed run yields no stores at all rather than a
partial chain.
"""

import datetime
import logging
from typing import Generator
from urllib.robotparser import RobotFileParser

import httpx

from .base import BaseCrawler, CrawlerBlocked
from .models import Store

logger = logging.getLogger(__name__)


class BjelovarCrawler(BaseCrawler):
    """Ljekarna Bjelovar price-list adapter (see the module docstring)."""

    CHAIN = "bjelovar"
    SITE_URL = "https://ljekarna-bjelovar.hr"

    # The single anchor price list; the stable "latest" URL.
    PRICE_URL = f"{SITE_URL}/sidrena-cijena-robe.csv"

    # Polite to the retailer: at least one second between requests.
    REQUEST_DELAY = 1.0

    # Some published barcodes are pharmacy-internal codes, not GTINs
    # (5 invalid EANs on the measured file); export the chain product ID
    # when the barcode holds no valid EAN (the #416 pattern).
    USE_CHAIN_ID_FOR_INVALID_GTIN = True

    # No column states the date of the anchor price.
    ANCHOR_PRICE_DATE = None

    # The seven distinct physical locations (the DECISION ruling), in
    # census order. Each entry is
    # (store_id, name, street, zipcode, city, lat, lon). Coordinates are
    # the census/OSM geocodings or the DECISION's V.Paljetka 1 coords;
    # None means the source publishes no coordinate (A.Šenoe 12, deferred
    # to hr#1650) — never invented (issue #93). The Preradovićeva 4
    # duplicate census record (ljekarnička jedinica, no coords) is
    # collapsed into the geocoded sjedište row above.
    STORES = (
        (
            "preradovicova-4",
            "Gradska ljekarna Bjelovar",
            "Preradovićeva 4",
            "43000",
            "Bjelovar",
            45.896667,
            16.841495,
        ),
        (
            "ljekarna-3",
            "Ljekarna 3",
            "Borisa Papandopula 26",
            "43000",
            "Bjelovar",
            45.911895,
            16.863645,
        ),
        (
            "vlahe-paljetka-1",
            "Ljekarna Bjelovar V.Paljetka",
            "V.Paljetka 1",
            "43000",
            "Bjelovar",
            45.90473,
            16.85167,
        ),
        (
            "vlahovca-6",
            "Ljekarna Bjelovar Velika Pisanica",
            "Vlahovca 6",
            "43271",
            "Velika Pisanica",
            45.800457,
            17.065606,
        ),
        (
            "fazinac-4",
            "Ljekarna Bjelovar Kapela",
            "Fazinac 4",
            "43203",
            "Kapela",
            45.988553,
            16.852120,
        ),
        (
            "trg-s-radica-bb",
            "Ljekarna Bjelovar Nova Rača",
            "Trg S.Radića bb",
            "43272",
            "Nova Rača",
            45.798398,
            16.952144,
        ),
        (
            "a-senoe-12",
            "Ljekarna Bjelovar A.Šenoe",
            "A.Šenoe 12",
            "43000",
            "Bjelovar",
            None,
            None,
        ),
    )

    PRICE_MAP = {
        # "maloprodajna_cijena" is the retail price (required). "bazna_cijena"
        # is the NN 132/2026 anchor price the chain publishes beside it.
        "price": ("maloprodajna_cijena", True),
        # "cijena_jedinice_mjere" is published empty on every measured row;
        # the base unit_price = price fallback applies.
        "unit_price": ("cijena_jedinice_mjere", False),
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
        # fix_product_data (the full EAN wins over the short code, the
        # Joukhadar pattern). The chain never populates both columns on
        # the same row (measured 2026-12-12).
        "ean_barcode": ("ean_barkod", False),
        # The chain publishes no category (the Zadar/Skupnjak pattern).
        "category": ("", False),
    }

    # "poseban_oblik" is the NN 101/2026 sale flag (DA/NE); it feeds the
    # fake-sale check (#507). The chain publishes no availability column
    # today, so #509 has nothing to read yet; the flag column is optional
    # so a change there does not abandon files.
    BOOL_MAP = {
        "on_special": ("poseban_oblik", False),
    }

    # A file missing any of these is a breaking format change and is
    # abandoned, never parsed as one column. The barcode field has a
    # fallback (barkod / ean_barkod); the group is satisfied when at
    # least one of the two columns exists (the Čakovec pattern).
    REQUIRED_COLUMNS = [
        "naziv",
        "sifra",
        "maloprodajna_cijena",
        "bazna_cijena",
        ["barkod", "ean_barkod"],
    ]

    # Not required by NN 132/2026, so the chain may drop them when it
    # switches; a warning beats abandoning the file.
    OPTIONAL_COLUMNS = [
        "marka",
        "neto_kolicina",
        "jedinica_mjere",
        "poseban_oblik",
        "cijena_jedinice_mjere",
        "ean_barkod",
    ]

    def __init__(self):
        super().__init__()
        self._robots: RobotFileParser | None = None
        self._robots_loaded = False

    # --- robots ----------------------------------------------------------

    def _ensure_robots(self) -> None:
        """
        Fetch and parse robots.txt once for this run.

        The live robots.txt disallows shop-cart and feed paths but not the
        price-list CSV (measured 2026-12-12). A robots.txt that cannot be
        fetched fails closed for THIS run (the chain is marked incomplete)
        and the loaded flag is left unset, so a later run on the same
        instance re-attempts rather than proceeding unchecked forever on a
        cached failure (the Vuković/Marušić retryable-state pattern, made
        stricter: a transport failure is fail-closed, not allow-all). A
        404 is the definitive "no rules published" posture (RFC 9309): all
        requests proceed and the flag is set.
        """
        if self._robots_loaded:
            return
        url = f"{self.SITE_URL}/robots.txt"
        try:
            text = self.fetch_text(url)
        except CrawlerBlocked:
            # A 403/429 on robots.txt is an upstream refusal: fail closed.
            raise
        except httpx.HTTPStatusError as e:
            if e.response.status_code == 404:
                # No robots.txt published: a definitive "no rules". The
                # parser stays None, which _robots_allow treats as allow-all.
                self._robots_loaded = True
                return
            # Any other HTTP error on robots.txt: fail closed for this run,
            # keep the flag unset so a later run retries.
            logger.warning(
                f"{self.CHAIN}: robots.txt fetch failed ({e}); failing closed"
            )
            self.blocked = True
            raise CrawlerBlocked(
                f"{self.CHAIN}: {url} failed to download; chain incomplete"
            ) from e
        except Exception as e:
            logger.warning(
                f"{self.CHAIN}: robots.txt unavailable ({e}); failing closed"
            )
            self.blocked = True
            raise CrawlerBlocked(
                f"{self.CHAIN}: {url} failed to download; chain incomplete"
            ) from e

        # A UTF-8 BOM would silently stop every Disallow rule from matching
        # (the Jagatić lesson); strip it before parsing.
        parser = RobotFileParser()
        parser.parse(text.lstrip("\ufeff").splitlines())
        self._robots = parser
        self._robots_loaded = True

    def _robots_allow(self, url: str) -> bool:
        """Whether robots.txt (once loaded) allows this URL."""
        if self._robots is None:
            return True
        return self._robots.can_fetch(self.USER_AGENT or "*", url)

    # --- CSV parsing -----------------------------------------------------

    def keep_row(self, row: dict[str, str]) -> bool:
        # Rows the chain publishes without a price (0) are not for sale;
        # skipping them keeps them out of the per-row error log.
        # A missing or malformed price parses as None and is rejected here
        # too: the price column is required in the base parser, so a None
        # price would otherwise slip past the zero-price check and be
        # emitted as a product without a valid price. The rejection is
        # logged, not silent (the Čakovec pattern).
        price = self.parse_price(row.get("maloprodajna_cijena"), required=False)
        if price is None:
            logger.warning(
                f"Row has no valid price, skipping: {row.get('maloprodajna_cijena')!r}"
            )
            return False
        if price == 0:
            return False
        return True

    def fix_product_data(self, data: dict) -> dict:
        on_special = data.pop("on_special", None)

        # The full EAN wins over the short code in "barkod"; "barkod"
        # remains the fallback, and an empty barcode falls through to the
        # synthesized chain code (base contract). The chain never populates
        # both columns on the same row (measured 2026-12-12), so the fold
        # keeps every published barcode.
        ean = data.pop("ean_barcode", "")
        if ean and (not data["barcode"] or data["barcode"] != ean):
            data["barcode"] = ean

        data = super().fix_product_data(data)

        # One price column plus a DA/NE flag: on sale rows the published
        # price is the sale price, and the regular price is not published.
        # Storing the price as both regular and special keeps sale rows in
        # the neutral NO_DISCOUNT state unless a reference contradicts the
        # claim (issue #37); the fake-sale check (#507) reads the flag.
        # The chain publishes the flag DA on 304 of 4048 rows (measured
        # 2026-12-12), so this branch is live, not dormant.
        if on_special and data.get("special_price") is None:
            data["special_price"] = data["price"]

        return data

    # --- streaming -------------------------------------------------------

    def iter_stores(self, date: datetime.date) -> Generator[Store, None, None]:
        """
        Fetch the chain's single price list and yield one Store per branch.

        The date argument selects nothing: the CSV is the chain's current
        list at a stable URL (the Joukhadar "latest feed" pattern). One
        shared anchor price list applies to every branch (the DECISION
        ruling); no per-branch pricing exists.

        A download failure, a wrong schema or a file with no usable
        products marks the chain incomplete (blocked + CrawlerBlocked).
        There is one publisher file, so a failed run yields no stores at
        all rather than a partial chain.

        Args:
            date: The date to crawl for (the file is "latest"; the date
                selects nothing)

        Yields:
            Store objects, each with the shared products.

        Raises:
            CrawlerBlocked: On a robots.txt exclusion, a failed download
                or a file that fails validation.
        """
        # The blocked flag describes the current run: reset it so a second
        # call on the same instance is not refused by the previous run's
        # block (the base refuses requests once blocked).
        self.blocked = False

        self._ensure_robots()
        if not self._robots_allow(self.PRICE_URL):
            self.blocked = True
            raise CrawlerBlocked(f"{self.CHAIN}: robots.txt disallows {self.PRICE_URL}")

        try:
            # UTF-8 WITH a BOM on the live file (measured 2026-12-12):
            # utf-8-sig strips the BOM if present and reads a BOM-less
            # file too. NN 132/2026 fixes the CSV delimiter to ";"; a file
            # that changed it fails loudly in check_columns rather than
            # parsing as one column.
            text = self.fetch_text(self.PRICE_URL, encodings=["utf-8-sig"])
            # Defensive: a mocked or re-decoded response could carry the
            # BOM through; it would silently break the first column name.
            text = text.lstrip("\ufeff")
            products = self.parse_csv(text, delimiter=";")
        except CrawlerBlocked:
            raise
        except Exception as e:
            logger.error(
                f"Failed to download/parse {self.PRICE_URL}: {e}", exc_info=True
            )
            self.blocked = True
            raise CrawlerBlocked(
                f"{self.CHAIN}: {self.PRICE_URL} failed; chain incomplete"
            ) from e

        if not products:
            logger.error(f"{self.PRICE_URL} published no usable products")
            self.blocked = True
            raise CrawlerBlocked(
                f"{self.CHAIN}: {self.PRICE_URL} published no usable products; "
                "chain incomplete"
            )

        # Per-price provenance (#581): the file the prices came from. The
        # file publishes no reference date, so published_date stays None.
        for product in products:
            product.source_file = "sidrena-cijena-robe.csv"
            product.source_url = self.PRICE_URL

        logger.info(
            f"{self.CHAIN}: {len(products)} products on the shared anchor "
            f"list, attaching to {len(self.STORES)} branches"
        )

        for store_id, name, street, zipcode, city, lat, lon in self.STORES:
            yield Store(
                chain=self.CHAIN,
                store_id=store_id,
                name=name,
                # The chain is pharmacies end to end (census, NN 132/2026);
                # the store type is a chain-level fact, not location data.
                store_type="pharmacy",
                city=city,
                street_address=street,
                zipcode=zipcode,
                lat=lat,
                lon=lon,
                items=list(products),
            )

    def get_all_products(self, date: datetime.date) -> list[Store]:
        """All stores for the date, for tests and __main__ blocks."""
        return list(self.iter_stores(date))


if __name__ == "__main__":
    import sys

    logging.basicConfig(level=logging.DEBUG)
    crawler = BjelovarCrawler()
    try:
        stores = crawler.get_all_products(datetime.date.today())
    except CrawlerBlocked as e:
        print(f"CRAWLER_BLOCKED: {e}", file=sys.stderr)
        sys.exit(2)
    for store in stores:
        print(store)
        if store.items:
            print(f"  first item: {store.items[0]}")
