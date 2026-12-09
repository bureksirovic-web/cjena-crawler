import datetime
import logging
import re
from io import BytesIO
from urllib.parse import urlsplit

from bs4 import BeautifulSoup
from lxml import etree  # type: ignore

from crawler.store.models import Product, Store

from .base import BaseCrawler, CrawlerBlocked

logger = logging.getLogger(__name__)


class IstarskeCrawler(BaseCrawler):
    """
    Crawler for Istarske ljekarne (Istria pharmacy chain) prices.

    Istarske ljekarne publishes daily price lists per branch on
    https://www.istarske-ljekarne.hr/cjenik/: one card per branch (13
    branches as of 2026-12) with the current goods list and an archive of
    the last days' lists, each published as both CSV and XML
    (`.../cjenik/<branch>/roba.csv` and `roba.xml`, archives under
    `.../arhiva/roba-YYYYMMDD-HHMMSS-hash.csv`). NN 132/2026 requires
    pharmacies to publish daily price lists of non-prescription goods;
    the site serves the published files directly, so no product pages
    are scraped. The retailer is "Zdravstvena ustanova Istarske
    ljekarne", OIB 68657585843 (stated on the index page and in the XML
    root element).

    Two file schemas are published, and both are parsed:

    * Twelve branches use the NN schema shared with Ljekarne Srce:
      naziv, sifra, marka, neto_kolicina, jedinica_mjere,
      maloprodajna_cijena, poseban_oblik_prodaje,
      cijena_za_jedinicu_mjere, barkod, ean_barkod, bazna_cijena.
      "bazna_cijena" is the NN 132/2026 base (anchor) price; the header
      states no reference date, so ANCHOR_PRICE_DATE stays None.
      "poseban_oblik_prodaje" is the NN 101/2026 sale flag (DA/NE
      shape); the column exists but the chain publishes it empty so far.
      No availability column is published.
    * The Vodnjan branch publishes a different schema: sifra, naziv,
      vrsta, maloprodajna_cijena, jedinica_mjere,
      cijena_za_jedinicu_mjere, sidrena_cijena, sidrena_cijena_datum,
      barkod, dostupnost. "sidrena_cijena" is the same anchor price
      under the NN name, published per row together with its reference
      date ("sidrena_cijena_datum", ISO); "dostupnost" is the NN 101/2026
      availability flag (dostupno/nedostupno) and "vrsta" is published
      "proizvod" on every row.

    The presence-based column specs pick the anchor column per file
    (bazna_cijena or sidrena_cijena), so one set of maps covers both
    schemas; a file with neither fails the column check.

    Barcode: "ean_barkod" is the full EAN-13 when published and "barkod"
    is sometimes a shortened in-store code (measured across all 13
    branches on 2026-12-09: ean_barkod never occurs alone, and where both
    are present the ean is a valid EAN-13 while barkod is not on 1041
    rows). The row parsers prefer ean_barkod when it carries a value and
    fall back to barkod; the base spec list matches on column presence,
    not value, so the preference is applied in parse_csv_row and
    parse_xml_product. Rows with no barcode get the synthesized
    istarske:<sifra> code (base contract).

    The services lists ("Aktualni cjenik · Usluge") are not product
    lists and are skipped, like Ljekarne Srce's. Rows with a price of 0
    are not for sale and are skipped (none published today; the rule is
    armed as Ljekarne Srce's).

    Each branch is fetched as CSV first, with its XML as the fallback;
    a branch failing both is skipped, not the chain — the daily
    completeness gate catches the loss.
    """

    CHAIN = "istarske"
    BASE_URL = "https://www.istarske-ljekarne.hr"
    INDEX_URL = f"{BASE_URL}/cjenik/"

    # Polite to the retailer: at least two seconds between requests.
    REQUEST_DELAY = 2.0

    # The card section holding the current goods list is labelled
    # "Aktualni cjenik · Roba"; the services section is "Usluge".
    CURRENT_ROBA_LABEL = "Aktualni cjenik · Roba"

    # Archive file names carry the publication date:
    # ".../arhiva/roba-20261207-082831-7940cfff.csv". The suffix is
    # matched case-insensitively: a branch publishing ".CSV" is still a
    # valid price list (Luna review, PR #210).
    ARCHIVE_FILE_PATTERN = re.compile(
        r"/arhiva/roba-(\d{8})-\d{6}-[0-9a-f]+\.csv$", re.IGNORECASE
    )
    # The current list's validity note: "Vrijedi od 08.12.2026. u 08:10".
    PUBLISHED_PATTERN = re.compile(r"Vrijedi od (\d{2})\.(\d{2})\.(\d{4})\.")
    # The card's address line: "Giardini 14, 52100 Pula" -> street,
    # postcode, city.
    ADDRESS_PATTERN = re.compile(r"^(.*),\s*(\d{5})\s+(.+)$")

    PRICE_MAP = {
        "price": ("maloprodajna_cijena", False),
        "unit_price": ("cijena_za_jedinicu_mjere", False),
        # The anchor column is bazna_cijena on twelve branches and
        # sidrena_cijena on Vodnjan; presence picks the published one.
        "anchor_price": (["bazna_cijena", "sidrena_cijena"], False),
    }

    FIELD_MAP = {
        "product": ("naziv", True),
        "product_id": ("sifra", True),
        "brand": ("marka", False),
        "quantity": ("neto_kolicina", False),
        "unit": ("jedinica_mjere", False),
        # The ean_barkod preference is applied in parse_csv_row /
        # parse_xml_product (see the class docstring).
        "barcode": ("barkod", False),
        "category": ("", False),  # not published
        # Vodnjan publishes the anchor reference date per row; the other
        # branches publish none (their header states no reference date).
        "anchor_price_date": ("sidrena_cijena_datum", False),
    }

    BOOL_MAP = {
        # NN 101/2026 availability: published only by the Vodnjan branch
        # today (dostupno/nedostupno); absent elsewhere, so None, which
        # must not be read as "unavailable".
        "available": ("dostupnost", False),
        # NN 101/2026 sale flag; published empty everywhere so far.
        "on_special": ("poseban_oblik_prodaje", False),
    }

    REQUIRED_COLUMNS = [
        "naziv",
        "sifra",
        "maloprodajna_cijena",
        # At least one anchor column: bazna_cijena (twelve branches) or
        # sidrena_cijena (Vodnjan).
        ["bazna_cijena", "sidrena_cijena"],
        "barkod",
    ]

    # Not required by NN 101/2026 on every branch, so a missing one is a
    # warning, not an abandoned file: the Vodnjan schema lacks the NN
    # schema's marka/neto_kolicina/poseban_oblik_prodaje/ean_barkod, and
    # the NN schema lacks the Vodnjan columns.
    OPTIONAL_COLUMNS = [
        "marka",
        "neto_kolicina",
        "jedinica_mjere",
        "cijena_za_jedinicu_mjere",
        "poseban_oblik_prodaje",
        "ean_barkod",
        "vrsta",
        "sidrena_cijena_datum",
        "dostupnost",
    ]

    def get_index(
        self, date: datetime.date
    ) -> list[tuple[str, str, Store, datetime.date]]:
        """
        Return (CSV URL, XML URL, store, published date) for the date.

        Every card publishes the current goods list plus an archive of
        recent lists. The list valid for the wanted date is the most
        recent one published on or before it: the current list when its
        validity start ("Vrijedi od ...") is on or before the date,
        otherwise the newest archive file (its file name carries the
        publication date). A card whose lists all postdate the wanted
        date contributes nothing.

        The store metadata (name, address) comes from the card; the
        store ID is the branch slug from the URL, the identifier the
        chain publishes.

        Raises:
            ValueError: If no card publishes a list for the date.
        """
        content = self.fetch_text(self.INDEX_URL)
        soup = BeautifulSoup(content, "html.parser")

        entries: list[tuple[str, str, Store, datetime.date]] = []
        seen: list[datetime.date] = []
        for card in soup.select("section.ilj-card"):
            candidates = self._card_candidates(card)
            seen.extend(published for published, _csv, _xml in candidates)
            chosen = max(
                (c for c in candidates if c[0] <= date),
                key=lambda c: c[0],
                default=None,
            )
            if chosen is None:
                continue
            store = self._card_store(card, chosen[1])
            if store is None:
                continue
            entries.append((chosen[1], chosen[2], store, chosen[0]))

        if not entries:
            raise ValueError(
                f"No price list found for {date} "
                f"(available: {sorted(set(seen), reverse=True)})"
            )

        logger.info(f"Found {len(entries)} Istarske ljekarne price list(s) for {date}")
        return entries

    # Only the chain's own site may serve the price lists. A malformed
    # or compromised index link must not make the crawler fetch unrelated
    # URLs or derive store IDs from them (Luna review, PR #210).
    ALLOWED_HOSTS = {"istarske-ljekarne.hr", "www.istarske-ljekarne.hr"}

    def _is_chain_url(self, url: str) -> bool:
        """True when the URL is HTTPS on the chain's own host."""
        parts = urlsplit(url)
        return parts.scheme == "https" and (parts.hostname or "") in self.ALLOWED_HOSTS

    def _chain_link(self, link):
        """Return the link element, or None when it points off-chain.

        Off-chain links are rejected here, before they can be fetched or
        turned into a store (Luna review, PR #210).
        """
        if link is None:
            return None
        href = str(link["href"])
        if not self._is_chain_url(href):
            logger.warning(f"Goods list link is off-chain, skipping: {href}")
            return None
        return link

    def _card_candidates(self, card) -> list[tuple[datetime.date, str, str]]:
        """
        List every goods file a card publishes: (published date, CSV URL,
        XML URL), current first, then the archive entries.

        The services section ("Usluge") is not a product list and is
        skipped. A current list missing its CSV or XML link, or whose
        validity note carries no date, is skipped with a warning. Links
        that do not point at the chain's own HTTPS host are rejected
        before they can be fetched or turned into a store (PR #210).
        """
        candidates: list[tuple[datetime.date, str, str]] = []
        for section in card.select("div.ilj-list"):
            label = section.select_one("p.ilj-label")
            if label is None or label.get_text(strip=True) != self.CURRENT_ROBA_LABEL:
                continue

            # The "i" flag makes the suffix match case-insensitive, so a
            # branch publishing ".CSV" links is not dropped (PR #210).
            current_csv = self._chain_link(
                section.select_one("a.ilj-btn:not(.ilj-sec)[href$='.csv' i]")
            )
            current_xml = self._chain_link(
                section.select_one("a.ilj-btn:not(.ilj-sec)[href$='.xml']")
            )
            meta = section.select_one("p.ilj-meta")
            if current_csv is None or current_xml is None or meta is None:
                logger.warning(
                    f"Current goods list has no CSV/XML link or no date: "
                    f"{label.get_text(strip=True)}"
                )
            else:
                m = self.PUBLISHED_PATTERN.search(meta.get_text(strip=True))
                if m is None:
                    logger.warning(
                        f"No date in validity note: {meta.get_text(strip=True)!r}"
                    )
                else:
                    published = datetime.date(
                        int(m.group(3)), int(m.group(2)), int(m.group(1))
                    )
                    candidates.append(
                        (published, str(current_csv["href"]), str(current_xml["href"]))
                    )

            for entry in section.select("details .ilj-entry"):
                csv_link = self._chain_link(
                    entry.select_one("a.ilj-btn[href$='.csv' i]")
                )
                xml_link = self._chain_link(entry.select_one("a.ilj-btn[href$='.xml']"))
                if csv_link is None or xml_link is None:
                    continue
                m = self.ARCHIVE_FILE_PATTERN.search(
                    urlsplit(str(csv_link["href"])).path
                )
                if m is None:
                    logger.warning(f"No date in archive file name: {csv_link['href']}")
                    continue
                digits = m.group(1)
                candidates.append(
                    (
                        datetime.date(
                            int(digits[:4]), int(digits[4:6]), int(digits[6:])
                        ),
                        str(csv_link["href"]),
                        str(xml_link["href"]),
                    )
                )
        return candidates

    def _card_store(self, card, csv_url: str) -> Store | None:
        """
        Build the store from its card.

        Args:
            card: The section.ilj-card element.
            csv_url: The branch's CSV URL; its path carries the branch
                slug used as the store ID.

        Returns:
            Store without products, or None when the card carries no
            name or no branch slug.
        """
        name_el = card.select_one("h2.ilj-name")
        if name_el is None:
            logger.warning(f"Card has no name, skipping: {csv_url}")
            return None

        # The store ID is derived from the URL, so the URL must be on
        # the chain's own host first (Luna review, PR #210).
        if not self._is_chain_url(csv_url):
            logger.warning(f"CSV URL is off-chain, skipping store: {csv_url}")
            return None

        parts = urlsplit(csv_url).path.strip("/").split("/")
        if len(parts) < 2 or not parts[1]:
            logger.warning(f"URL carries no branch slug, skipping: {csv_url}")
            return None

        addr_el = card.select_one("p.ilj-addr")
        address = addr_el.get_text(strip=True) if addr_el else ""
        m = self.ADDRESS_PATTERN.match(address)
        if m is None:
            logger.warning(f"Unparsable address {address!r}, keeping the raw text")
            street, zipcode, city = address, "", ""
        else:
            street, zipcode, city = m.group(1).strip(), m.group(2), m.group(3).strip()

        return Store(
            chain=self.CHAIN,
            store_id=parts[1],
            name=name_el.get_text(strip=True),
            store_type="pharmacy",
            city=city,
            street_address=street,
            zipcode=zipcode,
        )

    def _load_items(self, csv_url: str, xml_url: str) -> list[Product] | None:
        """
        Load one branch's goods list: the CSV first, the XML as fallback.

        Returns:
            The parsed products, or None when both formats failed (the
            branch is skipped, the chain is not).
        """
        try:
            # UTF-8 without BOM today; utf-8-sig also reads a BOM if the
            # chain ever adds one. NN 101/2026 fixes the CSV delimiter
            # to ";"; a file that changed it fails loudly in
            # check_columns rather than parsing as one column.
            text = self.fetch_text(csv_url, encodings=["utf-8-sig"])
            return self.parse_csv(text, delimiter=";")
        except CrawlerBlocked:
            raise
        except Exception as e:
            logger.warning(f"CSV failed for {csv_url}, trying the XML: {e}")

        try:
            buffer = BytesIO()
            self.fetch_binary(xml_url, buffer)
            return self.parse_xml_content(buffer.getvalue())
        except CrawlerBlocked:
            raise
        except Exception as e:
            logger.error(f"XML failed for {xml_url}: {e}", exc_info=True)
            return None

    def iter_stores(self, date: datetime.date):
        """
        Yield the chain's stores for the date, each one when it is complete.

        Raises:
            CrawlerBlocked: Upstream is refusing our requests.
        """
        try:
            entries = self.get_index(date)
        except ValueError as e:
            # No file for the date is a normal gap, not a format break.
            logger.info(f"No Istarske ljekarne price list for {date}: {e}")
            return

        for csv_url, xml_url, store, published in entries:
            items = self._load_items(csv_url, xml_url)
            if items is None:
                logger.error(f"Skipping {store.name}: CSV and XML both failed")
                continue

            # The publication date is stated per list on the index page
            # (the current list's validity note, the archive file name);
            # it is per-price provenance (#581), never a guess.
            for product in items:
                product.published_date = published

            store.items = items
            logger.info(f"Istarske ljekarne {store.name}: {len(items)} products")
            yield store

    def get_all_products(self, date: datetime.date) -> list[Store]:
        """All stores for the date, for tests and __main__ blocks."""
        return list(self.iter_stores(date))

    def parse_xml_content(self, content: bytes) -> list[Product]:
        """
        Parse one XML goods list into products.

        Every <zapis> element is one product; the root element states
        the retailer OIB. A row that fails to parse is logged and
        skipped, a file missing a required tag is abandoned.

        Raises:
            ValueError: If a required tag is missing.
        """
        root = etree.fromstring(content)
        elements = root.xpath("//zapis")
        self.check_xml_columns(elements)

        products = []
        for element in elements:
            try:
                products.append(self.parse_xml_product(element))
            except Exception as e:
                logger.warning(f"Failed to parse product: {e}", exc_info=True)
                continue
        return products

    def parse_csv_row(self, row: dict) -> Product:
        # The barcode rule needs values, but the base spec list matches on
        # column presence: a row whose ean_barkod column is present but
        # empty would stop at it and never read barkod. Copy the ean
        # value into the barkod slot when it carries one (see the class
        # docstring for the measurement behind the rule).
        # A row with more fields than the header puts the extras under
        # the None key (csv's restkey), which the base lowercasing can't
        # handle; drop them rather than lose the whole row.
        row = {k.lower(): v for k, v in row.items() if k is not None}
        # Quote-stripped first: a value that is only quotes carries no
        # barcode, and the preference must fall through to barkod.
        ean = (row.get("ean_barkod") or "").replace('"', "").replace("'", "").strip()
        if ean:
            row["barkod"] = ean
        return super().parse_csv_row(row)

    def parse_xml_product(self, elem) -> Product:
        # Same barcode rule as parse_csv_row: prefer ean_barkod when it
        # carries a value (quote-stripped first, as there). The zapis tree
        # was parsed here and is used once, so the barkod tag's text can
        # be replaced in place.
        ean = (
            self._xml_text(elem, ["ean_barkod"])
            .replace('"', "")
            .replace("'", "")
            .strip()
        )
        if ean:
            for barkod_elem in elem.xpath("barkod"):
                barkod_elem.text = ean
        return super().parse_xml_product(elem)

    def keep_row(self, row: dict[str, str]) -> bool:
        # Rows the chain publishes without a price (0.00) are not for
        # sale; skipping them keeps them out of the per-row error log.
        # None of the branches publishes one today (2026-12-09); the
        # rule is armed as Ljekarne Srce's.
        if self.parse_price(row.get("maloprodajna_cijena"), required=False) == 0:
            return False
        return True

    def fix_product_data(self, data: dict) -> dict:
        on_special = data.pop("on_special", None)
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
    crawler = IstarskeCrawler()
    stores = crawler.get_all_products(datetime.date.today())
    # Guard empty results: indexing without a check raises IndexError
    # when the chain publishes nothing for today (Luna review, PR #210).
    if not stores:
        print("No stores returned.")
    elif not stores[0].items:
        print(stores[0])
        print("No products in the first store.")
    else:
        print(stores[0])
        print(stores[0].items[0])
