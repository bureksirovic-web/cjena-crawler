import datetime
import logging
import re
from typing import Generator
from urllib.parse import urljoin, urlparse

from bs4 import BeautifulSoup

from crawler.store.models import Product, Store

from .base import BaseCrawler, CrawlerBlocked

logger = logging.getLogger(__name__)


class LjzzCrawler(BaseCrawler):
    """
    Crawler for Ljekarne Zagrebačke županije (Zagreb county pharmacy chain)
    prices (issue #430).

    The chain publishes one price list per pharmacy on the public
    price-list page https://shop.ljekarne-zz.hr/ljzz-cjenici/ (NN 132/2026).
    The page carries a rolling archive of dated files per branch; only the
    published files are read, product pages are never scraped. The
    retailer is "Ljekarne Zagrebačke županije", OIB 71623616932 (the prefix
    of the current file names).

    Two file schemas are published, and both are parsed:

    * The CURRENT "ROBA" schema (measured 2026-12-11 on the 2026-12-02 and
      later files): naziv, sifra, marka, neto_kolicina, jedinica_mjere,
      maloprodajna_cijena, poseban_oblik_prodaje,
      cijena_za_jedinicu_mjere, barkod, ean_barkod, bazna_cijena — the NN
      schema shared with Ljekarna Čakovec and twelve Istarske branches.
      "bazna_cijena" is the NN 132/2026 base (anchor) price; the header
      states no reference date, so ANCHOR_PRICE_DATE stays None.
      "poseban_oblik_prodaje" is the NN 101/2026 sale flag, published
      empty on every measured row, so the sale-price branch is armed but
      dormant. No availability column is published.
    * The OLD schema (files up to 2026-12-01, e.g. the ticket's sample):
      sifra, naziv, vrsta, maloprodajna_cijena, jedinica_mjere,
      cijena_za_jedinicu_mjere, sidrena_cijena, sidrena_cijena_datum,
      barkod, dostupnost. "sidrena_cijena" is the same anchor price under
      the NN name, with its reference date published per row
      ("sidrena_cijena_datum"); "dostupnost" is the NN 101/2026
      availability flag (published "nedostupno" on every measured row);
      "vrsta" is published "proizvod" on every row.

    The presence-based column specs pick the anchor column per file
    (bazna_cijena or sidrena_cijena), so one set of maps covers both
    schemas; a file with neither fails the column check.

    Barcode: "ean_barkod" is the full EAN when published and "barkod" is
    sometimes a shortened in-store code (measured 2026-12-11 on the P01
    ROBA file: of the rows carrying both, 11 disagree and the ean is the
    valid EAN-13 while the barkod is not; 97 further rows carry a valid
    EAN in barkod alone). The row parser prefers ean_barkod when it
    carries a value and falls back to barkod, the Istarske rule. Rows
    with no barcode get the synthesized ljzz:<sifra> code (base
    contract), and USE_CHAIN_ID_FOR_INVALID_GTIN is on: a barkod that is
    not a valid GTIN is replaced by the chain product ID, the same
    treatment Farmacia and Ljekarne SMZ get (#416).

    File names carry the publication date in two shapes, both anchored to
    the end of the file name: the old "..._YYYYMMDDTHHMMSS.CSV" and the
    current "..._YYYYMMDD_HHMM.CSV". A date anywhere else in the URL is
    not the file's publication date. The requested date selects the file
    published on it; when several timestamps exist for one date, the
    latest wins. A branch with no file on the requested date is skipped
    (logged); when no branch published on the date, the index raises
    ValueError and the crawl is a normal empty gap — not blocked, and
    not a format break: the daily completeness gate reports the empty
    crawl (0 stores) as incomplete, so a gap day is surfaced there
    instead of being papered over by fetching another day's list.

    Branch identity comes from the file names, not the page layout and
    not the census count: every fixed-pharmacy file carries a stable
    "P<nn>-PODRUZNICA-<town>" branch code (P01 to P23, P17 absent as of
    2026-12-11). The store ID is the code's numeric form ("001" to
    "023"), the branch number the chain's own file names carry in the
    segment after the address — the binding decision for #430 is to use
    these stable published identifiers; the census count (22) alone
    cannot establish branch identity: the census holds the Zagreb
    headquarters (no published branch) and a "Zagrebačka 9" address that
    matches no published file, while the published set holds P23 Križ
    which the census rows do not cover. Published branches must be
    reconciled against census addresses individually.

    The non-pharmacy locations on the page are excluded from fixed-
    pharmacy coverage by the Pxx requirement: the central warehouse
    (CENTRALNO-SKLADISTE, number 033), the mobile pharmacy
    (MOBILNA-LJEKARNA-1, number 060) and Bioteka Zaprešić (number 101)
    carry no branch code. The "_USLUGA_" files are the services lists
    (measured 2026-12-11: a four-column list without sifra), not product
    lists, and are skipped, the Istarske convention. Same-town branches
    are kept distinct by their branch codes (three files in Velika
    Gorica, two in Samobor).

    Rows with a price of 0 or a missing/malformed price are rejected in
    keep_row (logged), so no product is ever emitted without a valid
    price (Luna findings, PR #213, the Čakovec rule). A branch whose
    file cannot be downloaded or parsed marks the chain incomplete
    (blocked flag + CrawlerBlocked); the stores yielded before it are
    kept.

    Politeness: robots.txt (verified 2026-12-11) disallows only
    wp-content/uploads/*, wp-admin/* and the add-to-cart query; the
    crawler requests only /ljzz-cjenici/ and /cjenici/*.CSV, all
    allowed. REQUEST_DELAY is 1.0 s between requests (ticket: >= 1
    s/request). The default httpx User-Agent is served HTTP 200 on both
    the index and the files (verified 2026-12-11), so no browser UA is
    needed.
    """

    CHAIN = "ljzz"
    BASE_URL = "https://shop.ljekarne-zz.hr"
    INDEX_URL = f"{BASE_URL}/ljzz-cjenici/"

    # Polite to the retailer: at least one second between requests.
    REQUEST_DELAY = 1.0

    # Pharmacy-internal identifiers in the barcode column are not GTINs;
    # export the chain product ID when there is no valid EAN (#416).
    USE_CHAIN_ID_FOR_INVALID_GTIN = True

    # The stable branch code in a file name, e.g. "P01-PODRUZNICA-..." or
    # "71623616932_P01-PODRUZNICA-...". The code is the branch identity;
    # the town slug after it is metadata only.
    BRANCH_CODE_PATTERN = re.compile(
        r"P(\d{2})-PODRUZNICA-[A-Z-]+_", re.IGNORECASE
    )

    # The services lists carry "_USLUGA_" in the file name (measured
    # 2026-12-11 on P03, P07, P19, P20).
    USLUGA_MARKER = "_USLUGA_"

    # The publication date in a file name, in the two published shapes,
    # both anchored to the end of the name: the old
    # "..._YYYYMMDDTHHMMSS.CSV" and the current
    # "..._YYYYMMDD_HHMM.CSV". A date anywhere else in the URL — a path
    # segment, a query, another file — is not the file's publication date
    # (the Farmacia rule, PR #216).
    OLD_DATE_PATTERN = re.compile(r"_(\d{8})T\d{6}\.csv$", re.IGNORECASE)
    NEW_DATE_PATTERN = re.compile(r"_(\d{8})_\d{4}\.csv$", re.IGNORECASE)

    PRICE_MAP = {
        "price": ("maloprodajna_cijena", False),
        "unit_price": ("cijena_za_jedinicu_mjere", False),
        # The anchor column is bazna_cijena on the current files and
        # sidrena_cijena on the old ones; presence picks the published one.
        "anchor_price": (["bazna_cijena", "sidrena_cijena"], False),
    }

    FIELD_MAP = {
        "product": ("naziv", True),
        "product_id": ("sifra", True),
        "brand": ("marka", False),
        "quantity": ("neto_kolicina", False),
        "unit": ("jedinica_mjere", False),
        # The ean_barkod preference is applied in parse_csv_row (see the
        # class docstring).
        "barcode": ("barkod", False),
        "category": ("", False),  # not published
        # The old schema states the anchor reference date per row; the
        # current schema states none (its header carries no date column).
        "anchor_price_date": ("sidrena_cijena_datum", False),
    }

    BOOL_MAP = {
        # NN 101/2026 availability: published only by the old schema
        # files (dostupno/nedostupno); absent from the current ones, so
        # None there, which must not be read as "unavailable".
        "available": ("dostupnost", False),
        # NN 101/2026 sale flag; published empty on every measured row.
        "on_special": ("poseban_oblik_prodaje", False),
    }

    REQUIRED_COLUMNS = [
        "naziv",
        "sifra",
        "maloprodajna_cijena",
        # At least one anchor column: bazna_cijena (current files) or
        # sidrena_cijena (old files).
        ["bazna_cijena", "sidrena_cijena"],
        "barkod",
    ]

    # Not required by NN 101/2026 on every branch, so a missing one is a
    # warning, not an abandoned file: the old schema lacks the NN
    # schema's marka/neto_kolicina/poseban_oblik_prodaje/ean_barkod/
    # bazna_cijena, and the current schema lacks the old columns.
    OPTIONAL_COLUMNS = [
        "marka",
        "neto_kolicina",
        "jedinica_mjere",
        "cijena_za_jedinicu_mjere",
        "poseban_oblik_prodaje",
        "ean_barkod",
        "vrsta",
        "sidrena_cijena",
        "sidrena_cijena_datum",
        "dostupnost",
    ]

    # No column states the date of the anchor price in the current schema,
    # and the old schema states it per row, so no chain-wide default is
    # set (the Farmacia convention).
    ANCHOR_PRICE_DATE = None

    # Proper Croatian spellings of the place-name and street tokens the
    # file names publish as ASCII. Measured 2026-12-11 across the whole
    # index; a token outside this table is title-cased as a best-effort
    # fallback, never left as the raw slug.
    TOKEN_SPELLINGS = {
        # towns and settlements
        "BREGANA": "Bregana",
        "BRACE": "Braće",
        "BUSEVEC": "Buševec",
        "DONJA": "Donja",
        "DONJOZELINSKA": "Donjozelinska",
        "GAJA": "Gaja",
        "GORICA": "Gorica",
        "GORICKA": "Gorička",
        "GUPCA": "Gupca",
        "HRVATSKE": "Hrvatske",
        "IVAN": "Ivan",
        "IVANIC": "Ivanić",
        "JASTREBARSKO": "Jastrebarsko",
        "KARLOVACKA": "Karlovačka",
        "KLOSTAR": "Kloštar",
        "KRASIC": "Krašić",
        "KRIZ": "Križ",
        "KRALJA": "Kralja",
        "KRESIMIRA": "Krešimira",
        "KUPLJENOVO": "Kupljenovo",
        "LJUBE": "Ljube",
        "LJUDEVITA": "Ljudevita",
        "LOMNICA": "Lomnica",
        "MARIJA": "Marija",
        "MATICE": "Matice",
        "MATIJE": "Matije",
        "MRACLIN": "Mraclin",
        "NEDELJA": "Nedelja",
        "PETRA": "Petra",
        "PISAROVINA": "Pisarovina",
        "POKUPSKO": "Pokupsko",
        "RADIC": "Radića",
        "RIBNJAK": "Ribnjak",
        "RUDE": "Rude",
        "SAMOBOR": "Samobor",
        "SAMOBORSKA": "Samoborska",
        "SELJACKE": "Seljačke",
        "SLOGE": "Sloge",
        "SKOLSKA": "Školska",
        "STRMEC": "Strmec",
        "SVETA": "Sveta",
        "SVETI": "Sveti",
        "TOMICEKA": "Tomićeka",
        "TOMISLAVA": "Tomislava",
        "TRG": "Trg",
        "ULICA": "Ulica",
        "VELIKA": "Velika",
        "ZAGREBACKA": "Zagrebačka",
        "ZDENEKA": "Zdenka",
        "ZELINA": "Zelina",
        "ZVONIMIRA": "Zvonimira",
        # kept as published (roman numeral, no diacritics to restore)
        "IV": "IV",
    }

    def get_index(self, date: datetime.date) -> list[tuple[str, Store, datetime.date]]:
        """
        Download the index page and return the (URL, store, published date)
        triples selected for the date.

        Raises:
            ValueError: If no fixed-pharmacy price list is listed, or none
                was published on the date.
        """
        content = self.fetch_text(self.INDEX_URL, encodings=["utf-8"])
        return self.get_index_page(content, date)

    def get_index_page(
        self, html: str, date: datetime.date
    ) -> list[tuple[str, Store, datetime.date]]:
        """
        Return (download URL, store, published date) triples for every
        fixed-pharmacy branch that published on the date.

        Store identity is the stable branch number in the file name (the
        binding decision for #430), not the page layout and not the
        census count. Only links resolving to EXACTLY shop.ljekarne-zz.hr
        over HTTPS are accepted (the Čakovec rule); everything else is
        skipped. The services lists ("_USLUGA_") and the non-pharmacy
        locations (warehouse, mobile pharmacy, Bioteka — no Pxx code) are
        skipped. Per branch, the file published on the requested date is
        selected; the latest timestamp wins when several exist for the
        date.

        Raises:
            ValueError: If no fixed-pharmacy file on the page was
                published on the date (an empty day, or a page whose
                links are no longer recognized).
        """
        soup = BeautifulSoup(html, "html.parser")

        # The chain publishes a town name per branch in its tab labels
        # ("p04 - Mraclin"); the labels are the published names and are
        # used for the store names. Map pane id -> label text.
        pane_labels: dict[str, str] = {}
        for btn in soup.select("button[aria-controls]"):
            pane_labels[str(btn["aria-controls"])] = btn.get_text(strip=True)

        # branch code -> list of (timestamp, published date, URL, file name,
        # published town label)
        per_branch: dict[
            str, list[tuple[int, datetime.date, str, str, str]]
        ] = {}

        for panel in soup.select('[role="tabpanel"]'):
            panel_id = panel.get("id") or ""
            label = pane_labels.get(panel_id, "")
            # The town half of a "pNN - Town" label; empty when the label
            # carries no town (e.g. "bioteka").
            town = label.split(" - ", 1)[1].strip() if " - " in label else ""
            for link in panel.select("a[href]"):
                href = str(link["href"])
                resolved = urljoin(self.INDEX_URL, href)
                parsed = urlparse(resolved)
                host = (parsed.hostname or "").lower()
                domain = urlparse(self.BASE_URL).hostname or ""
                if parsed.scheme != "https" or host != domain:
                    logger.debug(
                        f"Skipping index link not on https://{domain} exactly: {href}"
                    )
                    continue

                file_name = parsed.path.rsplit("/", 1)[-1]
                if self.USLUGA_MARKER.lower() in file_name.lower():
                    # A services list, not a product list.
                    logger.debug(f"Skipping services list: {file_name}")
                    continue

                m = self.BRANCH_CODE_PATTERN.search(file_name)
                if m is None:
                    # Not a fixed-pharmacy branch (warehouse, mobile
                    # pharmacy, Bioteka): excluded from coverage.
                    logger.debug(f"Skipping non-pharmacy file: {file_name}")
                    continue

                published = self._published_date(file_name)
                if published is None:
                    logger.warning(
                        f"Ignoring {file_name!r}: no recognized publication date"
                    )
                    continue

                code = m.group(1)
                timestamp = self._timestamp(file_name)
                per_branch.setdefault(code, []).append(
                    (timestamp, published, resolved, file_name, town)
                )

        entries: list[tuple[str, Store, datetime.date]] = []
        missing: list[str] = []
        for code in sorted(per_branch):
            files = per_branch[code]
            on_date = [f for f in files if f[1] == date]
            if not on_date:
                # The branch did not publish on the requested date; a
                # partial day is crawled with what exists, and the daily
                # completeness gate reports the shortfall.
                missing.append(code)
                continue
            # Several timestamps can exist for one date; the latest wins.
            _, published, url, file_name, town = max(on_date, key=lambda f: f[0])
            entries.append(
                (url, self._store_from_file_name(code, file_name, town), published)
            )

        if missing:
            logger.warning(
                f"Branch(es) {', '.join(missing)} published no list on "
                f"{date:%Y-%m-%d}; skipped"
            )

        if not entries:
            raise ValueError(
                f"No {self.CHAIN} price list for {date:%Y-%m-%d}"
            )

        logger.info(f"Found {len(entries)} Ljekarne Zagrebačke županije price list(s)")
        return entries

    def _published_date(self, file_name: str) -> datetime.date | None:
        """The publication date in a file name's date position, or None."""
        m = self.OLD_DATE_PATTERN.search(file_name) or self.NEW_DATE_PATTERN.search(
            file_name
        )
        if m is None:
            return None
        try:
            return datetime.date(
                int(m.group(1)[:4]), int(m.group(1)[4:6]), int(m.group(1)[6:8])
            )
        except ValueError:
            # The matched digits must also be a real calendar date (the
            # Farmacia rule): an unrelated digit run cannot select a file.
            logger.warning(
                f"Ignoring non-date {m.group(1)!r} in file name {file_name!r}"
            )
            return None

    def _timestamp(self, file_name: str) -> int:
        """A comparable timestamp for a file name's date position.

        The old shape carries seconds, the current one does not; both are
        normalized to 14 digits (YYYYMMDDHHMMSS) so the latest publication
        wins across shapes. The matched suffix is "_<date><time>.csv"; the
        ".csv" is the last four characters.
        """
        m = self.OLD_DATE_PATTERN.search(file_name)
        if m is not None:
            return int(m.group(0)[1:-4].replace("T", ""))
        m = self.NEW_DATE_PATTERN.search(file_name)
        assert m is not None  # callers check _published_date first
        digits = m.group(0)[1:-4]  # "YYYYMMDD_HHMM"
        return int(digits.replace("_", "") + "00")

    def _store_from_file_name(self, code: str, file_name: str, town: str = "") -> Store:
        """
        Build the store for a branch code from the published file name.

        The store ID is the branch code as published ("P01"), the stable
        identifier the chain's file names carry (the binding decision for
        #430: the stable published identifier). The store NAME uses the
        town the chain publishes in its tab label
        ("p04 - Mraclin"), which differs from the address city for some
        branches (Mraclin, Strmec, Zelina); with no label town the name
        falls back to the address city. The address is parsed from the
        file name's address segment, the segment right after the
        branch-code segment, shaped "<street>-<number>-<zipcode>-<city>";
        the tokens are restored to their proper Croatian spellings from
        TOKEN_SPELLINGS. A file name whose address segment does not parse
        yields an empty address (the address and the coordinate are never
        invented, issue #93).
        """
        city = ""
        street_address = ""
        zipcode = ""

        parts = file_name.split("_")
        # The address segment is the one right after the branch-code
        # segment (which itself starts with the branch code, optionally
        # preceded by the chain's OIB prefix segment).
        for i, part in enumerate(parts):
            if self.BRANCH_CODE_PATTERN.search(part + "_"):
                if i + 1 < len(parts):
                    address = self._parse_address(parts[i + 1])
                    if address is None:
                        logger.warning(
                            f"Branch {code}: unparsable address segment "
                            f"{parts[i + 1]!r} in {file_name!r}"
                        )
                    else:
                        street_address, zipcode, city = address
                break

        name_town = town or city
        return Store(
            chain=self.CHAIN,
            store_id=f"P{int(code):02d}",
            name=f"Ljekarna {name_town}" if name_town else f"Ljekarna {code}",
            store_type="pharmacy",
            city=city,
            street_address=street_address,
            zipcode=zipcode,
        )

    def _parse_address(self, segment: str) -> tuple[str, str, str] | None:
        """
        Parse one file-name address segment into (street, zipcode, city).

        The segment is "<street tokens>-<number>-<5-digit zipcode>-<city
        tokens>". The house number is the last numeric token before the
        zipcode; a single-letter token between the number and the zipcode
        ("...-18-A-...") is folded into the number ("18/a", the shape the
        census records). Tokens outside TOKEN_SPELLINGS are title-cased.
        Returns None when no 5-digit zipcode token is present.
        """
        tokens = segment.split("-")
        zip_idx = next(
            (i for i, t in enumerate(tokens) if re.fullmatch(r"\d{5}", t)), None
        )
        if zip_idx is None or zip_idx == 0 or zip_idx == len(tokens) - 1:
            return None
        zipcode = tokens[zip_idx]

        def spell(tok: str) -> str:
            return self.TOKEN_SPELLINGS.get(tok.upper(), tok.capitalize())

        city = " ".join(spell(t) for t in tokens[zip_idx + 1 :])

        before = tokens[:zip_idx]
        number = ""
        street_tokens = before
        if before:
            last = before[-1]
            if (
                re.fullmatch(r"[A-Z]", last, re.IGNORECASE)
                and len(before) >= 2
                and re.fullmatch(r"\d+[A-Z]?", before[-2], re.IGNORECASE)
            ):
                # "...-18-A-<zip>": the letter belongs to the number.
                number = f"{before[-2]}/{last.lower()}"
                street_tokens = before[:-2]
            elif re.fullmatch(r"\d+[A-Z]?", last, re.IGNORECASE):
                number = last
                street_tokens = before[:-1]

        street = " ".join(spell(t) for t in street_tokens)
        street_address = f"{street} {number}".strip() if number else street
        return street_address, zipcode, city

    def iter_stores(self, date: datetime.date) -> Generator[Store, None, None]:
        """
        Yield the chain's stores for the date, each one when it is complete.

        A day the chain published nothing is a normal gap: no stores are
        yielded and the chain is not marked blocked — the daily
        completeness gate reports the empty crawl. A branch whose file
        cannot be downloaded or parsed marks the chain incomplete
        (blocked flag + CrawlerBlocked); the stores yielded before it are
        kept.

        Raises:
            CrawlerBlocked: Upstream is refusing our requests, or a branch
                file failed to download or to parse (chain incomplete).
        """
        # The blocked flag describes the current run: reset it so a second
        # call on the same instance is not refused by the previous run's
        # block (the base refuses requests once blocked).
        self.blocked = False
        try:
            entries = self.get_index(date)
        except CrawlerBlocked:
            # A blocked index is an upstream refusal, not an empty crawl:
            # re-raise so crawl_chain marks the chain incomplete.
            raise
        except ValueError as e:
            # No file on the date is a normal gap, not a format break:
            # logging it and yielding nothing keeps the run clean; the
            # daily completeness gate reports the shortfall (0 stores).
            logger.warning(f"No Ljekarne Zagrebačke županije price list: {e}")
            return

        for url, store, published in entries:
            try:
                # UTF-8 without BOM today; utf-8-sig also reads a BOM if
                # the chain ever adds one.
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

            # NN 132/2026 fixes the CSV delimiter to ";". A file that
            # changed it fails loudly in check_columns rather than parsing
            # as one column. A malformed file is not a per-branch gap (the
            # Čakovec rule): the run is incomplete instead.
            try:
                store.items = self.parse_csv(text, delimiter=";")
            except Exception as e:
                logger.error(f"Failed to parse {url}: {e}", exc_info=True)
                self.blocked = True
                raise CrawlerBlocked(
                    f"{self.CHAIN}: {url} failed to parse; chain incomplete"
                ) from e

            # Per-price provenance (issue #581): the file the prices came
            # from, and its publication date.
            file_name = urlparse(url).path.rsplit("/", 1)[-1]
            for item in store.items:
                item.source_file = file_name
                item.source_url = url
                item.published_date = published

            logger.info(
                f"Ljekarne Zagrebačke županije {store.name}: "
                f"{len(store.items)} products"
            )
            yield store

    def get_all_products(self, date: datetime.date) -> list[Store]:
        """All stores for the date, for tests and __main__ blocks."""
        return list(self.iter_stores(date))

    def keep_row(self, row: dict[str, str]) -> bool:
        # Rows the chain publishes without a price (0) are not for sale;
        # skipping them keeps them out of the per-row error log. A missing
        # or malformed price parses as None and is rejected here too (the
        # Čakovec rule): a None price would otherwise slip past the
        # zero-price check and be emitted without a valid price. The
        # rejection is logged, not silent.
        price = self.parse_price(row.get("maloprodajna_cijena"), required=False)
        if price is None:
            logger.warning(
                f"Row has no valid price, skipping: {row.get('maloprodajna_cijena')!r}"
            )
            return False
        if price <= 0:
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
        # The chain publishes the flag empty on every measured row, so
        # this branch is armed but dormant.
        if on_special and data.get("special_price") is None:
            data["special_price"] = data["price"]

        return data

    def parse_csv_row(self, row: dict) -> Product:
        # The barcode rule needs values, but the base spec list matches on
        # column presence: a row whose ean_barkod column is present but
        # empty would stop at it and never read barkod. Copy the ean value
        # into the barkod slot when it carries one (the Istarske rule; see
        # the class docstring for the measurement behind it).
        # A row with more fields than the header puts the extras under the
        # None key (csv's restkey), which the base lowercasing can't handle;
        # drop them rather than lose the whole row.
        row = {k.lower(): v for k, v in row.items() if k is not None}
        # Quote-stripped first: a value that is only quotes carries no
        # barcode, and the preference must fall through to barkod.
        ean = (row.get("ean_barkod") or "").replace('"', "").replace("'", "").strip()
        if ean:
            row["barkod"] = ean
        return super().parse_csv_row(row)


if __name__ == "__main__":
    logging.basicConfig(level=logging.DEBUG)
    crawler = LjzzCrawler()
    try:
        stores = crawler.get_all_products(datetime.date.today())
    except CrawlerBlocked as e:
        # Every branch download can fail (site down, renamed file); the
        # run is then incomplete.
        print(f"Chain incomplete: {e}")
    else:
        if not stores:
            # A day the chain published nothing is a normal gap.
            print("No products: the chain published no price list for today.")
        else:
            print(stores[0])
            if stores[0].items:
                print(stores[0].items[0])