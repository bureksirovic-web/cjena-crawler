# Baby Center price-list adapter report (cjena-hr#537)

Lane: `lane/adapter-babycenter`. Sector: baby_toys (NN 101/2026 retail
coverage). Source: https://www.babycenter.hr/cjenici (per
research-electronics-20261207/out-neon-census.md: CSV, per-store).

## What was built

- `crawler/store/babycenter.py` — `BabyCenterCrawler`, follows the existing
  adapter pattern (BaseCrawler maps + per-store iteration). CHAIN
  `"babycenter"` is already registered in `service/chain_categories.py`
  (`baby_toys`); `crawler/crawl.py` and `service/chain_names.py` were not
  edited (owned elsewhere).
- `tests/crawler/store/test_babycenter.py` — 17 tests, all green.
- `tests/fixtures/babycenter/bu01_20261207.csv` and `hr01_20261207.csv` —
  the two complete real per-store files downloaded 2026-12-08 from the CDN
  (BU01 Varaždin 7,270 rows; HR01 Zagreb-Jankomir 12,744 rows). Both fetched
  on the first attempt; no blockers.

## Source facts (measured, nothing invented)

- The index page (40 links) lists one CSV per store on cdn.babycenter.si;
  file names carry publication date and time (`..._roba_341_20261207_0730.csv`).
  The page lists only the current day's files, so an older date raises
  `ValueError` (same behavior as Pevex).
- CSVs: UTF-8 without BOM, semicolon-separated, CRLF, RFC-4180 quoting; two
  product names contain embedded newlines (the shared `parse_csv` drops the
  newline inside the quoted field, words stay joined — noted in a test).
- Columns are the NN 132/2026 rulebook format shared with Big Bang:
  `MALOPRODAJNA_CIJENA` (price), `POSEBNI_OBLIK_PRODAJE` (DA/NE; on sale rows
  the published price is the sale price, so `special_price` = price),
  `BAZNA_CIJENA` (anchor price; header states no date, so
  `ANCHOR_PRICE_DATE = None`). Measured: 1,638 of 1,639 DA rows in BU01 are
  below the anchor price; 5,390 of 5,631 NE rows equal it.
- `NETO_KOLICINA`, `JEDINICA_MJERE` and `CIJENA_ZA_JEDINICU` are published
  together for loose-weight rows only (~12% of rows; units kg, kom, l);
  row-optional, listed in `OPTIONAL_COLUMNS`.
- `BARKOD` and `EAN_BARKOD` carry the same value in every row of both files;
  the first present column wins, and a row with neither would get the
  synthetic `<chain>:<product_id>` barcode.
- No category, availability or anchor-price-date column exists in the files;
  `available` stays None and `category` empty (mapped from `""`).
- Store identity: the page publishes a code (`BU01`..`HR24`, plus `HRNET` for
  the web shop) and an unsplittable location slug (`OPTUJSKA171VARAZDIN`), so
  address fields stay empty rather than guessed. `babycenter` is not in
  `enrichment/stores.csv` yet (owned by the enrichment lane); store names are
  `Baby Center <code>`. Store type comes from the page meta line:
  "Internetska trgovina" → `webshop`, "Prodavaonica" → `store`.
- Network: the index answers 200 to the default httpx UA after one redirect
  to www (no Cloudflare challenge observed, unlike Pevex/Big Bang), so no
  custom User-Agent is set; `REQUEST_DELAY = 1.0` paces the ~41 requests per
  run.

## Proof

- `uv run ruff check` and `uv run ruff format --check`: clean on both owned
  Python files.
- `uv run pytest tests/crawler/store/test_babycenter.py`: **17 passed** in
  374s, including `test_import_into_scratch_db` — the real importer ran
  against a scratch DB provisioned by `tests/_db_provision.py` (per-run role
  and database, never the live cjena DB): 20,014 price rows, 2 stores,
  15,686 distinct chain products (the two files share 4,328 product IDs),
  1 fold_runs row, `failed == []`.
- No live DB, no reserved ports touched; only owned files committed.

## Blockers

None. Both sample files downloaded first try; the index page and CDN are
reachable without a browser UA at the time of writing.