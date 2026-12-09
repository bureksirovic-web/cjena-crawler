import datetime
import logging
import re
from typing import Generator
from urllib.parse import urljoin, urlparse

from bs4 import BeautifulSoup

from crawler.store.models import Store

from .base import BaseCrawler, CrawlerBlocked

logger = logging.getLogger(__name__)


class CakovecCrawler(BaseCrawler):
    """
    Crawler for Ljekarna Čakovec (Međimurje pharmacy chain) prices.

    Ljekarna Čakovec publishes one price list per pharmacy on the public
    price-list page https://ljekarna-cakovec.hr/cjenici/ (NN 132/2026). The
    page lists the chain's 11 pharmacies, each with a stable goods-file link
    of the form ``/cjenici/cjenik-roba-<branch>.csv``; the census (issue
    #973) records these as the chain's stable per-branch files. Only the
    published files are read; product pages are never scraped.

    The stable ``cjenik-roba-<branch>.csv`` file is the chain's CURRENT list,
    refreshed each morning (the page states the publication time, ~06:30). It
    carries no date in its name, so — like Joukhadar's ``latest.csv`` — the
    ``date`` argument is not used to select a file; the stable URL always
    resolves to the latest published list. A branch whose file cannot be
    downloaded marks the chain incomplete (blocked flag + CrawlerBlocked);
    the stores yielded before it are kept (Luna finding, PR #213 round 3 —
    earlier rounds logged and skipped the failure, letting the crawl
    succeed with that branch's prices missing). A branch file that
    downloads but fails to parse (malformed or changed schema) is marked
    incomplete the same way (Luna finding, PR #213 round 2). An index page
    with no recognized price-list links is a format break and marks the
    chain incomplete too (Luna finding, PR #213 round 3).

    The CSV is UTF-8 (no BOM), CRLF, ";" delimited, dot decimal prices, and
    has the same ERP shape as Ljekarne Srce and Ljekarne Joukhadar: naziv,
    sifra, marka, neto_kolicina, jedinica_mjere, maloprodajna_cijena,
    posebni_oblik_prodaje, cijena_za_jedinicu_mjere, barkod, ean_barkod,
    bazna_cijena. "bazna_cijena" is the NN 132/2026 base (anchor) price; the
    header states no reference date, so ANCHOR_PRICE_DATE stays None.
    "posebni_oblik_prodaje" is the NN 101/2026 sale flag (DA/NE shape) — note
    the chain spells it "posebni", not Srce's "poseban"; the chain publishes
    it NE on every measured row, so the flag column is optional and the
    sale-price branch is armed but dormant. No availability column is
    published, so #509 has nothing to read yet.

    "barkod" and "ean_barkod" carry the same value wherever both are present
    (measured 2026-12-09 on two complete stores, 0 disagreements), and both
    are empty together on rows the chain has no EAN for; those rows get the
    synthesized chain code (base contract). "barkod" is the primary barcode
    column, "ean_barkod" the alternative spelling used if the chain ever drops
    "barkod".

    "marka", "neto_kolicina" and "cijena_za_jedinicu_mjere" are published
    empty on every measured row; the base unit_price = price fallback applies.
    Rows with a price of 0 are not for sale (the chain publishes them without
    a price); they are skipped, the same way Ljekarne Srce does (none appear
    in the measured files, but the guard keeps a future 0 from logging a
    warning per row). Rows with a missing or malformed price are rejected in
    keep_row (logged), so no product is ever emitted without a valid price.

    Store identity comes from the index page, not the file (the file carries
    no store information): each pharmacy is a list item whose title states the
    branch name and address ("Čakovec I, Valenta Morandinija 1 , 40000
    Čakovec, HRVATSKA") and whose download link carries the stable branch
    slug. The slug is the store ID; the branch name, street, postcode and city
    are parsed from the title. The chain publishes no coordinates; they stay
    None (issue #93).

    Scope per the census: OTC, cosmetics, supplements, Rx.
    """

    CHAIN = "cakovec"
    BASE_URL = "https://ljekarna-cakovec.hr"
    INDEX_URL = f"{BASE_URL}/cjenici/"

    # A browser User-Agent: the site's WAF answers the default httpx User-Agent
    # with a 403 but this with a 200 (measured 2026-12-09). The CSV downloads
    # accept both, so the whole client uses it.
    USER_AGENT = (
        "Mozilla/5.0 (X11; Linux x86_64; rv:132.0) Gecko/20100101 Firefox/132.0"
    )

    # Polite to the retailer: at least two seconds between requests.
    REQUEST_DELAY = 2.0

    # The stable goods link is "/cjenici/cjenik-roba-<branch>.csv"; the branch
    # slug is the store ID.
    STABLE_FILE_PATTERN = re.compile(r"cjenik-roba-(?P<slug>[^/]+)\.csv$")

    # The index title's address part, e.g. "Čakovec I, Valenta Morandinija 1 ,
    # 40000 Čakovec, HRVATSKA": branch name, street, 5-digit postcode, city,
    # country. The street is non-greedy so a street carrying digits still
    # splits at the first 5-digit run.
    ADDRESS_PATTERN = re.compile(
        r"^(?P<name>[^,]+),\s*(?P<street>.+?)\s*,\s*(?P<zipcode>\d{5})"
        r"\s+(?P<city>[^,]+?),\s*HRVATSKA\s*$"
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
        # Barkod and ean_barkod carry the same value wherever both are
        # present; barkod is the primary, ean_barkod the alternative spelling
        # used if the chain ever drops barkod.
        "barcode": (["barkod", "ean_barkod"], False),
        # The chain publishes no category.
        "category": ("", False),
    }

    # "posebni_oblik_prodaje" is the NN 101/2026 sale flag (DA/NE); it feeds
    # the fake-sale check (#507). The chain publishes it NE on every measured
    # row and publishes no availability column, so #509 has nothing to read
    # yet; the flag column is optional so a change there does not abandon
    # files.
    BOOL_MAP = {
        "on_special": ("posebni_oblik_prodaje", False),
    }

    REQUIRED_COLUMNS = [
        "naziv",
        "sifra",
        "marka",
        "maloprodajna_cijena",
        "cijena_za_jedinicu_mjere",
        "bazna_cijena",
        # The barcode field has a fallback ("barkod" primary, "ean_barkod"
        # alternative); requiring barkod alone would reject a file that drops
        # it before the fallback can work. The group is satisfied when at
        # least one of the two columns exists (same pattern as hgspot, ntl).
        ["barkod", "ean_barkod"],
    ]

    # Not required by NN 132/2026, so the chain may drop them when it
    # switches; a warning beats abandoning the file.
    OPTIONAL_COLUMNS = [
        "neto_kolicina",
        "jedinica_mjere",
        "posebni_oblik_prodaje",
        "ean_barkod",
    ]

    # No column states the date of the anchor price.
    ANCHOR_PRICE_DATE = None

    def __init__(self):
        super().__init__()
        # The base client carries no User-Agent; the site's WAF 403s the index
        # page without a browser one.
        self.client.headers["User-Agent"] = self.USER_AGENT

    def get_index(self) -> list[tuple[str, Store]]:
        """
        Download the index page and return its (URL, store) pairs.

        Raises:
            ValueError: If no pharmacy with a stable goods link is listed.
        """
        content = self.fetch_text(self.INDEX_URL)
        return self.get_index_page(content)

    def get_index_page(self, html: str) -> list[tuple[str, Store]]:
        """
        Return (download URL, store) pairs for every pharmacy on the page.

        The store metadata (name, address, postcode) comes from the index
        page title, not from the file (the file carries no store information).
        The stable branch slug from the download link is the store ID.
        Only links resolving to EXACTLY ljekarna-cakovec.hr over HTTPS are
        accepted (Luna findings, PR #213); subdomains of the domain are
        rejected because none is verified in real data, and everything else
        is skipped.

        Raises:
            ValueError: If no pharmacy with a stable goods link is listed.
        """
        soup = BeautifulSoup(html, "html.parser")

        entries: list[tuple[str, Store]] = []

        for item in soup.select("li.ljc-datoteka"):
            link = item.select_one("a.ljc-gumb[href]")
            if link is None:
                logger.warning("Store item has no download link, skipping")
                continue

            url = str(link["href"])
            # Luna finding (PR #213): the suffix-only match below accepts a
            # link on ANY host — a localhost or other-domain URL whose path
            # ends in cjenik-roba-<slug>.csv would be fetched. Resolve the
            # href against the index URL (which also makes a relative href
            # absolute) and require it to stay on the chain's own host over
            # HTTPS before adding it. The host must be EXACTLY the chain's
            # domain (Luna finding, PR #213 round 2): a compromised or
            # attacker-controlled subdomain (e.g. evil.ljekarna-cakovec.hr)
            # could otherwise supply the CSV that gets crawled. No
            # subdomain is allowed because none is verified in real data:
            # every download link measured 2026-12-09 — the saved index
            # page and a live GET of https://ljekarna-cakovec.hr/cjenici/
            # (HTTP 200) — is on the exact host over HTTPS (11 of 11).
            resolved = urljoin(self.INDEX_URL, url)
            parsed = urlparse(resolved)
            host = (parsed.hostname or "").lower()
            domain = urlparse(self.BASE_URL).hostname or ""
            if parsed.scheme != "https" or host != domain:
                logger.debug(
                    f"Skipping index link not on https://{domain} exactly: {url}"
                )
                continue

            m = self.STABLE_FILE_PATTERN.search(resolved)
            if m is None:
                # An archive or services link, not a stable goods file.
                logger.debug(f"Skipping non-stable link: {url}")
                continue

            store = self._store_from_item(item, m["slug"])
            if store is None:
                continue
            entries.append((resolved, store))

        if not entries:
            raise ValueError("No pharmacy price list found on the index page")

        logger.info(f"Found {len(entries)} Ljekarna Čakovec price list(s)")
        return entries

    def _store_from_item(self, item, slug: str) -> Store | None:
        """
        Build the store from its index-page list item.

        Args:
            item: The li.ljc-datoteka list item holding the title and link.
            slug: The stable branch slug from the download link.

        Returns:
            Store without products, or None when the item carries no title.
        """
        title_el = item.select_one(".ljc-datoteka-naslov")
        if title_el is None:
            logger.warning(f"Store item {slug} has no title, skipping")
            return None

        title = title_el.get_text(strip=True)
        # The title is "Ljekarna Čakovec – Cjenik robe – <address>"; the
        # address part carries the branch name and the full address.
        parts = title.split(" – ")
        address = parts[-1] if len(parts) >= 3 else title

        m = self.ADDRESS_PATTERN.match(address)
        if m is None:
            logger.warning(f"Store item {slug} has no parsable address: {address!r}")
            name, street, zipcode, city = address, "", "", ""
        else:
            name = m["name"].strip()
            street = m["street"].strip()
            zipcode = m["zipcode"]
            city = m["city"].strip()

        return Store(
            chain=self.CHAIN,
            store_id=slug,
            name=name,
            store_type="pharmacy",
            city=city,
            street_address=street,
            zipcode=zipcode,
        )

    def iter_stores(self, date: datetime.date) -> Generator[Store, None, None]:
        """
        Yield the chain's stores for the date, each one when it is complete.

        The date argument is ignored: the stable ``cjenik-roba-<branch>.csv``
        file is the chain's current published list per branch, refreshed every
        morning. A branch whose file cannot be downloaded marks the chain
        incomplete (Luna finding, PR #213 round 3); the stores yielded
        before it are kept. A branch file that downloads but fails to parse
        marks the chain incomplete as well (Luna finding, PR #213 round 2).

        Raises:
            CrawlerBlocked: Upstream is refusing our requests, a branch file
                failed to download or to parse, or the index has no
                recognized price-list links (chain incomplete).
        """
        try:
            entries = self.get_index()
        except CrawlerBlocked:
            # A blocked index is an upstream refusal, not an empty crawl:
            # re-raise so crawl_chain marks the chain incomplete (same
            # pattern as the per-branch download loop below).
            raise
        except ValueError as e:
            # No blocks is a format break, not a normal gap (Luna finding,
            # PR #213 round 3): logging it and returning would let the
            # crawl finish successfully with zero stores. An index with
            # no recognized price-list links marks the chain incomplete
            # instead — the blocked flag plus CrawlerBlocked, the same
            # pattern the parse failure below uses; the base contract is
            # that crawl_chain keeps the stores delivered before it and
            # `blocked` tells it the chain is incomplete.
            logger.error(f"No Ljekarna Čakovec price list: {e}")
            self.blocked = True
            raise CrawlerBlocked(
                f"{self.CHAIN}: no pharmacy price list on the index page; "
                "chain incomplete"
            ) from e

        for url, store in entries:
            try:
                # UTF-8 without BOM today; utf-8-sig also reads a BOM if
                # the chain ever adds one.
                text = self.fetch_text(url, encodings=["utf-8-sig"])
            except CrawlerBlocked:
                raise
            except Exception as e:
                # A branch download error is not a silent gap (Luna
                # finding, PR #213 round 3): logging and skipping it
                # would let the crawl finish successfully with that
                # branch's prices missing. Mark the chain incomplete
                # instead — the blocked flag plus CrawlerBlocked, the
                # same pattern the parse failure below uses; the base
                # contract is that crawl_chain keeps the stores delivered
                # before it and `blocked` tells it the chain is
                # incomplete.
                logger.error(f"Failed to download {url}: {e}", exc_info=True)
                self.blocked = True
                raise CrawlerBlocked(
                    f"{self.CHAIN}: {url} failed to download; chain incomplete"
                ) from e

            # NN 132/2026 fixes the CSV delimiter to ";". A file that
            # changed it fails loudly in check_columns rather than
            # parsing as one column. A malformed file is NOT a per-branch
            # gap (Luna finding, PR #213 round 2): skipping it would let
            # the crawl finish successfully with incomplete chain prices.
            # Mark the chain incomplete instead — the blocked flag plus
            # CrawlerBlocked, the mueller pattern; the base contract is
            # that crawl_chain keeps the stores delivered before it and
            # `blocked` tells it the chain is incomplete.
            try:
                store.items = self.parse_csv(text, delimiter=";")
            except Exception as e:
                logger.error(f"Failed to parse {url}: {e}", exc_info=True)
                self.blocked = True
                raise CrawlerBlocked(
                    f"{self.CHAIN}: {url} failed to parse; chain incomplete"
                ) from e
            logger.info(f"Ljekarna Čakovec {store.name}: {len(store.items)} products")
            yield store

    def get_all_products(self, date: datetime.date) -> list[Store]:
        """All stores for the date, for tests and __main__ blocks."""
        return list(self.iter_stores(date))

    def keep_row(self, row: dict[str, str]) -> bool:
        # Rows the chain publishes without a price (0.00) are not for
        # sale; skipping them keeps them out of the per-row error log.
        # A missing or malformed price parses as None and is rejected
        # here too: the price column is optional in the base parser, so
        # a None price would otherwise slip past the zero-price check
        # and be emitted as a product without a valid price. The
        # rejection is logged, not silent (Luna finding, PR #213).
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
        data = super().fix_product_data(data)

        # One price column plus a DA/NE flag: on sale rows the published
        # price is the sale price, and the regular price is not published.
        # Storing the price as both regular and special keeps sale rows in
        # the neutral NO_DISCOUNT state unless a reference contradicts the
        # claim (issue #37); the fake-sale check (#507) reads the flag.
        # The chain publishes the flag NE on every measured row, so this
        # branch is armed but dormant.
        if on_special and data.get("special_price") is None:
            data["special_price"] = data["price"]

        return data


if __name__ == "__main__":
    logging.basicConfig(level=logging.DEBUG)
    crawler = CakovecCrawler()
    try:
        stores = crawler.get_all_products(datetime.date.today())
    except CrawlerBlocked as e:
        # Luna findings (PR #213 rounds 2-3): every branch download can
        # fail (site down, WAF, renamed file) or the index can carry no
        # recognized links; the run is then incomplete (CrawlerBlocked).
        # Report that instead of crashing on stores[0] or claiming
        # success.
        print(f"Chain incomplete: {e}")
    else:
        if not stores:
            # Defensive: no stores without a blocked run (Luna finding,
            # PR #213 round 2 — the runner used to crash on stores[0]).
            print("No products: no Ljekarna Čakovec branch file could be downloaded.")
        else:
            print(stores[0])
            if stores[0].items:
                print(stores[0].items[0])
