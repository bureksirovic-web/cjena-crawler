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

**Fix round 2 (PR #484):** Luna returned VERDICT: FIX on `04297ae` — the
conservative sku skip left the live site at `stored=0` (gate FAIL), so the
feature could not populate photos. Fixed by resolving each page's SKU against
a trusted source (Tommy's own price-list barcode register) before download;
see "Luna fix round 2" below.

**Fix round 3 (PR #484):** Luna returned VERDICT: FIX on `3b93bb3` — JSON-LD
`image` URLs were fetched without a host/public-IP check (SSRF: a page
response could make the crawler request internal services). Fixed with an SSRF
gate on every request (approved HTTPS hosts + public addresses, redirect
targets validated hop by hop); see "Luna fix round 3" below.

## What was built

`scripts/tommy_photos.py` — crawler that, for every Tommy product page:

1. discovers pages from `https://www.tommy.hr/sitemap.xml` (index →
   `sitemap-0.xml`), deduplicates, and keeps only `/proizvodi/...` product URLs;
2. parses each page's JSON-LD for a Product node carrying a GTIN and an image,
   **never combining fields across different products**;
3. validates the GTIN with `service.product_info.canonical_ean` **before any
   image download** (rejects bad check digits, all-zero, GS1 restricted
   circulation 02/04/20–29);
4. for sku-only pages (fix round 2): resolves the page's SKU against Tommy's
   own barcode register (`load_trusted_barcodes`, the price-list CSVs at
   `spiza.tommy.hr`) and trusts it only when the SKU appears in that register
   AND passes `canonical_ean` — otherwise the page is skipped before download;
5. downloads and stores the image via the shared `PhotoStore` (sha256 cache,
   resumable), indexes it once at the end;
6. enforces the gate: nonzero pages and `stored/pages >= 0.80`.

Counters: `pages`, `with_gtin`, `with_image`, `sku_resolved`, `stored`,
`fetch_errors`, `store_errors`, `index_errors`. Successful page fetches count
as pages (including missing/malformed metadata); stored counts only after a
successful index upsert, including verified cache hits on resume.

CLI: `--root` (default `/mnt/e/cjena/photos`, outside git), `--staging-dsn`
(default `postgresql:///cjena_facts_konzum`, family-gated staging only),
`--dry-db`, `--limit`, `--no-sku-map-cache` (fix round 2; the barcode register
is cached under the photo root with a 7-day TTL). Exit 1 on gate failure,
2 on bad root.

## Tests

`tests/test_tommy_photos.py` — 32 tests, all passing, covering the exact test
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
  skipped (urlset + nested-index cases), and `sku`-only pages attach no photo
  without a trusted register;
- **Luna fix-round-2 regressions** (see below): sku corroborated by the
  trusted register stores a photo; unresolvable sku never attaches a photo;
  sku in register but failing `canonical_ean` is skipped; the register loader
  reads the price tables (off-host table refs never fetched), honors a fresh
  cache with zero network, falls back to a stale cache on fetch failure, and
  returns the empty set when the source is unavailable;
- **Luna fix-round-3 SSRF regressions** (see below): private/loopback/link-local
  and non-approved-host `image` URLs are rejected and never fetched; an
  approved-host image IS fetched; redirects to private/off-host targets are
  blocked hop by hop while legitimate same-host redirects still work; unit
  coverage for the `_is_public_host` / `_is_approved_url` helpers.

Fixtures `tests/fixtures/tommy_photos/{present,missing,malformed}.html` exactly
per spec.

## Proving commands (all green)

- `uv run --frozen pytest -q tests/test_tommy_photos.py tests/test_photo_store.py tests/test_locator.py`
  → **129 passed, 1 skipped**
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
  FAIL**. Honest exact-match consequence of finding 2 at the time: Tommy
  product pages publish an `image` but no explicit GTIN field, and the sku
  path was skipped, so nothing could be stored.
  *(Correction per the reviewer's S3 note: the earlier claim "their `sku`
  carries internal article numbers" overstated it — for the mainstream
  catalog the `sku` IS a genuine EAN-13; only the fresh-produce block carries
  internal numbers. This motivated fix round 2.)*

**Post-fix-round-2 live run (2026-12-12, trusted-source gate):**

- Trusted barcode register: 25,350 barcodes from the chain's price tables
  (87 store tables for 2026-12-11; fetched in 268 s, cached under
  `/mnt/e/cjena/photos/trusted_barcodes.json` with a 7-day TTL).
- Stratified sample of 152 pages (every 31st, same scheme as round 1),
  live, writing to staging: `pages=152 with_gtin=0 with_image=152
  sku_resolved=141 stored=141`, `fetch_errors=0 store_errors=0
  index_errors=0`, **coverage 141/152 = 0.928 → gate PASS**.
  The 11 misses are skus absent from every store price list (online-only
  products) — conservatively skipped, never a wrong-EAN photo.
- Staging verification (`cjena_facts_konzum.product_photo`, source `tommy`):
  155 rows (round-1 rows plus the new resolved skus; the upsert is
  idempotent on (ean, source)), licence exactly
  `proprietary (chain website; display only)`, `source_url` points at the
  chain's image URLs.
- Fetch log: `evidence/tommy-308/stratified-fetch-log-r2.txt`.

## CHANGELOG entry (CHANGELOG.md excluded from this lane)

```
- Add `scripts/tommy_photos.py`: Tommy product-photo crawler (JSON-LD GTIN fields only + image, exact-match EAN gate, sitemap host allowlist, resumable staging writes) for #308.
- fix(#308): reject non-public JSON-LD image URLs incl. private/loopback/link-local and non-approved hosts; redirect targets validated hop by hop (SSRF gate, Luna fix round 3).
```

## Deviations from the original decisions (documented, all forced by live-site facts)

1. **Recursive sitemap discovery** — the live index contains a nested
   `sitemapindex` whose children partly serve HTML; discovery recurses
   (depth cap 3), top-level errors fail hard, nested non-XML children are
   soft-skipped.
2. **Product-URL filter** — the sitemap lists static/news/locale URLs first;
   only `/proizvodi/...` URLs are crawled (locale pages are the same products
   under a language prefix).
3. **`sku` is a candidate identifier, trusted only via corroboration**
   (revised twice: fix round skipped sku entirely; fix round 2 added the
   trusted-source gate) — Tommy pages publish a mix under `sku`: the
   mainstream catalog carries genuine EAN-13s, while the fresh-produce block
   carries internal article numbers (e.g. `158`, `2105602`). A numeric
   internal SKU can coincidentally pass the EAN check digit, so `sku` alone
   is never trusted. A sku becomes an EAN only when corroborated by Tommy's
   own barcode register (price-list CSVs at `spiza.tommy.hr`) AND passing
   `canonical_ean`. See "Luna fix round 2" below.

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

*(Superseded by fix round 2 below: the trusted-source gate restores live
coverage without weakening the contract.)*

## Luna fix round 2 (PR #484, verdict FIX on `04297ae`)

**Finding.** The report said Tommy's pages publish no explicit GTIN, so the
crawler stored zero photos on the live site (gate FAIL) — the feature could
not populate product photos. Luna: resolve each page's SKU against a trusted
product/EAN source before downloading, or the feature cannot work.

**Trusted source chosen (investigated, not fabricated).** Three candidate
sources were examined:

1. *Live DB `chain_products` ( Konzum-style sku map):* the repo has this
   pattern (`scripts/konzum_facts.py::load_sku_map`), but the read-only DB
   was unreachable from this session (`sudo` needs a password; no
   `CJENA_RO_DSN`), and no `tommy` chain_products mapping exists in-repo.
2. *Tommy product URL slugs:* slugs are product names (`ekozona-sok-jabuka-330-ml`),
   no EAN embedded. Ruled out.
3. *Tommy's own price-list CSVs (`spiza.tommy.hr`):* the chain publishes
   per-store price tables whose `BARKOD_ARTIKLA` column is the chain's barcode
   register — the same API `crawler/store/tommy.py` already consumes for
   prices. **Chosen.** It is Tommy's published product master, so a page sku
   found there is corroborated by the chain itself.

**Validation of the chosen source (live, 2026-12-12).** The reviewer's
supplementary evidence held: mainstream-catalog `sku` values ARE genuine
EAN-13s (9/9 sampled passed `canonical_ean`), while the fresh-produce block
carries internal article numbers. Cross-referencing a 40-page random sample
against the full register (24,685 distinct barcodes across all price tables):
34/38 valid skus (89%) were corroborated; the 4 misses are online-only
products absent from every store price list — conservatively skipped.

**Implementation (`scripts/tommy_photos.py` only).**

- `load_trusted_barcodes(http, cache_path=...)`: fetches the price-table
  listing (hydra pagination, capped at 10 pages) and every table's CSV,
  returning the union of `BARKOD_ARTIKLA` values. Host allowlist: only
  `https://spiza.tommy.hr` URLs are ever fetched (`_is_price_api_url`);
  off-host / plain-HTTP table references in the listing are skipped. Cached
  under the photo root (`trusted_barcodes.json`, 7-day TTL, `--no-sku-map-cache`
  to disable). Fail-soft: a fetch failure falls back to a stale cache with a
  warning, else the empty set (sku resolution disabled — never a fabricated
  mapping).
- `crawl(..., trusted_barcodes=...)`: a sku-only page stores a photo only
  when the sku is in the register AND passes `canonical_ean` (both legs);
  otherwise it is skipped before any download. New `sku_resolved` counter.
  Node selection is unchanged (keyed on gtin/image), so the sku never changes
  which product node wins — the no-combine contract is preserved.
- `parse_product` keeps its historical `(gtin, image)` signature; the sku is
  exposed only through the internal `_parse_node`.

**Regression tests (7 added, all existing tests green):** sku corroborated by
the register stores a photo; unresolvable sku never attaches a photo (no
download, no row); sku in register but failing `canonical_ean` is skipped;
register loader reads the price tables (off-host refs never fetched), honors
a fresh cache with zero network, falls back to a stale cache on fetch failure,
and returns the empty set when the source is unavailable.

**Live impact:** see "Live smoke" below — the stratified run now stores
photos via the resolved sku, with the coverage gate evaluated on real
counters.

## Luna fix round 3 (PR #484, verdict FIX on `3b93bb3`)

**Finding.** JSON-LD `image` URLs were fetched without a host or public-IP
check, so a page response could make the crawler request internal services
(SSRF). The same applies to HTTP redirect targets. The existing `_is_tommy_url`
host allowlist covered sitemap/product URLs but not the image path.

**Fix (`scripts/tommy_photos.py` only).**

- `APPROVED_HOSTS` = `{www.tommy.hr, spiza.tommy.hr}` — the hosts the live
  fetch logs show pages/sitemap and images actually served from (images from
  the chain's `spiza.tommy.hr` media cache). Anything else — sibling hosts,
  plain HTTP, private/loopback/link-local literals — is rejected.
- `_is_public_host(host)`: rejects literal private/loopback/link-local/
  unspecified/reserved IP addresses (via `ipaddress`) and `localhost`. DNS
  names are governed by the host allowlist.
- `_is_approved_url(url, hosts)`: single implementation behind every host
  check — HTTPS + exact approved host (case-insensitive) + public address.
  `_is_tommy_url` and `_is_price_api_url` now delegate to it (no duplicated
  logic).
- `TommySafeHttp(LocatorHttp)`: overrides `get` (fail-fast on the initial URL)
  and `_fetch` (the single chokepoint every LocatorHttp request passes
  through — the initial URL, each redirect hop, and `robots.txt` incl. the
  robots file's own redirects). Rejections raise `LocatorBlocked` BEFORE any
  request, so callers already treat them as "skip, never count as stored".
  `main()` now constructs `TommySafeHttp`.

**Documented limitation (not fabricated):** DNS names that RESOLVE to a private
address (DNS rebinding) are out of scope — resolving every name would add a
live DNS lookup to every fetch, and the approved hosts are chain-controlled.
IP literals and `localhost` are covered.

**Regression tests (7 added; all existing tests green):** private/loopback/
link-local `image` URLs rejected and never fetched; non-approved-host image
rejected; approved-host image fetched and stored; redirect to a private IP
blocked hop by hop; redirect to an off-host target blocked; legitimate
same-host redirect still followed; unit coverage of the helpers.

**Live probe:** the production `TommySafeHttp` path against the live site
fetched only approved hosts (`www.tommy.hr`, `spiza.tommy.hr`) and stored
photos normally (8/10 mainstream pages; zero fetch/store errors) — the gate
does not over-block legitimate Tommy images. Evidence:
`evidence/tommy-308/ssrf-gate-probe.log`.

## Blockers

None.