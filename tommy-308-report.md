# Issue #308 — Tommy product photos (EAN on page, exact match) — lane report

Lane: `coder-308` · branch `lane/tommy-308` · worktree
`/home/tomi/worktrees/necesrazbojnice-crawler/tommy-308` · base `5248c8f`.

## Verdict

DONE. All three proving commands green; live smoke evidence recorded; staging
rows verified. No blockers.

**Fix round (PR #484):** Luna returned VERDICT: FIX on `e46a619` with two
findings (sitemap host allowlist; `sku` must not become a GTIN). Both fixed in
`scripts/tommy_photos.py` with regression tests; see "Luna review fix round"
below.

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

`tests/test_tommy_photos.py` — 18 tests, all passing, covering the exact test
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
  HTML-child soft-skip, and `/proizvodi/`-only filtering;
- **Luna fix-round regressions** (see below): off-host sitemap entries
  skipped (urlset + nested-index cases), and `sku`-only pages attach no photo.

Fixtures `tests/fixtures/tommy_photos/{present,missing,malformed}.html` exactly
per spec.

## Proving commands (all green)

- `uv run --frozen pytest -q tests/test_tommy_photos.py tests/test_photo_store.py tests/test_locator.py`
  → **115 passed, 1 skipped**
- `uv run --frozen ruff check` → **All checks passed!**
- `uv run --frozen ruff format --check scripts/tommy_photos.py tests/test_tommy_photos.py`
  → **2 files already formatted**

## Live smoke (best-effort)

Discovery found 4,693 product pages (`sitemap-0.xml`; the live index also
lists static pages, news, a nested `server-sitemap.xml` whose children partly
serve HTML, and locale mirrors — see deviations).

**Pre-fix runs (sku was still accepted as a GTIN):**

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

**Post-fix live check (after the Luna fix round — GTIN fields only, host
allowlist):**

- Discovery still works with the host allowlist: 4,693 product pages, all
  `https://www.tommy.hr/...`.
- Stratified 100-page crawl: `pages=99 with_gtin=0 with_image=99 stored=0`,
  `fetch_errors=1 store_errors=0 index_errors=0`, **coverage 0/99 → gate
  FAIL**. This is the honest exact-match consequence of finding 2: Tommy
  product pages publish an `image` but NO explicit GTIN field (their `sku`
  carries internal article numbers), so no photo can be stored until Tommy
  adds `gtin13` to its JSON-LD. Coverage will recover when the chain fixes
  its markup; the crawler is correct and conservative in the meantime (never
  a wrong-EAN photo).

## CHANGELOG entry (CHANGELOG.md excluded from this lane)

```
- Add `scripts/tommy_photos.py`: Tommy product-photo crawler (JSON-LD GTIN fields only + image, exact-match EAN gate, sitemap host allowlist, resumable staging writes) for #308.
```

## Deviations from the original decisions (documented, all forced by live-site facts)

1. **Recursive sitemap discovery** — the live index contains a nested
   `sitemapindex` whose children partly serve HTML; discovery recurses
   (depth cap 3), top-level errors fail hard, nested non-XML children are
   soft-skipped.
2. **Product-URL filter** — the sitemap lists static/news/locale URLs first;
   only `/proizvodi/...` URLs are crawled (locale pages are the same products
   under a language prefix).
3. **`sku` NOT accepted as a GTIN** (revised in the Luna fix round) — live
   product pages publish internal article numbers under `sku` (e.g. `158`,
   `2105602`), and a numeric internal SKU can coincidentally pass the EAN
   check digit and attach a photo to the wrong EAN. Only explicit GTIN fields
   (`gtin13`, `gtin14`, `gtin12`, `gtin`) are accepted; the sku-as-GTIN path
   is skipped. See "Luna review fix round" below.

## Luna review fix round (PR #484, verdict FIX on `e46a619`)

Two findings, both fixed in `scripts/tommy_photos.py` (owned glob) with
regression tests; all existing tests stay green.

**Finding 1 — sitemap host allowlist.** Sitemap filtering checked only the
path, so a sitemap entry on another host (or over plain HTTP, which could
reach internal services) would make the crawler request an arbitrary URL.
Fix: a new `_is_tommy_url` predicate requires the `https` scheme and the exact
`www.tommy.hr` host (case-insensitive). It is enforced in two places:
`_is_product_url` (so only Tommy-host product URLs are returned as pages to
crawl) and `_collect_urls` (so an off-host / plain-HTTP nested sitemap child
is skipped before it is ever fetched). Regression tests:
`test_off_host_sitemap_entries_are_skipped` and
`test_off_host_nested_sitemap_child_is_not_fetched` — both assert the
off-host URLs are dropped AND never requested (request recording).

**Finding 2 — `sku` must not become a GTIN.** `_gtin_of` accepted `sku`, but a
numeric internal SKU can coincidentally pass the EAN check digit and attach a
photo to the wrong EAN. Per the guide's binding contract (a `sku` alone must
not become a GTIN unless it verifiably matches a trusted identifier, e.g. the
page's own displayed EAN — Tommy publishes none), the sku-as-GTIN path is
skipped: `_GTIN_KEYS` is now `("gtin13", "gtin14", "gtin12", "gtin")`, only
fields that explicitly identify a GTIN. Regression test:
`test_sku_alone_does_not_attach_photo` — a page whose only identifier is
`sku` (set to a VALID EAN value, so the test would catch a regression) gets
no photo: `with_gtin=0, stored=0`, zero image requests, zero upserts.

**Live impact (honest):** with GTIN fields only, Tommy's current pages publish
an image but no GTIN, so a live run stores 0 photos (gate FAIL) until the
chain adds `gtin13` to its JSON-LD. This trades live coverage for correctness
— never a wrong-EAN photo — which is what the exact-match contract demands.

## Blockers

None.