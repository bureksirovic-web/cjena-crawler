"""
Crawler for Ljekarne PharmAD price list (necesrazbojnice-crawler#442).

Discovery
---------
The chain publishes ONE price list for the whole chain: the webshop file
https://www.ljekarne-pharmad.hr/cjenik/aktualni.xml, a single flat
<cjenik verzija="1.0"> document (NN 132/2026 shape, lowercase tags). Its
envelope identifies the publisher object:

    <oblik_objekta>webshop</oblik_objekta>
    <adresa>Zagrebačka 99, 10291 Prigorje Brdovečko</adresa>
    <oznaka_objekta>WEB-01</oznaka_objekta>
    <broj_pohrane>73</broj_pohrane>
    <generirano>2026-12-12T07:00:06+01:00</generirano>

The envelope <adresa> is the Brdovec headquarters and carries NO
per-outlet identifiers; the object code WEB-01 names the webshop
publication, not a physical store. One shared webshop price list applies
to all four outlet store rows (the DECISION ruling on #442).

Branch identity
---------------
The census (pharmacies-20261211) holds six records for the chain, but
they collapse to four distinct physical outlets (the DECISION ruling,
same dedup logic as marusic/#447 and ljsb/#432):

  * Brdovec — Zagrebačka 99, 10291 (census lines 1348 sjedište + 1349
    ljekarnička jedinica are the SAME address; collapsed to ONE store);
  * Šenkovec — Zagreba ulica 61, 10292 (line 1350);
  * Klanjec — Kraljevec na Sutli 131, 49290 (line 1351);
  * Zabok — Dubrava Zabočka 90B, 49210 (line 1352).

The OSM-only record (line 1630, Donji Laduč, node n5018776600: bare OSM
node, no brand/operator, no street address, not HZZO-confirmed, not on
the publisher website) is EXCLUDED — a documented exclusion, revisited
only if a live source confirms it. The store codes are the town slugs
(the Vuković pattern); the publisher's object code WEB-01 is validated
and logged, never used as a store identity (it names one webshop object,
not four outlets). Store metadata (address, coordinates) is resolved
through enrichment/stores.csv keyed by the store code (get_mapped_store).

The requested date selects nothing: aktualni.xml is the chain's CURRENT
list at a stable URL (the Vuković "latest feed" pattern). The file's own
publication date is read from the offset-aware <generirano> timestamp
and stamped as each product's published_date — today's mutable XML is
never relabeled as historical data. (A dated archive exists under
/cjenik/arhiva/, out of scope for this ruling.)

Schema (verified live 2026-12-12, 699 <proizvod> rows)
-------------------------------------------------------
Each <proizvod> carries: naziv, sku, marka, aktualna_cijena (dot
decimal), posebni_oblik_prodaje ("ne"/"da"),
naziv_posebnog_oblika_prodaje, sidrena_cijena, referentni_datum (ISO
date), barkod, dostupnost ("dostupno"/…). aktualna_cijena is the
retail price (required); sidrena_cijena is the NN 132/2026 anchor price
with its per-row reference date (referentni_datum read as
anchor_price_date; ANCHOR_PRICE_DATE stays None). posebni_oblik_prodaje
is the NN 101/2026 sale flag; on sale rows the published price is the
sale price, so it turns into special_price (the Instar/Gljz/Marušić
pattern) with naziv_posebnog_oblika_prodaje as special_sale_type.
dostupnost is the availability flag (dostupno → True; the base TRUE
vocabulary). barkod carries pharmacy-internal codes, never a valid EAN
on the measured file, so USE_CHAIN_ID_FOR_INVALID_GTIN clears the
invalid value and the base synthesizes pharmad:<sku> (the #416 pattern).
Rows with an empty sku are rejected (logged): the sku is the product
identity and the barcode synthesis needs it (the Marušić empty-
SifraArtikla pattern).

Politeness
----------
robots.txt is fetched once per run and consulted before the XML
download. The live robots.txt publishes only "User-agent: *" and a
sitemap line — no Disallow, all requests proceed (measured 2026-12-12,
evidence/pharmad-442/robots.txt). A robots.txt that cannot be fetched
fails closed for THIS run (blocked flag + CrawlerBlocked) and leaves the
"loaded" flag unset, so a later run on the same instance re-attempts
rather than proceeding unchecked forever on a cached failure (the
Vuković/Marušić retryable-state pattern, made stricter: a transport
failure is fail-closed, not allow-all). A 404 robots.txt is the
definitive "no rules published" posture (RFC 9309) and allows all.
REQUEST_DELAY is 1.0 s between requests (ticket: at least one second).

Fails closed (the Čakovec rule): a download failure, malformed XML, a
wrong root/version, a missing envelope field, an invalid publication
timestamp or a document with no usable products marks the chain
incomplete (blocked flag + CrawlerBlocked); a single bad product row is
logged and skipped. There is one publisher object, so a failed run yields
no stores at all rather than a partial chain.
"""

import datetime
import logging
from io import BytesIO
from typing import Generator
from urllib.robotparser import RobotFileParser

import httpx
from lxml import etree  # type: ignore

from .base import BaseCrawler, CrawlerBlocked
from .models import Product, Store

logger = logging.getLogger(__name__)


class PharmadCrawler(BaseCrawler):
    """Ljekarne PharmAD price-list adapter (see the module docstring)."""

    CHAIN = "pharmad"
    SITE_URL = "https://www.ljekarne-pharmad.hr"

    # The single flat webshop price list; the stable "latest" URL.
    PRICE_URL = f"{SITE_URL}/cjenik/aktualni.xml"

    # Polite to the retailer: at least one second between requests.
    REQUEST_DELAY = 1.0

    # "barkod" carries pharmacy-internal codes, not GTINs; export the chain
    # product ID when the barcode holds no valid EAN (the #416 pattern).
    USE_CHAIN_ID_FOR_INVALID_GTIN = True

    # The chain publishes the anchor reference date per row
    # ("referentni_datum"); no chain-wide reference date is stated.
    ANCHOR_PRICE_DATE = None

    # The four distinct HZZO-confirmed outlets (the DECISION ruling), in
    # census order. The town slug is the store code and the key in
    # enrichment/stores.csv. The Brdovec headquarters appears once (census
    # lines 1348 + 1349 are the same address); the OSM-only Donji Laduč
    # record (line 1630) is excluded.
    STORE_ORDER = ("brdovec", "senkovec", "klanjec", "zabok")

    # Store names rendered as chain + location.
    STORE_NAMES = {
        "brdovec": "Ljekarne PharmAD Brdovec",
        "senkovec": "Ljekarne PharmAD Šenkovec",
        "klanjec": "Ljekarne PharmAD Klanjec",
        "zabok": "Ljekarne PharmAD Zabok",
    }

    PRICE_MAP = {
        # "aktualna_cijena" is the retail price (required). "sidrena_cijena"
        # is the NN 132/2026 anchor price the chain publishes beside it.
        "price": ("aktualna_cijena", True),
        # No per-unit price is published (the dvorzak/ljekarna_rijeka
        # pattern): the base unit_price = price fallback applies.
        "unit_price": ("", False),
        "anchor_price": ("sidrena_cijena", False),
    }

    FIELD_MAP = {
        "product": ("naziv", True),
        # The sku is the product identity; an empty sku rejects the row (the
        # barcode synthesis needs it, the Marušić empty-SifraArtikla pattern).
        "product_id": ("sku", True),
        "brand": ("marka", False),
        "quantity": ("", False),  # not published
        "unit": ("", False),  # not published
        "barcode": ("barkod", False),
        # The chain publishes no category (the Zadar/Skupnjak pattern).
        "category": ("", False),
        # The anchor reference date the chain publishes per row (ISO).
        "anchor_price_date": ("referentni_datum", False),
        # The name the chain publishes for a special form of sale, present
        # only on the rows it flags "da".
        "special_sale_type": ("naziv_posebnog_oblika_prodaje", False),
    }

    # posebni_oblik_prodaje is the NN 101/2026 sale flag ("ne"/"da");
    # dostupnost is the availability flag ("dostupno"/…).
    BOOL_MAP = {
        "on_special": ("posebni_oblik_prodaje", False),
        "available": ("dostupnost", False),
    }

    # A file missing any of these is a breaking format change and is
    # abandoned, never parsed as one column.
    REQUIRED_COLUMNS = [
        "naziv",
        "sku",
        "aktualna_cijena",
    ]

    # Not required on every file, so a missing one is a warning, not an
    # abandoned file.
    OPTIONAL_COLUMNS = [
        "marka",
        "posebni_oblik_prodaje",
        "naziv_posebnog_oblika_prodaje",
        "sidrena_cijena",
        "referentni_datum",
        "barkod",
        "dostupnost",
    ]

    # The envelope tags the publisher object must carry (validated, then
    # logged; a missing one is a breaking format change).
    ENVELOPE_FIELDS = [
        "oblik_objekta",
        "adresa",
        "oznaka_objekta",
        "broj_pohrane",
        "generirano",
    ]

    def __init__(self):
        super().__init__()
        self._robots: RobotFileParser | None = None
        self._robots_loaded = False

    # --- robots ----------------------------------------------------------

    def _ensure_robots(self) -> None:
        """
        Fetch and parse robots.txt once for this run.

        The live robots.txt publishes no Disallow rules (measured
        2026-12-12): all requests proceed and the loaded flag is set. A
        robots.txt that cannot be fetched fails closed for THIS run (the
        chain is marked incomplete) and the loaded flag is left unset, so
        a later run on the same instance re-attempts rather than
        proceeding unchecked forever on a cached failure (the
        Vuković/Marušić retryable-state pattern, made stricter: a
        transport failure is fail-closed, not allow-all). A 404 is the
        definitive "no rules published" posture (RFC 9309): all requests
        proceed and the flag is set.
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

    # --- XML parsing -----------------------------------------------------

    def fix_product_data(self, data: dict) -> dict:
        on_special = data.pop("on_special", None)
        data = super().fix_product_data(data)

        # One price column plus a DA/NE flag: on sale rows the published
        # price is the sale price, and the regular price is not published.
        # Storing the price as both regular and special keeps sale rows in
        # the neutral NO_DISCOUNT state unless a reference contradicts the
        # claim (issue #37); the fake-sale check (#507) reads the flag.
        if on_special and data.get("special_price") is None:
            data["special_price"] = data["price"]

        return data

    def _parse_document(self, content: bytes) -> tuple[list[Product], datetime.date]:
        """
        Parse and validate one price-list document.

        Document-level problems (a wrong root or version, a missing
        envelope field, an invalid publication timestamp, no product
        rows) raise and abandon the file; a single bad row is logged and
        skipped.

        Returns:
            The parsed products and the publication date read from the
            offset-aware <generirano> timestamp.

        Raises:
            ValueError: If the document fails any validation.
        """
        parser = etree.XMLParser(resolve_entities=False, no_network=True)
        try:
            root = etree.fromstring(content, parser=parser)
        except etree.XMLSyntaxError as e:
            raise ValueError(f"Malformed PharmAD XML: {e}") from e

        if root is None or root.tag != "cjenik":
            raise ValueError(
                f"Unexpected PharmAD XML root: {root.tag if root is not None else None}"
            )
        if root.get("verzija") != "1.0":
            raise ValueError(f"Unexpected PharmAD XML version: {root.get('verzija')!r}")

        # Envelope identity: every publisher-object tag must be present and
        # non-empty. The object code is logged, never used as a store key.
        envelope = {}
        for field in self.ENVELOPE_FIELDS:
            value = (root.findtext(field) or "").strip()
            if not value:
                raise ValueError(f"Missing envelope field: <{field}>")
            envelope[field] = value
        logger.info(
            f"{self.CHAIN}: publisher object {envelope['oznaka_objekta']!r} "
            f"({envelope['oblik_objekta']!r}), address {envelope['adresa']!r}, "
            f"broj_pohrane {envelope['broj_pohrane']}"
        )

        # The publication timestamp must be offset-aware; a naive timestamp
        # cannot be trusted as a publication date.
        try:
            published = datetime.datetime.fromisoformat(envelope["generirano"])
        except ValueError as e:
            raise ValueError(
                f"Invalid <generirano> timestamp: {envelope['generirano']!r}"
            ) from e
        if published.tzinfo is None:
            raise ValueError(
                f"<generirano> is not offset-aware: {envelope['generirano']!r}"
            )
        published_date = published.date()

        elements = root.findall("./proizvodi/proizvod")
        self.check_xml_columns(elements)

        products = []
        for element in elements:
            try:
                product = self.parse_xml_product(element)
                if not product.price.is_finite() or product.price <= 0:
                    raise ValueError("Invalid retail price")
            except (ValueError, TypeError) as e:
                logger.warning(f"{self.CHAIN}: skipping invalid row: {e}")
                continue
            # Per-price provenance (#581): the file the prices came from
            # and the publication date stated in its envelope.
            product.source_file = "aktualni.xml"
            product.source_url = self.PRICE_URL
            product.published_date = published_date
            products.append(product)

        if not products:
            raise ValueError("The price list published no usable products")

        return products, published_date

    def parse_xml(self, content: bytes) -> list[Product]:
        """
        Parse one price-list document into products.

        Raises:
            ValueError: If the document fails any validation (see
                _parse_document).
        """
        products, _date = self._parse_document(content)
        return products

    # --- streaming -------------------------------------------------------

    def iter_stores(self, date: datetime.date) -> Generator[Store, None, None]:
        """
        Fetch the chain's single price list and yield one Store per outlet.

        The date argument selects nothing: aktualni.xml is the chain's
        current list at a stable URL (the Vuković "latest feed" pattern);
        each product carries the file's own publication date read from
        <generirano>. One shared webshop price list applies to all four
        outlet store rows (the DECISION ruling).

        A download failure, malformed XML or a document with no usable
        products marks the chain incomplete (blocked + CrawlerBlocked).
        There is one publisher object, so a failed run yields no stores
        at all; the stores yielded before a failure are kept by
        crawl_chain.

        Args:
            date: The date to crawl for (the file is "latest"; the date
                selects nothing)

        Yields:
            Store objects, each with the shared products.

        Raises:
            CrawlerBlocked: On a robots.txt exclusion, a failed download
                or a document that fails validation.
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
            buffer = BytesIO()
            self.fetch_binary(self.PRICE_URL, buffer)
            content = buffer.getvalue()
        except CrawlerBlocked:
            raise
        except Exception as e:
            logger.error(f"Failed to download {self.PRICE_URL}: {e}", exc_info=True)
            self.blocked = True
            raise CrawlerBlocked(
                f"{self.CHAIN}: {self.PRICE_URL} failed to download; chain incomplete"
            ) from e

        try:
            products, _published = self._parse_document(content)
        except CrawlerBlocked:
            raise
        except Exception as e:
            logger.error(f"Failed to parse {self.PRICE_URL}: {e}", exc_info=True)
            self.blocked = True
            raise CrawlerBlocked(
                f"{self.CHAIN}: {self.PRICE_URL} failed to parse; chain incomplete"
            ) from e

        for code in self.STORE_ORDER:
            store = self.get_mapped_store(code, self.STORE_NAMES[code])
            # The chain is pharmacies end to end (census, NN 132/2026); the
            # store type is a chain-level fact, not location data.
            store.store_type = "pharmacy"
            store.items = list(products)
            logger.info(f"{store.name}: {len(products)} products")
            yield store

    def get_all_products(self, date: datetime.date) -> list[Store]:
        """All stores for the date, for tests and __main__ blocks."""
        return list(self.iter_stores(date))


if __name__ == "__main__":
    import sys

    logging.basicConfig(level=logging.DEBUG)
    crawler = PharmadCrawler()
    try:
        stores = crawler.get_all_products(datetime.date.today())
    except CrawlerBlocked as e:
        print(f"CRAWLER_BLOCKED: {e}", file=sys.stderr)
        sys.exit(2)
    for store in stores:
        print(store)
        if store.items:
            print(f"  first item: {store.items[0]}")
