import datetime
import logging
import re
from typing import Generator, Optional

from crawler.store.cities import normalize_city
from crawler.store.models import Store

from .base import BaseCrawler, CrawlerBlocked

logger = logging.getLogger(__name__)


class IntersportCrawler(BaseCrawler):
    """
    Crawler for Intersport store prices.

    Under NN 101/2026 the chain publishes one CSV per store per day (43
    physical stores plus the webshop) under
    https://www.intersport.hr/media/pricelist/hr_hr/<YYYY-MM-DD>/<file>.csv.
    The /cjenici page itself is a JS SPA behind Cloudflare Turnstile, but the
    SPA loads its file list from an ungated JSON endpoint,
    /api/intersport/shared/Api/fetchPriceLists (plain POST), which lists the
    last ~31 days of files with their URLs (verified 2026-12-07/08). Cloudflare
    fronts the whole site and intermittently answers that endpoint with a 403
    "Just a moment..." challenge to non-rig client IPs (measured 2026-12-08:
    the GitHub Actions runner got a 403 while the rig got a 200 on the same
    request minutes earlier), so a challenge 403 is retried as a rate limit
    rather than treated as a ban — the Pevex precedent. Only published files
    are read; product pages are never scraped.

    File names encode the store type and identity, e.g.
    "PRODAVAONICA_11373_ZAGREB_4_ARENA_VICE_VUKOVA_6_10000_ZAGREB_3179_
    07122026_0637.csv" (kind, store id, address, store number, date, time)
    and "WEBTRGOVINA_11421_..._07122026_0640.csv" for the webshop. The API
    response carries a per-store label ("INTERSPORT ARENA ZAGREB, Vice
    Vukova 6, 10000 Zagreb") used for the store name, street and city; the
    webshop file carries no label.

    The CSVs are NN 101/2026 price lists: UTF-8 with BOM, ";" delimiter, LF
    line endings, comma decimal prices, 10 columns:

    NAZIV PROIZVODA; ŠIFRA PROIZVODA; MARKA PROIZVODA; JEDINICA MJERE;
    CIJENA ZA JEDINICU MJERE; MPC ZA VRIJEME POSEBNOG OBLIKA PRODAJE;
    NAZIV POSEBNOG OBLIKA; SIDRENA CIJENA; BARKOD; DOSTUPNOST

    Semantics decided from the real files (2026-12-07) and repo convention:

    * The current price is "MPC ZA VRIJEME POSEBNOG OBLIKA PRODAJE": on
      non-sale rows it equals the regular price, on sale rows it is the sale
      price (verified: sale rows carry "Akcija" in NAZIV POSEBNOG OBLIKA and
      MPC below SIDRENA CIJENA).
    * The sale flag is the free-text "NAZIV POSEBNOG OBLIKA" column (empty =
      no promotion, "Akcija" = on sale), mapped to special_sale_type; on sale
      rows the published price becomes special_price (Centar tehnike / issue
      #37 pattern), so #507's fake-sale check reads the flag.
    * The anchor price is "SIDRENA CIJENA" (empty on a few rows; on sale rows
      it is the pre-sale price). No column states its date, so
      ANCHOR_PRICE_DATE stays None rather than guessing.
    * Availability is "DOSTUPNOST" ("dostupno"/"nedostupno"), published on
      every row of both sample files (#507/#509 depend on it).
    * "CIJENA ZA JEDINICU MJERE" (unit price) is published empty on nearly
      all rows (17 of 44,844 and 21 of 46,028 in the 2026-12-07 files); the
      base fallback unit_price = price applies.
    * A few rows carry no price at all (10 of 44,844 in the 2026-12-07
      webshop file, all three price columns empty); keep_row drops them
      instead of logging a parse error per row.
    """

    CHAIN = "intersport"
    BASE_URL = "https://www.intersport.hr"
    # The SPA's own file-list endpoint; POST with any JSON body returns the
    # last ~31 days of price-list files (verified 2026-12-08, HTTP 200).
    API_URL = f"{BASE_URL}/api/intersport/shared/Api/fetchPriceLists"

    # 44 files per date on one host; two seconds between requests keeps the
    # crawl well inside "polite" for the media host.
    REQUEST_DELAY = 2.0

    # Cloudflare rejects the default httpx UA with a 403 challenge page, and
    # intermittently challenges non-rig client IPs on the API too (measured
    # 2026-12-08: CI runner 403, rig 200 on the same request minutes apart —
    # issue #92). A challenge 403 is transient, not a ban: retry it like any
    # other rate limit (the Pevex precedent). A sustained 403 exhausts
    # MAX_RETRIES and fails the chain with the last status.
    BLOCKED_STATUS = frozenset()
    RETRY_STATUS = frozenset({408, 425, 429, 403})

    # "<KIND>_<store id>_<...address...>_<ddmmyyyy>_<hhmm>.csv". KIND is
    # WEBTRGOVINA (webshop) or PRODAVAONICA (physical store).
    FILE_PATTERN = re.compile(
        r"^(?P<kind>WEBTRGOVINA|PRODAVAONICA)_(?P<store_id>\d+)_.+"
        r"_(?P<date>\d{8})_(?P<time>\d{4})\.csv$"
    )

    # NN 101/2026 price columns. The price column is the current retail
    # price (sale price on sale rows); the unit price and the anchor price
    # are row-optional.
    PRICE_MAP = {
        "price": ("MPC ZA VRIJEME POSEBNOG OBLIKA PRODAJE", False),
        "unit_price": ("CIJENA ZA JEDINICU MJERE", False),
        "anchor_price": ("SIDRENA CIJENA", False),
    }

    FIELD_MAP = {
        "product": ("NAZIV PROIZVODA", True),
        "product_id": ("ŠIFRA PROIZVODA", True),
        "brand": ("MARKA PROIZVODA", False),
        "quantity": ("", False),  # not published
        "unit": ("JEDINICA MJERE", False),
        "barcode": ("BARKOD", False),
        # The chain publishes no category.
        "category": ("", False),
        # Free-text special form of sale ("Akcija", empty = none), not a
        # DA/NE flag; #507 (fake-sale check) reads it.
        "special_sale_type": ("NAZIV POSEBNOG OBLIKA", False),
    }

    # NN 101/2026 availability (#507/#509): "dostupno"/"nedostupno" on every
    # row of the 2026-12-07 files.
    BOOL_MAP = {
        "available": ("DOSTUPNOST", False),
    }

    REQUIRED_COLUMNS = [
        "NAZIV PROIZVODA",
        "ŠIFRA PROIZVODA",
        "MARKA PROIZVODA",
        "JEDINICA MJERE",
        "MPC ZA VRIJEME POSEBNOG OBLIKA PRODAJE",
        "NAZIV POSEBNOG OBLIKA",
        "SIDRENA CIJENA",
        "BARKOD",
        "DOSTUPNOST",
    ]

    # The unit price is "if applicable" under NN 101/2026 and is published
    # empty on nearly all rows; the chain may drop the column when it
    # switches.
    OPTIONAL_COLUMNS = [
        "CIJENA ZA JEDINICU MJERE",
    ]

    # No header states an anchor date and no row carries one, so the date is
    # left empty rather than guessed (same as Links and INA).
    ANCHOR_PRICE_DATE = None

    def keep_row(self, row: dict) -> bool:
        """Drop rows the chain publishes without a usable price.

        The 2026-12-07 files carry rows with all price columns empty (10 in
        the webshop file) and rows whose price is published as 0 with no
        unit price (1 in the store file); without this they would fail the
        price parse and log a warning per row.
        """
        lowered = {k.strip().lower(): v for k, v in row.items() if k}
        price = (lowered.get("mpc za vrijeme posebnog oblika prodaje") or "").strip()
        unit_price = (lowered.get("cijena za jedinicu mjere") or "").strip()
        if not price and not unit_price:
            return False
        # A 0 price with no unit price cannot be salvaged by fix_product_data.
        if price and unit_price == "" and price.strip(",.") in ("0", ""):
            return False
        return True

    def fix_product_data(self, data: dict) -> dict:
        data = super().fix_product_data(data)

        # One price column plus a free-text sale name: on sale rows the
        # published price IS the sale price, and the regular price is not
        # published separately (the same shape as Centar tehnike since NN
        # 132/2026). Storing the price as both regular and special keeps
        # sale rows in the neutral NO_DISCOUNT state unless a reference
        # contradicts the claim (issue #37); the fake-sale check (#507)
        # reads the sale name.
        if data.get("special_sale_type") and data.get("special_price") is None:
            data["special_price"] = data["price"]

        return data

    def get_pricelists(self, date: datetime.date) -> list[dict]:
        """
        Return the API file entries for the given date.

        The API response is a list of days, each {"date": {year, month,
        day}, "files": [...]}. Raises ValueError when no day for the date
        is listed, naming the dates it does list.
        """
        days = self.post_json(self.API_URL, {})
        if not isinstance(days, list):
            raise ValueError(f"Unexpected fetchPriceLists response: {type(days)}")

        wanted: list[dict] | None = None
        available: list[datetime.date] = []
        for day in days:
            raw = (day or {}).get("date") or {}
            try:
                day_date = datetime.date(raw["year"], raw["month"], raw["day"])
            except (KeyError, TypeError, ValueError):
                logger.warning(f"Skipping malformed day entry: {day}")
                continue
            available.append(day_date)
            if day_date == date:
                wanted = (day or {}).get("files") or []

        if not wanted:
            listed = sorted({d.isoformat() for d in available})
            raise ValueError(
                f"No Intersport price list for {date} (API lists: {listed})"
            )

        logger.info(f"Found {len(wanted)} Intersport price lists for {date}")
        return wanted

    def parse_store(self, entry: dict, date: datetime.date) -> Optional[Store]:
        """
        Build the store from one API file entry.

        The file name gives the store type and id; the entry's label gives
        the display name, street and city ("INTERSPORT ARENA ZAGREB, Vice
        Vukova 6, 10000 Zagreb"). The webshop entry carries no label, so
        its address comes from the file name. Returns None when the file
        name does not match the expected structure, so a format change
        skips the store loudly instead of mislabeling it.
        """
        url = entry.get("url", "")
        filename = url.rsplit("/", 1)[-1]
        m = self.FILE_PATTERN.match(filename)
        if not m:
            logger.warning(f"Filename doesn't match expected pattern: {filename}")
            return None

        # The file name carries its own date; a mismatch means the API and
        # the path disagree, which would import under the wrong date.
        # The file name's date is DDMMYYYY.
        file_date = f"{m['date'][4:8]}-{m['date'][2:4]}-{m['date'][0:2]}"
        if file_date != date.isoformat():
            logger.warning(
                f"File {filename} is dated {file_date}, not {date}; skipping"
            )
            return None

        kind = m["kind"]
        store_type = "webshop" if kind == "WEBTRGOVINA" else "store"

        labels = entry.get("label") or []
        name = ""
        street_address = ""
        city = ""
        zipcode = ""
        if labels:
            # "INTERSPORT ARENA ZAGREB, Vice Vukova 6, 10000 Zagreb"
            parts = [part.strip() for part in labels[0].split(",") if part.strip()]
            name = parts[0] if parts else ""
            if len(parts) >= 3:
                street_address = ", ".join(parts[1:-1])
                tail = parts[-1]
                zip_match = re.match(r"^(\d{5})\s+(.+)$", tail)
                if zip_match:
                    zipcode = zip_match.group(1)
                    city = normalize_city(zip_match.group(2))
                else:
                    city = normalize_city(tail)
            elif len(parts) == 2:
                street_address = parts[1]
        else:
            # Webshop: "WEBTRGOVINA_11421_WEB_LJUBLJANSKA_AVENIJA_2B_10020_
            # ZAGREB_3183_07122026_0640.csv". The address tokens sit between
            # the store id and the 5-digit zip; a trailing "WEB" marker and
            # a trailing store number carry no address.
            name = "Intersport internet prodavnica"
            tokens = filename[: -len(".csv")].split("_")
            # Start at index 2: tokens[1] is the store id, which is also a
            # 5-digit number.
            zip_index = next(
                (
                    i
                    for i, token in enumerate(tokens)
                    if i >= 2 and re.fullmatch(r"\d{5}", token)
                ),
                None,
            )
            if zip_index:
                zipcode = tokens[zip_index]
                city = (
                    normalize_city(tokens[zip_index + 1])
                    if zip_index + 1 < len(tokens)
                    else ""
                )
                street_tokens = tokens[2:zip_index]
                if street_tokens and street_tokens[0] == "WEB":
                    street_tokens = street_tokens[1:]
                street_address = " ".join(street_tokens)

        store = Store(
            chain=self.CHAIN,
            store_id=m["store_id"],
            name=name or f"Intersport {m['store_id']}",
            store_type=store_type,
            city=city,
            street_address=street_address,
            zipcode=zipcode,
            items=[],
        )

        logger.info(
            f"Parsed store: {store.name}, {store.store_type}, {store.city}, "
            f"{store.street_address}, {store.zipcode}"
        )
        return store

    def iter_stores(self, date: datetime.date) -> Generator[Store, None, None]:
        """
        Yield the chain's stores for the date, one at a time.

        crawl_chain writes each store as it comes and drops it, so only about
        one store is kept in memory. A store whose download or parse fails
        after the retries is skipped, not the chain.

        Raises:
            ValueError: If the API lists no files for the date
            httpx.HTTPError: If the API itself cannot be reached
        """
        entries = self.get_pricelists(date)

        for entry in entries:
            store = self.parse_store(entry, date)
            if not store:
                continue

            url = entry.get("url", "")
            try:
                content = self.fetch_text(url, encodings=["utf-8-sig", "windows-1250"])
            except CrawlerBlocked:
                raise
            except Exception as e:
                logger.error(f"Error downloading {url}: {e}", exc_info=True)
                continue

            try:
                products = self.parse_csv(content, delimiter=";")
            except Exception as e:
                logger.error(f"Error parsing {url}: {e}", exc_info=True)
                continue

            store.items = products
            yield store

    def get_all_products(self, date: datetime.date) -> list[Store]:
        """All stores for the date as a list, for tests and __main__."""
        return list(self.iter_stores(date))


if __name__ == "__main__":
    logging.basicConfig(level=logging.DEBUG)
    crawler = IntersportCrawler()
    stores = crawler.get_all_products(datetime.date.today())
    print(stores[0])
    print(stores[0].items[0])
