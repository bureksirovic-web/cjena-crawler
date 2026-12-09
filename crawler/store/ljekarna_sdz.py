import datetime
import logging
import re
from urllib.parse import urljoin

from bs4 import BeautifulSoup

from crawler.store.models import Product, Store

from .base import BaseCrawler, CrawlerBlocked

logger = logging.getLogger(__name__)


class LjekarnaSdzCrawler(BaseCrawler):
    """
    Crawler for Ljekarna Splitsko-dalmatinske županije (SDŽ county pharmacy
    institution) prices.

    SDŽ publishes daily price lists as CSV downloads on
    https://www.ljekarnasdz.hr/cjenik, one file per store per day plus a
    services file for some stores. NN 101/2026 requires pharmacies to
    publish daily price lists of non-prescription goods; the site is a
    static DNN document list that serves the published files directly, so
    no product pages are scraped. The institution runs 41-42 outlets
    (pharmacies plus a few medicine depots); prescription (Rx) drugs are
    excluded from the lists, so the files carry OTC, cosmetics and
    supplements only.

    The index page lists the files by export date in date folders
    (``<div class="o-title">08.12.2026</div>``); the wanted date is matched
    against the date embedded in the file name, not the folder. Two file
    name shapes exist:

    * current (since 2026-12-01)::

          71474870971_LJEKARNA-BACVICE_KRALJA-ZVONIMIRA-2-21000-SPLIT_002_ROBA_001_20261208_0951.CSV

      OIB, store-name slug, address slug, store number, file type
      (ROBA/USLUGA), export counter, date, time.
    * older (2026-11-17 to 2026-11-28)::

          BILJNI-PREPARATI_ZAGREBACKA-13_007_001_20261117T080005.CSV

      no OIB and no file-type segment; the date is a ``YYYYMMDDTHHMMSS``
      stamp. Every older file is a goods file (the chain published no
      services files in that shape).

    The same file can be linked twice — once flat (no date folder) and once
    inside its date folder — with an identical name, so links are deduped by
    file name before the date filter.

    Only the goods files are read. The services files (``_USLUGA_``)
    publish a different, four-column shape without a product code
    ("TERENSKI RAD", "TESTIRANJE ..."); like Prima Pharme, Pevex, Mueller
    and Ljekarne Srce, the chain's services lists are not product lists and
    are skipped.

    The CSV is UTF-8 (no BOM), CRLF, ";" delimiter, dot decimal prices. Two
    column shapes exist:

    * current::

          naziv;sifra;marka;neto_kolicina;jedinica_mjere;maloprodajna_cijena;
          poseban_oblik_prodaje;cijena_za_jedinicu_mjere;barkod;ean_barkod;bazna_cijena

      "bazna_cijena" is the NN 132/2026 base (anchor) price; the header
      states no reference date, so ANCHOR_PRICE_DATE stays None.
      "poseban_oblik_prodaje" is the NN 101/2026 sale flag (DA/NE shape);
      the column exists but the chain publishes it empty so far. No
      availability column is published.
    * older::

          sifra;naziv;vrsta;maloprodajna_cijena;jedinica_mjere;
          cijena_za_jedinicu_mjere;sidrena_cijena;sidrena_cijena_datum;
          barkod;dostupnost

      "sidrena_cijena" is the anchor price and "sidrena_cijena_datum" its
      reference date; "dostupnost" (dostupno/nedostupno) is the availability
      flag; "vrsta" is always "proizvod". The two shapes share no anchor,
      availability or brand column, so those fields are mapped from
      whichever column the file actually carries.

    "ean_barkod" (current shape) is the full EAN-13 while "barkod" is often
    a truncated copy of it (missing the leading country digit) or the only
    barcode column a row has; the barcode therefore prefers "ean_barkod"
    and falls back to "barkod" (see :meth:`parse_csv_row`).

    Rows with a price of 0 are not for sale (the chain publishes them
    without a price); they are skipped, the same way Ljekarne Srce skips
    bundled free items. Rows whose retail price is missing or malformed
    are skipped too (Luna FIX finding on PR #211): they are not for sale
    either, and keeping them would emit a product without a valid price.
    A nonblank malformed price is logged before the row is skipped, so a
    corrupted feed surfaces instead of silently publishing an incomplete
    price list.

    The store identity (name, street, number, postcode, city) is not stated
    anywhere else — the index-page links carry no human-readable text — so
    it is reconstructed from the diacritic-free upper-case slugs in the file
    name. The address slug is hyphen-joined and carries no underscore, so
    it is one token and the name is whatever precedes it; a name slug
    containing underscores therefore does not shift the fields. One outlet
    ("Biljni Preparati", Zagrebačka 13) publishes an address slug with no
    postcode or city, so those stay empty for it.
    """

    CHAIN = "sdz"
    BASE_URL = "https://www.ljekarnasdz.hr"
    INDEX_URL = f"{BASE_URL}/cjenik"

    # Polite to the retailer: at least two seconds between requests.
    REQUEST_DELAY = 2.0

    # Current file name is "OIB_name_address_NNN_ROBA|USLUGA_001_YYYYMMDD_HHMM.CSV";
    # the date selects the daily file for a store and the middle segment is
    # the file type. The address slug is hyphen-joined and carries no
    # underscore, so it is exactly one token; the name is everything between
    # the OIB and it, so a name slug containing underscores does not shift
    # the fields (Luna FIX finding on PR #211).
    FILE_NAME_CURRENT = re.compile(
        r"^(?P<oib>\d{11})_(?P<name>.+)_(?P<address>[^_]+)_"
        r"(?P<number>\d{3})_(?P<type>ROBA|USLUGA)_\d{3}_"
        r"(?P<date>[0-9]{8})_[0-9]{4}\.CSV$",
        re.IGNORECASE,
    )
    # Older file name is "name_address_NNN_001_YYYYMMDDTHHMMSS.CSV" (no OIB,
    # no file-type segment); every such file is a goods file. The same
    # single-token address rule as the current shape applies.
    FILE_NAME_OLD = re.compile(
        r"^(?P<name>.+)_(?P<address>[^_]+)_"
        r"(?P<number>\d{3})_\d{3}_(?P<date>[0-9]{8})T[0-9]{6}\.CSV$",
        re.IGNORECASE,
    )
    # The address slug carries the postcode, e.g. "...-2-21000-SPLIT"; the
    # page itself does not state it.
    ZIPCODE_PATTERN = re.compile(r"\d{5}")
    # A house number is digits optionally followed by a letter ("2A", "34H",
    # "13"), or digits, a hyphen and a letter ("31-A", "223-B") when the
    # chain split it across two slug tokens.
    HOUSE_NUMBER = re.compile(r"\d+[A-Za-z]?")
    HOUSE_NUMBER_LETTER = re.compile(r"[A-Za-z]")

    PRICE_MAP = {
        "price": ("maloprodajna_cijena", False),
        "unit_price": ("cijena_za_jedinicu_mjere", False),
        # The anchor price is "bazna_cijena" in the current shape and
        # "sidrena_cijena" in the older one; the maps read the first column
        # the file carries, and a file has exactly one of the two.
        "anchor_price": (["bazna_cijena", "sidrena_cijena"], False),
    }

    FIELD_MAP = {
        "product": ("naziv", True),
        "product_id": ("sifra", True),
        "brand": ("marka", False),
        "quantity": ("neto_kolicina", False),
        "unit": ("jedinica_mjere", False),
        # Merged with "ean_barkod" in parse_csv_row before the base reads it.
        "barcode": ("barkod", False),
        "category": ("", False),  # not published
        # Only the older shape states an anchor reference date; the current
        # shape's bazna_cijena header carries none.
        "anchor_price_date": ("sidrena_cijena_datum", False),
    }

    # "poseban_oblik_prodaje" is the NN 101/2026 sale flag (DA/NE); it
    # feeds the fake-sale check (#507). The chain publishes no availability
    # column in the current shape, so #509 reads it from the older shape's
    # "dostupnost" only; both flag columns are optional so a change there
    # does not abandon files.
    BOOL_MAP = {
        "on_special": ("poseban_oblik_prodaje", False),
        "available": ("dostupnost", False),
    }

    # The four columns every shape carries. Losing one is a breaking format
    # change: the file is abandoned and an error is logged.
    REQUIRED_COLUMNS = [
        "naziv",
        "sifra",
        "maloprodajna_cijena",
        "barkod",
    ]

    # Columns one shape carries and the other does not, plus the unit-price
    # columns a chain may drop; a warning beats abandoning the file.
    OPTIONAL_COLUMNS = [
        "marka",
        "neto_kolicina",
        "jedinica_mjere",
        "cijena_za_jedinicu_mjere",
        "poseban_oblik_prodaje",
        "ean_barkod",
        "bazna_cijena",
        "sidrena_cijena",
        "sidrena_cijena_datum",
        "dostupnost",
    ]

    def get_index(self, date: datetime.date) -> list[tuple[str, Store]]:
        """
        Return (download URL, store) pairs for the date's goods files.

        The store metadata (name, address, postcode) is reconstructed from
        the file name: the index-page links carry no human-readable text,
        only the file name. The store number is the store ID.

        Raises:
            ValueError: If no goods file for the date is linked.
        """
        day = f"{date:%Y%m%d}"
        content = self.fetch_text(self.INDEX_URL)
        soup = BeautifulSoup(content, "html.parser")

        entries: list[tuple[str, Store]] = []
        seen: set[str] = set()
        available: set[str] = set()

        for link in soup.select("a[href]"):
            href = str(link["href"])
            if not href.upper().endswith(".CSV"):
                continue

            url = urljoin(self.BASE_URL, href)
            file_name = url.rsplit("/", 1)[-1]
            if file_name in seen:
                # The same file is linked both flat and inside its date
                # folder; the name (with its export timestamp) identifies it.
                continue
            seen.add(file_name)

            parsed = self._parse_file_name(file_name)
            if parsed is None:
                logger.warning(f"Skipping {file_name}: unrecognized file name")
                continue

            store_number, file_type, file_day, name, address = parsed
            available.add(file_day)
            if file_type == "USLUGA":
                # The services file is not a product list.
                continue
            if file_day != day:
                continue

            store = self._store_from_file_name(name, address, store_number)
            entries.append((url, store))

        if not entries:
            raise ValueError(
                f"No price list found for {date} "
                f"(available: {sorted(available, reverse=True)})"
            )

        logger.info(f"Found {len(entries)} SDŽ price list(s) for {date}")
        return entries

    @staticmethod
    def _parse_file_name(file_name: str) -> tuple[str, str, str, str, str] | None:
        """
        Split a price-list file name into its identity parts.

        Args:
            file_name: The base name of the file, e.g.
                "71474870971_LJEKARNA-BACVICE_KRALJA-ZVONIMIRA-2-21000-SPLIT_
                002_ROBA_001_20261208_0951.CSV".

        Returns:
            (store number, file type, date, name slug, address slug), or
            None when the name matches neither known shape. The file type is
            "" for the older shape, which carries no type segment. A name
            that does not carry the full structure of either shape (missing
            OIB, name or address token) matches neither and is skipped.
        """
        match = LjekarnaSdzCrawler.FILE_NAME_CURRENT.match(file_name)
        if match is not None:
            # Current shape: OIB, name, address, then the tail. The name is
            # everything between the OIB and the address token, taken from
            # the match rather than at fixed underscore positions, so a name
            # slug containing underscores does not shift the fields (Luna FIX
            # finding on PR #211).
            return (
                match["number"],
                match["type"],
                match["date"],
                match["name"],
                match["address"],
            )

        match = LjekarnaSdzCrawler.FILE_NAME_OLD.match(file_name)
        if match is not None:
            # Older shape: name, address, then the tail; no file type.
            return (
                match["number"],
                "",
                match["date"],
                match["name"],
                match["address"],
            )

        return None

    def _store_from_file_name(
        self, name: str, address: str, store_number: str
    ) -> Store:
        """
        Build the store from the file-name slugs.

        The slugs are upper-case and diacritic-free, and spaces are
        hyphens; they are title-cased back into a readable name and address.
        The address slug is "street, number, postcode, city" hyphen-joined;
        the postcode is the only five-digit token, the city follows it and
        the house number is the trailing digit(s) of the street part.

        Args:
            name: The store-name slug, e.g. "LJEKARNA-BACVICE".
            address: The address slug, e.g. "KRALJA-ZVONIMIRA-2-21000-SPLIT".
            store_number: The store number, used as the store ID.

        Returns:
            Store without products.
        """
        street, number, zipcode, city = self._parse_address(address)
        return Store(
            chain=self.CHAIN,
            store_id=store_number,
            name=name.replace("-", " ").title(),
            store_type="pharmacy",
            city=city,
            street_address=" ".join(part for part in (street, number) if part),
            zipcode=zipcode,
        )

    def _parse_address(self, address: str) -> tuple[str, str, str, str]:
        """
        Split an address slug into street, house number, postcode and city.

        Args:
            address: The hyphen-joined address slug, e.g.
                "KRALJA-ZVONIMIRA-2-21000-SPLIT" or, for the one outlet with
                no postcode, "ZAGREBACKA-13".

        Returns:
            (street, house number, postcode, city); street and city are
            title-cased, the postcode and number are kept as published.
            Any part the slug does not carry is "".
        """
        tokens = address.split("-")

        zipcode = ""
        city = ""
        street_parts = tokens
        for i, token in enumerate(tokens):
            if self.ZIPCODE_PATTERN.fullmatch(token):
                zipcode = token
                city = " ".join(tokens[i + 1 :]).title()
                street_parts = tokens[:i]
                break

        number = ""
        if street_parts:
            last = street_parts[-1]
            if self.HOUSE_NUMBER.fullmatch(last):
                number = last
                street_parts = street_parts[:-1]
            elif (
                len(street_parts) >= 2
                and self.HOUSE_NUMBER.fullmatch(street_parts[-2])
                and self.HOUSE_NUMBER_LETTER.fullmatch(last)
            ):
                # The chain split "31-A" into two tokens; rejoin it.
                number = f"{street_parts[-2]}-{last}"
                street_parts = street_parts[:-2]

        street = " ".join(street_parts).title()
        return street, number, zipcode, city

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
            logger.info(f"No SDŽ price list for {date}: {e}")
            return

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
            logger.info(f"SDŽ {store.name}: {len(store.items)} products")
            yield store

    def get_all_products(self, date: datetime.date) -> list[Store]:
        """All stores for the date, for tests and __main__ blocks."""
        return list(self.iter_stores(date))

    def keep_row(self, row: dict[str, str]) -> bool:
        # Rows the chain publishes without a price (0.00) are not for
        # sale; skipping them keeps them out of the per-row error log.
        # A missing, blank or malformed price parses as None, which is
        # not 0, so it is rejected here too: a row without a valid
        # retail price must not be emitted (Luna FIX finding on PR #211).
        # A nonblank price that parses as None is malformed data, not an
        # unpublished price: it is logged with the row identity before
        # being skipped, so a corrupted feed surfaces instead of silently
        # publishing an incomplete price list (Luna FIX finding on PR
        # #211). Blank prices and 0 prices stay silent skips.
        raw = (row.get("maloprodajna_cijena") or "").strip()
        price = self.parse_price(row.get("maloprodajna_cijena"), required=False)
        if price is None:
            if raw:
                logger.warning(
                    f"Skipping {row.get('sifra', '?')} {row.get('naziv', '?')!r}: "
                    f"malformed price {raw!r}"
                )
            return False
        return price != 0

    def parse_csv_row(self, row: dict) -> Product:
        # The current shape publishes "ean_barkod" as the full EAN-13 and
        # "barkod" as a possibly-truncated copy of it (missing the leading
        # country digit) or as the only barcode column a row has. The base
        # maps read the first column the file carries, not the first
        # non-empty one, so the two are collapsed into "barkod" here: prefer
        # "ean_barkod", fall back to "barkod". The older shape carries only
        # "barkod", which then passes through unchanged.
        row = dict(row)
        ean = (row.get("ean_barkod") or "").strip()
        barkod = (row.get("barkod") or "").strip()
        row["barkod"] = ean or barkod
        return super().parse_csv_row(row)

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
    crawler = LjekarnaSdzCrawler()
    stores = crawler.get_all_products(datetime.date.today())
    # The date may have no published lists, and a store may publish an
    # empty list; indexing into either would crash the run (Luna FIX
    # finding on PR #211).
    if stores:
        print(stores[0])
        if stores[0].items:
            print(stores[0].items[0])
    else:
        print(f"No price lists published for {datetime.date.today()}")
