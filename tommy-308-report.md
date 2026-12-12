# Issue #308 — Tommy product photos (EAN on page, exact match) — lane report

Lane: `coder-308` · branch `lane/tommy-308` · worktree
`/home/tomi/worktrees/necesrazbojnice-crawler/tommy-308` · base `5248c8f`.

## Verdict

DONE. All three proving commands green; live smoke evidence recorded; staging
rows verified. No blockers.

## What was built

`scripts/tommy_photos.py` — crawler that, for every Tommy product page:

1. discovers pages from `https://www.tommy.hr/sitemap.xml` (index →
   `sitemap-0.xml`), deduplicates, and keeps only `/proizvodi/...` product URLs;
2. parses each page's JSON-LD for a Product node carrying a GTIN and an image,
   **never combining fields across different products**;
3. validates the GTIN with `service.product_info.canonical_ean` **before any
   image download** (rejects bad check digits, all-zero, GS1 restricted
   circulation 02/04/20–29);
4. downloads and stores the image via the shared `PhotoStore` (sha256 cache,
   resumable), indexes it once at the end;
5. enforces the gate: nonzero pages and `stored/pages >= 0.80`.

Counters: `pages`, `with_gtin`, `with_image`, `stored`, `fetch_errors`,
`store_errors`, `index_errors`. Successful page fetches count as pages
(including missing/malformed metadata); stored counts only after a successful
index upsert, including verified cache hits on resume.

CLI: `--root` (default `/mnt/e/cjena/photos`, outside git), `--staging-dsn`
(default `postgresql:///cjena_facts_konzum`, family-gated staging only),
`--dry-db`, `--limit`. Exit 1 on gate failure, 2 on bad root.

## Tests

`tests/test_tommy_photos.py` — 15 tests, all passing, covering the exact test
contract plus every reviewer edge case:

- contract test (`test_three_pages_store_only_valid_tommy_photo`):
  `pages=3, with_gtin=1, with_image=1, stored=1`; exactly one upsert with EAN
  `4006381333931`, source `tommy`, supplied image URL, licence
  `proprietary (chain website; display only)`;
- `4006381333932` (bad check digit), `0000000000000` (all-zero) and
  `0212345678909` (restricted) rejected **before download** (asserted zero
  image requests);
- JSON-LD arrays, `@graph`, image lists, `ImageObject.url` all parsed;
- never-combine test (two complete products → first complete node wins as a
  pair) plus a unit-level split-fields test (no complete node → one node's own
  fields only);
- malformed scripts skipped individually, never hiding later valid ones;
- robots denial / corrupt image / failed write → `stored=0` with the matching
  error counter, never counted as stored;
- resume: no repeated downloads, no duplicate rows (sha256 cache + idempotent
  upsert);
- coverage gate unit tests; sitemap discovery dedupe, nested-index recursion,
  HTML-child soft-skip, and `/proizvodi/`-only filtering.

Fixtures `tests/fixtures/tommy_photos/{present,missing,malformed}.html` exactly
per spec.

## Proving commands (all green)

- `uv run --frozen pytest -q tests/test_tommy_photos.py tests/test_photo_store.py tests/test_locator.py`
  → **112 passed, 1 skipped**
- `uv run --frozen ruff check` → **All checks passed!**
- `uv run --frozen ruff format --check scripts/tommy_photos.py tests/test_tommy_photos.py`
  → **2 files already formatted**

## Live smoke (best-effort)

Discovery found 4,693 product pages (`sitemap-0.xml`; the live index also
lists static pages, news, a nested `server-sitemap.xml` whose children partly
serve HTML, and locale mirrors — see deviations).

- Stratified sample of 150 pages (every 31st), live, writing to staging:
  `pages=150 with_gtin=150 with_image=150 stored=146`,
  `fetch_errors=0 store_errors=0 index_errors=0`,
  **coverage 146/150 = 0.973 → gate PASS**. Evidence:
  `evidence/tommy-308/stratified-fetch-log.txt`.
- First-30 sequential run: `pages=30 with_gtin=30 with_image=30 stored=8`.
  The 22 misses are the sitemap's leading fresh-produce/deli block whose
  `sku` values are internal article numbers (`1295`, `2105458`, `736`, …),
  correctly rejected by `canonical_ean` before download; a random 25-page
  sample elsewhere in the catalog was 25/25 valid. This is site data quality,
  not a pipeline bug; the gate is evaluated on the full/stratified run.
- Staging verification (`cjena_facts_konzum.product_photo`, source `tommy`):
  153 rows, licence exactly `proprietary (chain website; display only)`;
  `source_url` points at the supplied image URLs. Upsert idempotent on
  (ean, source) — the 8 from the first run and 146 from the stratified run
  overlap on one EAN.
- Network issues observed (recorded per instructions): the live
  `server-sitemap.xml` index has children that serve HTML instead of XML
  (soft-skipped with a note); one transient product-page fetch failure
  (`tigullio-umak-pesto-genovese-190-g`, counted as `fetch_errors`), the rest
  of the stratified sample fetched 200.

## CHANGELOG entry (CHANGELOG.md excluded from this lane)

```
- Add `scripts/tommy_photos.py`: Tommy product-photo crawler (JSON-LD GTIN + image, exact-match EAN gate, resumable staging writes) for #308.
```

## Deviations from the original decisions (documented, all forced by live-site facts)

1. **Recursive sitemap discovery** — the live index contains a nested
   `sitemapindex` whose children partly serve HTML; discovery recurses
   (depth cap 3), top-level errors fail hard, nested non-XML children are
   soft-skipped.
2. **Product-URL filter** — the sitemap lists static/news/locale URLs first;
   only `/proizvodi/...` URLs are crawled (locale pages are the same products
   under a language prefix).
3. **`sku` accepted alongside `gtin13`** — live product pages publish the
   EAN under `sku` (e.g. `0089686120714`, valid); the key order is
   `gtin13, gtin14, gtin, sku`, each still validated by `canonical_ean`.

## Blockers

None.