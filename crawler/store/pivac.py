import datetime
import logging
import re
from urllib.parse import urljoin

import httpx
from bs4 import BeautifulSoup

from crawler.store.models import Store

from .base import BaseCrawler

logger = logging.getLogger(__name__)


class PivacCrawler(BaseCrawler):
    """
    Crawler for Pivac (butcher shops and markets).

    Each day has a page at /hr/cjenici/YYYY-MM-DD, which links one ZIP with a
    CSV per store. The file names carry the store's city and street without
    diacritics and without a separator between them, so the store details
    come from enrichment/stores.csv, keyed by the store code in the file name.
    """

    CHAIN = "pivac"
    BASE_URL = "https://pivac.hr"
    DAY_URL = BASE_URL + "/hr/cjenici/{date:%Y-%m-%d}"

    # 28128148322_Mesnica_Vrgorac_Hrvatskih_Velikana_49_T001_roba_1_20261125_0800.csv
    # "roba" is the goods list; a services list ("usluge") would not match.
    FILE_PATTERN = re.compile(r"_(T\d{3})_roba_\d+_(\d{8})_\d{4}\.csv$")

    PRICE_MAP = {
        "price": ("MALOPRODAJNA_CIJENA", False),
        "unit_price": ("CIJENA_ZA_JEDINICU_MJERE", False),
        "anchor_price": ("BAZNA_CIJENA", False),
    }

    # EAN_BARKOD is empty in every row, BARKOD holds the barcodes.
    FIELD_MAP = {
        "product": ("NAZIV", True),
        "product_id": ("ŠIFRA", True),
        "brand": ("MARKA", False),
        "quantity": ("NETO_KOLIČINA", False),
        "unit": ("JEDINICA_MJERE", False),
        "barcode": ("BARKOD", False),
        "category": ("", False),
    }

    # DA/NE. There is no separate special price and no name for the sale.
    BOOL_MAP = {
        "on_special": ("POSEBAN_OBLIK_PRODAJE", False),
    }

    # Without the flag, sale prices would pass as regular prices.
    REQUIRED_COLUMNS = [
        "NAZIV",
        "ŠIFRA",
        "MARKA",
        "JEDINICA_MJERE",
        "MALOPRODAJNA_CIJENA",
        "POSEBAN_OBLIK_PRODAJE",
        "BARKOD",
        "BAZNA_CIJENA",
    ]

    OPTIONAL_COLUMNS = [
        "NETO_KOLIČINA",
        "CIJENA_ZA_JEDINICU_MJERE",
    ]

    # The "BAZNA_CIJENA" header states no date
    ANCHOR_PRICE_DATE = None

    # cjena-crawler#228: tray notation in a product name — "N/1" or
    # "N komada"/"N KOM" as a standalone token. The lookbehind keeps comma
    # decimals and dots from joining the notation ("0,25/1" oil cans,
    # "PAK.10/1"), so only a bare integer count matches. Group 1 captures
    # the count N, used by the pack-total discriminator (cjena-crawler#229).
    TRAY_NOTATION = re.compile(
        r"(?<![0-9.,])(\d{1,3})\s*(?:/1\b|komada?\b|kom\b)", re.IGNORECASE
    )

    # cjena-crawler#229 round 6 (Luna): issue #228 is about egg pricing, and
    # the piece-sold shape also matches non-egg products (a 10-pack of IQOS
    # sticks, a 3-pack of condoms) where "N/1" or "N komada" describes the
    # pack contents rather than a single purchasable item. Piece-sold
    # normalization is therefore limited to egg rows: the name must contain
    # "JAJA"/"JAJE" as a word (word-boundary, case-insensitive). Non-egg
    # rows keep main's published quantity untouched.
    EGG_NAME = re.compile(r"\bJAJ[AE]", re.IGNORECASE)

    # cjena-crawler#229 round 10 (Luna): the pack-total discriminator is
    # restricted to the *PIVAC product family. A source scan of the
    # 2026-12-08 price list (190 store files, 1,775,360 rows) found
    # exactly 950 egg rows matching the count/100 discriminator shape,
    # ALL of them *PIVAC (5 distinct names: JAJA 10, JAJA M 20, JAJA M 30,
    # JAJA S 20, JAJA S 30 komada*PIVAC) and zero non-PIVAC rows — so the
    # family check keeps every genuine pack-total row and stops the
    # discriminator from keeping a genuine piece-sold egg row outside the
    # family (e.g. "JAJA M 10 komada*XYZ" at NETO 0,1) that happens to
    # match the placeholder shape.
    PIVAC_FAMILY = re.compile(r"PIVAC", re.IGNORECASE)

    def get_zip_url(self, date: datetime.date) -> str | None:
        """
        Find the ZIP for the date on its day page.

        Args:
            date: The date of the price list

        Returns:
            URL of the ZIP, or None if there is no price list for the date

        Raises:
            ValueError: The day page has no ZIP link.
        """
        url = self.DAY_URL.format(date=date)
        try:
            content = self.fetch_text(url)
        except httpx.HTTPStatusError as err:
            if err.response.status_code == 404:
                return None
            raise

        link = BeautifulSoup(content, "html.parser").select_one(
            "a.pricelist-day__zip[href]"
        )
        if link is None:
            raise ValueError(f"No ZIP link on {url}")

        return urljoin(url, str(link["href"]))

    def get_all_products(self, date: datetime.date) -> list[Store]:
        zip_url = self.get_zip_url(date)
        if zip_url is None:
            logger.info(f"No Pivac price list for {date}")
            return []

        stores = []
        expected_date = f"{date:%Y%m%d}"
        for filename, content in self.get_zip_contents(zip_url, ".csv"):
            m = self.FILE_PATTERN.search(filename)
            if not m:
                logger.warning(f"Skipping {filename}: unexpected file name")
                continue

            store_id, file_date = m.groups()
            if file_date != expected_date:
                logger.warning(f"Skipping {filename}: not for {date}")
                continue

            try:
                products = self.parse_csv(content.decode("utf-8"), delimiter=";")
            except Exception as e:
                logger.error(f"Error processing {filename}: {e}", exc_info=True)
                continue

            store = self.get_mapped_store(store_id, f"Pivac {store_id}")
            store.items = products
            stores.append(store)

        return stores

    def fix_product_data(self, data: dict) -> dict:
        on_special = data.pop("on_special", None)

        # Before super(): it falls unit_price back to price, erasing whether
        # the chain published a unit price (cjena-crawler#228).
        data["quantity"] = self._normalize_piece_quantity(data)

        data = super().fix_product_data(data)

        # One price column plus a DA/NE flag: on sale rows the published price
        # is the sale price, and the regular price is not published.
        if on_special:
            data["special_price"] = data["price"]

        return data

    def _normalize_piece_quantity(self, data: dict) -> str:
        """
        Make egg piece-sold rows unambiguous for downstream (cjena-crawler#228).

        pivac publishes egg rows sold as single pieces — "JAJA M 10/1",
        "JAJA M 10 komada*PIKO" — with a placeholder NETO_KOLIČINA (0,01 /
        0,001 KOM) and no unit price. The price is the per-piece price
        (0,18 € matches the 0,25 €/egg unit price published on the
        comparable pack rows), but the tray notation in the name made
        downstream read it as the pack total.

        Such an egg row is normalized to quantity "1": one purchasable
        piece at the published price. With no published unit price the base
        falls unit_price back to price, so the row's per-base-unit price is
        the published price either way — normalization changes only the
        junk quantity, never a price.

        The normalization is limited to egg rows (cjena-crawler#229 round
        6, Luna): issue #228 is about egg pricing, and the broad piece-sold
        shape also matches non-egg products (a 10-pack of IQOS sticks, a
        3-pack of condoms) where "N/1" or "N komada" describes the pack
        contents rather than a single purchasable item. Every non-egg row
        keeps its published quantity — main's untouched behaviour. A scan
        of the 2026-12-08 source (190 store files, 1,775,360 rows) shows
        118 distinct rows match the broad shape; of those, exactly the 9
        egg rows reach this normalizer (the 4 per-piece rows normalize to
        "1", the 5 egg *PIVAC pack rows are kept by the discriminator
        below); the other 109 are non-egg and keep their published
        quantity. The egg name check adds no false positives on that
        source: the chocolate-egg rows (KINDER, MILKA, ...) all carry a
        published unit price, a PAK unit, or no tray notation, so they
        never reach the normalizer either.

        Egg pack-total rows must keep their published quantity
        (cjena-crawler#229, Luna S2): "JAJA M 20 komada*PIVAC" at 2,64 €
        (NETO 0,2) is a whole 20-pack, and setting quantity "1" would
        claim one egg costs 2,64 €. The discriminator is product-specific
        evidence, not the published price: pivac encodes a pack count into
        NETO as count/100 (10 -> 0,1; 20 -> 0,2; 30 -> 0,3). A row keeps
        its published quantity ONLY when the *PIVAC product family check
        also holds: the name contains "PIVAC" (case-insensitive), count >=
        2, and NETO*100 equals the integer count in the tray notation.
        Round-10 (Luna) restricted the exception to the *PIVAC family:
        without it, a genuine piece-sold egg row outside the family (e.g.
        "JAJA M 10 komada*XYZ" at NETO 0,1) could match the placeholder
        shape and be kept as a pack total. A source scan of the
        2026-12-08 price list (190 store files, 1,775,360 rows) backs the
        restriction with zero regression: exactly 950 egg rows match the
        count/100 discriminator shape, ALL of them are *PIVAC (5 distinct
        names), and zero non-PIVAC rows match. Non-PIVAC egg rows with a
        matching NETO fall through to the "1" normalization. The published
        price is still not used as a gate.

        An egg row keeps its published quantity when it has a published
        unit price, a unit other than KOM, no tray notation in the name, a
        quantity that is not a placeholder fraction (0 < NETO < 1), or a
        NETO of count/100 on a *PIVAC-family row. Meat rows with real
        weights are unaffected: they carry a unit price or no tray
        notation, and the KOM gate excludes KG rows outright.

        Args:
            data: Row data as parsed by parse_csv_row (quantity/unit are
                the raw published strings)

        Returns:
            The quantity to store: "1" for egg piece-sold rows, else the
            published value unchanged.
        """
        quantity = (data.get("quantity") or "").strip()
        product = data.get("product") or ""
        # Egg-only gate (cjena-crawler#229 round 6): every non-egg row keeps
        # its published quantity (main's behaviour, untouched).
        if self.EGG_NAME.search(product) is None:
            return quantity
        if (
            data.get("unit", "").strip().upper() != "KOM"
            or data.get("unit_price") is not None
        ):
            return quantity
        match = self.TRAY_NOTATION.search(product)
        if match is None:
            return quantity

        try:
            value = float(quantity.replace(",", "."))
        except (TypeError, ValueError):
            return quantity
        if not 0 < value < 1:
            return quantity

        # Pack-total discriminator (cjena-crawler#229, Luna S2 + round-10
        # restriction): pivac encodes a pack count into NETO as count/100.
        # The exception is restricted to the *PIVAC family — a row keeps
        # its published quantity only when the name contains "PIVAC"
        # (case-insensitive), count >= 2, and NETO*100 equals the integer
        # count in the tray notation; every other gate-matched row is a
        # single purchasable unit. The 2026-12-08 source scan (950
        # matching rows, all *PIVAC, 0 non-PIVAC) shows the restriction
        # keeps every genuine pack-total row.
        count = int(match.group(1))
        if (
            count >= 2
            and abs(value * 100 - count) < 1e-6
            and self.PIVAC_FAMILY.search(product) is not None
        ):
            return quantity
        # cjena-hr #801: log the garbage we refuse to propagate as
        # authoritative — a placeholder NETO on an egg piece-sold row is
        # normalized to "1" (one purchasable piece at the published price);
        # debug level keeps the 1.7M-row daily crawl quiet while ops can
        # still see every rewrite.
        logger.debug(
            "cjena-crawler#228/#801: egg piece-sold row %r — placeholder "
            "NETO quantity %r is not an authoritative pack size; "
            "normalizing to '1' (per-piece price)",
            product,
            quantity,
        )
        return "1"


if __name__ == "__main__":
    logging.basicConfig(level=logging.DEBUG)
    crawler = PivacCrawler()
    stores = crawler.get_all_products(datetime.date.today())
    print(stores[0])
    print(stores[0].items[0])
