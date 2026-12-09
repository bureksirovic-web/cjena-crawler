import datetime
import logging
import re
from collections.abc import Iterable
from urllib.parse import parse_qs, urljoin, urlsplit

from bs4 import BeautifulSoup

from crawler.store.models import Store

from .base import BaseCrawler, CrawlerBlocked

logger = logging.getLogger(__name__)


class MandisPharmCrawler(BaseCrawler):
    """
    Crawler for Mandis Pharm Ljekarne (pharmacy chain) prices.

    The chain publishes daily price lists on
    https://mandispharmljekarne.hr/cjenici-poslovnica/, one CSV per
    pharmacy per day plus a services file for some of them. The page
    takes a ?pricelist_date=YYYY-MM-DD parameter (the last 30 days) and
    lists the day's files as sections, one per pharmacy and file kind;
    each download link points at the KNE /api/pricelistfile/ endpoint
    with a checksum query parameter that the endpoint requires (without
    it the API answers 404 "Cjenik nije dostupan"). The checksums are
    only obtainable from the index page, so the page is always fetched
    first; the files themselves are served directly, no product pages
    are scraped.

    The published file names carry the company OIB, a diacritic-free
    branch name, a hyphen-separated address slug with the postcode, the
    branch code, the file kind, an export counter and the publication
    date and time, e.g.
    "07406857929_S-GAJ_SAVSKI-GAJ-IX-PUT-2A-10000-ZAGREB_002_ROBA_001_
    20261208_0800.CSV". The street, city and postcode are parsed from
    that slug; the branch name used for the store is the one the page
    displays (with diacritics), not the slug. The "WEB" entry (branch
    code 090) is the chain's online assortment list and carries no
    address.

    Only the goods files (kind=products, ROBA in the file name) are
    read. The services files (kind=services, USLUGA) publish a
    different four-column shape without a product code ("USLUGA
    DOSTAVE"); like Ljekarne Srce, Prima Pharme, Pevex, Mueller and
    Tisak, the chain's services lists are not product lists and are
    skipped.

    The CSV is UTF-8 without BOM, CRLF, ";" delimiter, dot decimal
    prices. Columns: naziv, sifra, marka, neto_kolicina,
    jedinica_mjere, maloprodajna_cijena, poseban_oblik_prodaje,
    cijena_za_jedinicu_mjere, barkod, ean_barkod, bazna_cijena — the
    same shape Ljekarne Srce publishes. "bazna_cijena" is the NN
    132/2026 base (anchor) price; the header states no reference date,
    so ANCHOR_PRICE_DATE stays None. "poseban_oblik_prodaje" is the NN
    101/2026 sale flag (DA/NE shape); the column exists but the chain
    publishes it empty on every measured row. No availability column
    is published. "ean_barkod" duplicates "barkod" on almost every row
    (measured 2026-12-08: 6 of 8,865 rows of branch 002 carry two
    different values); "barkod" is the primary, "ean_barkod" the
    alternative spelling used if the chain ever drops "barkod".

    Rows with a price of 0 are not for sale (the chain publishes them
    without a price); they are skipped, the same way Ljekarne Srce and
    Prima Pharme skip bundled free items.
    """

    CHAIN = "mandis"
    BASE_URL = "https://mandispharmljekarne.hr"
    INDEX_URL = f"{BASE_URL}/cjenici-poslovnica/"

    # The host a resolved download link must stay on (Luna review
    # finding, PR #214): urljoin accepts absolute or scheme-relative
    # href values, so a malformed index link could otherwise send the
    # crawler's request to another host. Resolved links must be HTTPS
    # on this exact host (no port, no userinfo, no subdomain); a link
    # that fails is skipped and logged, never fetched.
    ALLOWED_HOST = urlsplit(BASE_URL).netloc

    # Polite to the retailer: at least two seconds between requests.
    REQUEST_DELAY = 2.0

    # The index page labels each goods section "Cjenik proizvoda — <name>";
    # the services sections are labelled "Cjenik usluga — <name>".
    PRODUCTS_LABEL_PREFIX = "Cjenik proizvoda — "

    # "07406857929_S-GAJ_SAVSKI-GAJ-IX-PUT-2A-10000-ZAGREB_002_ROBA_001_
    # 20261208_0800.CSV": OIB, branch name, address slug (absent for the
    # WEB entry), branch code, file kind, export counter, date, time.
    # The export counter is any three digits (the chain publishes 001 on
    # every measured file, 2026-12-09 evidence); pinning it to 001
    # literally would silently skip a file published with any other
    # counter (Luna review finding, PR #214). The date is validated
    # independently of the counter in parse_index.
    FILE_PATTERN = re.compile(
        r"^(?P<oib>\d+)_(?P<name>[^_]+)_(?:(?P<addr>.+)_)?"
        r"(?P<code>\d+)_(?P<kind>[^_]+)_(?P<counter>\d{3})_"
        r"(?P<date>\d{8})_(?P<time>\d{4})\.CSV$",
        re.IGNORECASE,
    )

    # The endpoint requires the checksum query parameter: every published
    # download link carries it and without it the API answers 404 "Cjenik
    # nije dostupan" (verified live; measured 2026-12-09: all 39 published
    # links carry a sha256 hex digest). A link whose checksum is missing
    # or malformed would fail its download, so it is rejected before the
    # entry is added (Luna review finding, PR #214).
    CHECKSUM_PATTERN = re.compile(r"[0-9a-f]{64}", re.IGNORECASE)

    # A branch code is digits only — the same format as FILE_PATTERN's
    # code group (e.g. "002"; the WEB entry is "090").
    BRANCH_CODE_PATTERN = re.compile(r"\d+")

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
        # Barkod and EANBarkod carry the same value on almost every
        # measured row; Barkod is the primary, EANBarkod the alternative
        # spelling used if the chain ever drops Barkod.
        "barcode": (["barkod", "ean_barkod"], False),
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
        "marka",
        "maloprodajna_cijena",
        "cijena_za_jedinicu_mjere",
        "bazna_cijena",
    ]

    # Not required by NN 101/2026, so the chain may drop them when it
    # switches; a warning beats abandoning the file. "barkod" is optional
    # here because the barcode column is "barkod" OR its alternative
    # spelling "ean_barkod" (FIELD_MAP tries them in that order);
    # check_columns below enforces that at least one is present, so a
    # file dropping "barkod" keeps its prices instead of being rejected
    # by the column validation (Luna review finding, PR #214).
    OPTIONAL_COLUMNS = [
        "neto_kolicina",
        "jedinica_mjere",
        "poseban_oblik_prodaje",
        "ean_barkod",
        "barkod",
    ]

    # No header states an anchor date; the file publishes none per row.
    ANCHOR_PRICE_DATE = None

    def get_index(self, date: datetime.date) -> list[tuple[str, Store]]:
        """
        Return (download URL, store) pairs for the date's goods files.

        The page only lists files for a date it knows (the last 30
        days); a date without files is a normal gap, reported as a
        ValueError for the caller to log and skip.

        Raises:
            ValueError: If no goods file for the date is linked.
            httpx.HTTPError: If the index page cannot be downloaded.
        """
        url = f"{self.INDEX_URL}?pricelist_date={date.isoformat()}"
        content = self.fetch_text(url)
        return self.parse_index(content, date)

    def parse_index(self, html: str, date: datetime.date) -> list[tuple[str, Store]]:
        """
        Find the day's goods files on the index page and build their stores.

        Each section of the page is one (pharmacy, file kind); the goods
        sections are the ones labelled "Cjenik proizvoda". The store name
        is the label the page displays, the store code is the branch_code
        of the download link, and the address is parsed from the published
        file name in the same section. A link is accepted only when its
        file name matches FILE_PATTERN, the date embedded in it is the
        requested one, the branch code in the file name equals the
        link's branch_code, the link carries the required checksum query
        parameter (a sha256 hex digest; without it the API answers 404),
        and the link's branch_code is a branch code (digits): a stale link
        must not import yesterday's prices as today's, a malformed or
        unrelated file name must not skip the date check, a disagreeing
        code must not assign the prices to the wrong branch, and a link
        without a valid checksum or code must not be fetched at all (Luna
        review findings, PR #214).

        Raises:
            ValueError: If no goods file for the date is linked.
        """
        soup = BeautifulSoup(html, "html.parser")

        entries: list[tuple[str, Store]] = []
        day = date.isoformat()

        for section in soup.select("section.pl-branch-file"):
            # bs4 types attribute values as str | list | None; an
            # aria-label is a plain string on this page.
            label_attr = section.get("aria-label")
            label = label_attr if isinstance(label_attr, str) else ""
            if not label.startswith(self.PRODUCTS_LABEL_PREFIX):
                # The services sections are not product lists.
                continue

            name = label[len(self.PRODUCTS_LABEL_PREFIX) :].strip()
            if not name:
                logger.warning(f"Goods section has no branch name, skipping: {label}")
                continue

            link = section.select_one("a.pl-public-download[href]")
            if link is None:
                # "Za odabrani datum cjenik nije dostavljen." — the branch
                # publishes no goods file for the date.
                logger.debug(f"No download link in section {label}")
                continue

            href = str(link["href"])
            # Resolve the href against the index URL first: urljoin
            # accepts absolute or scheme-relative values, and only the
            # resolved link shows where the request would actually go.
            # Require HTTPS on the chain's host before the link is
            # accepted for fetching; a link that fails is skipped and
            # logged, never fetched (Luna review finding, PR #214).
            resolved = urljoin(self.INDEX_URL, href)
            resolved_parts = urlsplit(resolved)
            if (
                resolved_parts.scheme != "https"
                or resolved_parts.netloc.lower() != self.ALLOWED_HOST
            ):
                logger.warning(
                    f"Skipping {name}: link is not HTTPS on "
                    f"{self.ALLOWED_HOST}: {href!r}"
                )
                continue
            query = parse_qs(urlsplit(href).query)
            file_date = (query.get("date") or [""])[0]
            if file_date != day:
                # A normal gap: the page was not regenerated for the
                # requested date.
                logger.debug(
                    f"Skipping {name}: link date {file_date!r} != requested {day}"
                )
                continue

            branch_code = (query.get("branch_code") or [""])[0]
            kind = (query.get("kind") or [""])[0]
            if kind != "products":
                logger.warning(f"Skipping {name}: link kind {kind!r} != 'products'")
                continue

            # The endpoint requires the checksum query parameter; a link
            # without a valid sha256 checksum answers 404 "Cjenik nije
            # dostupan" and would fail its download. The branch code must
            # be a branch code (digits, the file name's code format). Both
            # are validated before the entry is added (Luna review
            # finding, PR #214).
            checksum = (query.get("checksum") or [""])[0]
            if not self.CHECKSUM_PATTERN.fullmatch(checksum):
                logger.warning(
                    f"Skipping {name}: link checksum {checksum!r} is not "
                    "a sha256 hex digest"
                )
                continue
            if not self.BRANCH_CODE_PATTERN.fullmatch(branch_code):
                logger.warning(
                    f"Skipping {name}: link branch_code {branch_code!r} "
                    "is not a branch code"
                )
                continue

            filename_el = section.select_one(".pl-branch-name")
            filename = filename_el.get_text(strip=True) if filename_el else ""

            # The file name carries the publication date too; a file for
            # another date must not be imported as the requested one. A
            # file name that does not match FILE_PATTERN at all is
            # rejected as well: otherwise the date check is skipped,
            # parse_store falls back to the link's branch code and
            # imports the prices of an unrelated or malformed file
            # (Luna review finding, PR #214).
            m = self.FILE_PATTERN.match(filename) if filename else None
            if m is None:
                logger.warning(
                    f"Skipping {name}: file name does not match the expected "
                    f"pattern: {filename!r}"
                )
                continue
            if m["date"] != day.replace("-", ""):
                logger.warning(
                    f"Skipping {name}: file name date {m['date']} != requested {day}"
                )
                continue
            # The store ID is taken from the file name, while the
            # download link supplies the branch code; if they disagree,
            # prices are assigned to the wrong branch. A file is
            # accepted only when the file name's code equals the
            # link's branch code (Luna review finding, PR #214).
            if m["code"] != branch_code:
                logger.warning(
                    f"Skipping {name}: file name branch code "
                    f"{m['code']!r} != link branch_code {branch_code!r}"
                )
                continue

            store = self.parse_store(name, branch_code, filename)
            if store is None:
                continue
            entries.append((resolved, store))

        if not entries:
            raise ValueError(f"No price list found for {date}")

        logger.info(f"Found {len(entries)} Mandis Pharm price list(s) for {date}")
        return entries

    def parse_store(self, name: str, branch_code: str, filename: str) -> Store | None:
        """
        Build the store from its index-page section.

        The address comes from the published file name's slug; when the
        file name does not carry the expected shape (or no address, as
        for the WEB entry), the store keeps what it has so its prices
        are not lost.

        Returns:
            Store without products, or None when the file name carries no
            usable branch code.
        """
        m = self.FILE_PATTERN.match(filename) if filename else None
        code = branch_code
        addr = ""
        if m is not None:
            code = m["code"] or branch_code
            addr = m["addr"] or ""
        else:
            logger.warning(
                f"File name does not match the expected pattern: {filename!r}"
            )

        street, city, zipcode = self.parse_address(addr)

        store = Store(
            chain=self.CHAIN,
            store_id=code,
            name=name,
            store_type="pharmacy",
            city=city,
            street_address=street,
            zipcode=zipcode,
        )
        logger.debug(
            f"Parsed store: {store.name} ({store.store_id}), "
            f"{store.street_address}, {store.zipcode} {store.city}"
        )
        return store

    @staticmethod
    def parse_address(addr: str) -> tuple[str, str, str]:
        """
        Split a hyphen-separated address slug into street, city, postcode.

        The slug ends with the five-digit postcode and the city name,
        e.g. "SAVSKI-GAJ-IX-PUT-2A-10000-ZAGREB" -> ("SAVSKI GAJ IX PUT
        2A", "ZAGREB", "10000"). A slug without a postcode falls back to
        the last alphabetic part as the city (Ljekarna Zagreb's rule);
        an empty slug (the WEB entry) yields empty parts. Coordinates
        are never invented.

        Returns:
            (street_address, city, zipcode)
        """
        parts = [part for part in addr.split("-") if part]
        if not parts:
            return "", "", ""

        for i, part in enumerate(parts):
            if len(part) == 5 and part.isdigit():
                return " ".join(parts[:i]), " ".join(parts[i + 1 :]), part

        # No postcode: the last alphabetic part is the city, if any.
        if any(character.isalpha() for character in parts[-1]):
            return " ".join(parts[:-1]), parts[-1], ""
        return " ".join(parts), "", ""

    def check_columns(self, available: Iterable[str], fold_case: bool = True) -> None:
        """
        Validate the columns, requiring at least one barcode column.

        The barcode column is "barkod" or its alternative spelling
        "ean_barkod" (FIELD_MAP tries them in that order), so a file
        carrying either parses; a file carrying neither is rejected here
        instead of the column validation abandoning the whole branch when
        the chain drops "barkod" (Luna review finding, PR #214).

        Raises:
            ValueError: If a required column is missing, or if neither
                barcode column is present.
        """
        super().check_columns(available, fold_case)
        present = {name.lower() for name in available if name}
        if not ({"barkod", "ean_barkod"} & present):
            found = ", ".join(name for name in available if name)
            raise ValueError(
                f"Missing required column(s): barkod/ean_barkod. Found: {found}"
            )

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
            logger.info(f"No Mandis Pharm price list for {date}: {e}")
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
            logger.info(f"Mandis Pharm {store.name}: {len(store.items)} products")
            yield store

    def get_all_products(self, date: datetime.date) -> list[Store]:
        """All stores for the date, for tests and __main__ blocks."""
        return list(self.iter_stores(date))

    def keep_row(self, row: dict[str, str]) -> bool:
        # Rows the chain publishes without a price (empty or 0.00) are
        # not for sale; skipping them keeps them out of the per-row error
        # log. keep_row runs outside parse_csv's per-row handler, so a
        # parse error here would abort the whole file: catch it and let
        # the row-level parser handle that row instead (Luna review
        # finding, PR #214).
        try:
            price = self.parse_price(row.get("maloprodajna_cijena"), required=False)
        except Exception:
            return True
        return price is not None and price > 0

    def fix_product_data(self, data: dict) -> dict:
        on_special = data.pop("on_special", None)
        data = super().fix_product_data(data)

        # One price column plus a DA/NE flag: on sale rows the published
        # price is the sale price, and the chain publishes no separate
        # regular price column. Mirroring the price into special_price
        # would present a sale whose special price equals the regular
        # price with no lower regular price to discount from (Luna review
        # finding, PR #214). A special price is stored only when a
        # VALID lower price exists: the sale price must be positive —
        # 0.00 is the chain's "not published" placeholder, the honest-
        # zero pattern base.py applies to the other price fields — and
        # strictly below bazna_cijena, the NN 132/2026 anchor and the
        # only regular-price figure the chain publishes (the jysk rule:
        # a stored special price must be a real discount). A row that
        # fails this keeps the honest neutral state (special_price
        # None): no sale is shown without a discount price; the fake-
        # sale check (#507) reads the flag. The chain publishes the
        # flag empty so far, so this branch is armed but dormant.
        if on_special and data.get("special_price") is None:
            price = data.get("price")
            anchor = data.get("anchor_price")
            if (
                price is not None
                and price > 0
                and anchor is not None
                and anchor > price
            ):
                data["special_price"] = price

        # A unit price of 0.00 is the chain's "no unit price" placeholder
        # (measured 2026-12-09: 2 rows of the 8,865-row branch 002 file);
        # a 0.00 €/unit price is meaningless, so the retail price stands
        # in, the same semantics base.py gives a 0 price.
        if data.get("unit_price") == 0:
            data["unit_price"] = data["price"]

        return data


if __name__ == "__main__":
    logging.basicConfig(level=logging.DEBUG)
    crawler = MandisPharmCrawler()
    today = datetime.date.today()
    stores = crawler.get_all_products(today)
    if not stores:
        # The chain only publishes the last 30 days of price lists, so
        # an empty result for today is a normal gap, not a crash: print
        # an honest message and exit cleanly instead of indexing an
        # empty list (Luna review finding, PR #214).
        print(f"No Mandis Pharm price lists for {today}; nothing to print.")
        raise SystemExit(0)
    print(stores[0])
    # A store whose price file parses to zero products (e.g. every row
    # skipped by keep_row as "not for sale") is a valid result, so the
    # item list can be empty even when the store list is not; printing
    # items[0] unguarded crashed with IndexError (Luna BLOCK finding,
    # PR #214).
    if stores[0].items:
        print(stores[0].items[0])
    else:
        print(f"{stores[0].name}: no products published.")
