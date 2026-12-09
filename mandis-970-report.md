# mandis-970 report — Mandis Pharm Ljekarne adapter (cjena-hr #970)

Lane: `mandis-970`, worktree `~/worktrees/cjena-crawler/mandis-970` (branch `lane/mandis-970`).
The previous attempt's worktree existed but was empty; it was reset to current main (`7f76115`)
and the lane globs verified in `.git/worktrees/mandis-970/lane-owners`.

## What was built

- `crawler/store/mandis.py` — `MandisPharmCrawler` (CHAIN `mandis`), following the
  `ljekarne_srce`/`gljz` adapter pattern on `BaseCrawler`.
- Registration: `crawler/crawl.py` CRAWLERS, `crawler/cli/daily.py` EXPECTED,
  `service/chain_categories.py` (`mandis` → `pharmacy`),
  `service/chain_names.py` (`"Mandis Pharm Ljekarne"`).
- `tests/test_mandis.py` — 13 fixture tests, all against real saved artifacts.
- `evidence/mandis-970/` — verbatim fixtures + full-crawl log.

## Source research (public web, 2026-12-09)

- Index page `https://mandispharmljekarne.hr/cjenici-poslovnica/` takes
  `?pricelist_date=YYYY-MM-DD` (last 30 days only; older/future dates render an
  empty page). Each day's files are listed as `<section class="pl-branch-file">`
  blocks with `aria-label="Cjenik proizvoda — <branch>"` / `"Cjenik usluga — …"`.
- Download links point at `/api/pricelistfile/?date=…&branch_code=…&kind=products|services&checksum=<sha256>`.
  The checksum is mandatory: without it the API answers 404 with
  `<ErrorRow type="not_found">Cjenik nije dostupan.</ErrorRow>` (verified live).
  Checksums are only on the index page, so the page is always fetched first.
- Published file names carry OIB, branch name, address slug, branch code, kind,
  export counter, date and time, e.g.
  `07406857929_S-GAJ_SAVSKI-GAJ-IX-PUT-2A-10000-ZAGREB_002_ROBA_001_20261208_0800.CSV`.
  Street/city/postcode are parsed from the slug; the store name is the page's
  displayed label (with diacritics). The WEB entry (branch 090) has no address.
- 31 products feeds for 2026-12-08 (30 branches + WEB), 8 services feeds.
  Census row says "17 pharmacies / 31 feed"; the live page is authoritative:
  31 goods feeds are published and all are crawled.
- CSV shape (identical to Ljekarne Srce): UTF-8 no BOM, CRLF, `;` delimiter,
  dot decimals. Columns: `naziv;sifra;marka;neto_kolicina;jedinica_mjere;
  maloprodajna_cijena;poseban_oblik_prodaje;cijena_za_jedinicu_mjere;barkod;
  ean_barkod;bazna_cijena`. `bazna_cijena` = NN 132/2026 anchor price, no
  reference date published → ANCHOR_PRICE_DATE None. `poseban_oblik_prodaje`
  (DA/NE sale flag) published empty on every measured row. No availability
  column → `available` stays None (never read as false).
- `ean_barkod` duplicates `barkod` except on 6 of 8,865 rows of branch 002
  (measured); EAN checksum validation shows neither column is consistently
  valid (1240/6230 vs 1175/5866), so `barkod` is primary with `ean_barkod`
  as the accepted alternative spelling, matching europa92's mapping.
- Services files (kind=services) publish a 4-column shape without product
  code (`USLUGA DOSTAVE`); skipped like Ljekarne Srce/Prima Pharme/Pevex/
  Mueller/Tisak. Test pins that parsing them as products fails loudly.
- 2 rows of branch 002 publish `cijena_za_jedinicu_mjere` = 0.00 (placeholder,
  not a real unit price); treated as "no unit price" → retail price stands in.
- 1 row per file has `maloprodajna_cijena` = 0.00 (free item, not for sale) →
  skipped via `keep_row` (empty price also skipped).

## Full crawl evidence (evidence/mandis-970/full-crawl-20261208.txt)

`python -m crawler.cli.crawl -d 2026-12-08 -c mandis -z false` — exit 0, 63.4 s,
31 stores, 25,041 products, 237,250 prices, no warnings or errors.
EXPECTED entry set to these measured counts.

## Checks (all green, run in the worktree venv)

- `pytest tests/test_mandis.py tests/test_registry.py tests/test_chain_categories.py
  tests/test_chain_code_charset.py tests/crawler/test_daily.py` → 91 passed.
- `ruff format --check` + `ruff check` on all touched files → clean.
- `ty check` → clean (3 initial diagnostics fixed with an isinstance guard).
- Full `pytest` suite → 2072 passed, 2 skipped (local check via lane-done).
- CI on PR #214 (https://github.com/bureksirovic-web/cjena-crawler/pull/214):
  build (3.13) pass, gitleaks pass, pip-audit pass — CI: GREEN.

## Data clearance

Public web research + public price-list data only (class public, NN 132/2026).
No personal data. Fixtures are verbatim published files.

## Do-not-touch compliance

No production changes; no `next build`; ports 8126/8130, /etc/cjena and
~/worktrees/cjena-hr/prod-* untouched; only own crawl PIDs used (all exited).