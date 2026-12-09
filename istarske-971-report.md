# Istarske ljekarne price-list adapter — report (issue #971)

Lane: `adapter-istarske`, worktree `/home/tomi/worktrees/cjena-crawler/istarske-971`,
branch `lane/istarske-971`. Date of work: 2026-12-09.

## Verdict

Adapter implemented, fixture tests green (22), registered in all four
shared files (per the lead's correction), local checks green.

**Verdict: DONE — PR https://github.com/bureksirovic-web/cjena-crawler/pull/210
open, CI: GREEN** (run 48207834998: build, gitleaks, pip-audit, ruff,
format, ty, pytest all pass; `lane-done --wait` printed DONE). The issue
closes when the PR merges. No blockers.

Note: during the run, an external actor deleted this lane's branch ref
(`lane/istarske-971`) after the commit (same happened to mandis-970,
smz-972, sdz-967, farmacia-965, joukhadar-966; none had PRs). Recovered
with `git update-ref` to the intact commit; no work lost. Worth a look
at whatever deletes sibling lane branches.

## Data clearance

Public web research and public price-list data only: the chain publishes
its NN 132/2026 price lists as CSV/XML on a public page; no personal
data, no auth, no product-page scraping. Data class: public (NN 132/2026).

## Source and access (verified 2026-12-09)

- Index: `https://www.istarske-ljekarne.hr/cjenik/` — static HTML, 13
  branch cards (`section.ilj-card`), each with name, address, the
  current goods list ("Aktualni cjenik · Roba") plus an archive of the
  last days' lists, each published as both `roba.csv` and `roba.xml`.
  The services sections ("Aktualni cjenik · Usluge") are not product
  lists and are skipped.
- Per-branch stable URLs: `.../cjenik/<slug>/roba.csv` and
  `.../cjenik/<slug>/roba.xml`; archives under `.../arhiva/roba-<date>-<time>-<hash>.csv`.
- The site serves the files directly; curl with a custom UA and 2 s
  delays got HTTP 200 on all 13 branches and both formats (no bot block).
  Retailer: "Zdravstvena ustanova Istarske ljekarne", OIB 68657585843
  (stated on the index page and in the XML root element).

## Two file schemas, both parsed

- Twelve branches publish the NN schema shared with Ljekarne Srce:
  `naziv; sifra; marka; neto_kolicina; jedinica_mjere; maloprodajna_cijena;
  poseban_oblik_prodaje; cijena_za_jedinicu_mjere; barkod; ean_barkod;
  bazna_cijena` — UTF-8 (no BOM), CRLF, ";" delimiter, dot decimals.
  `bazna_cijena` is the NN 132/2026 anchor; the header states no
  reference date, so `anchor_price_date` stays None.
  `poseban_oblik_prodaje` is the NN 101/2026 sale flag (DA/NE shape);
  published empty everywhere so far. No availability column.
- The Vodnjan branch (`ljekarna-vodnjan-083902570`) publishes a variant:
  `sifra; naziv; vrsta; maloprodajna_cijena; jedinica_mjere;
  cijena_za_jedinicu_mjere; sidrena_cijena; sidrena_cijena_datum; barkod;
  dostupnost`. `sidrena_cijena` is the same anchor under the NN name,
  published per row with its reference date (`sidrena_cijena_datum`,
  ISO); `dostupnost` is the NN 101/2026 availability flag
  (dostupno/nedostupno); `vrsta` is "proizvod" on every row.
- The presence-based column specs pick the anchor column per file
  (`bazna_cijena` or `sidrena_cijena`), so one set of maps covers both
  schemas; a file with neither fails the column check. The XML mirror
  carries the same tags and is parsed with the same maps (CSV first,
  XML fallback per branch).

## Barcode rule (measured, not guessed)

Across all 13 branches (131,362 rows, 2026-12-09): `ean_barkod` never
occurs alone (0 rows); where both are present, `ean_barkod` is a valid
EAN-13 while `barkod` is not on 1,041 rows (barkod is a shortened
in-store code); both valid on 27,159; both invalid on 2,126 (mostly
8-digit leading-zero codes). Rule: prefer `ean_barkod` when it carries a
value, fall back to `barkod`; rows with neither get the synthesized
`istarske:<sifra>` code. The base spec list matches on column presence,
not value, so the preference is applied in `parse_csv_row` and
`parse_xml_product` overrides (emmezeta's post-super precedent).

## Adapter design decisions

- Store identity: the branch slug from the URL is the `store_id`; name,
  city, street and ZIP parsed from the card's address line
  ("Giardini 14, 52100 Pula" → street/ZIP/city). `store_type="pharmacy"`.
- Date selection: for a wanted date, the most recent list published on
  or before it — the current list when its validity start ("Vrijedi od
  ...") is on or before the date, otherwise the newest archive file (its
  file name carries the publication date). A card whose lists all
  postdate the date contributes nothing.
- `published_date` is stamped per product from the index (current list's
  validity note, archive file name) — per-price provenance (#581), never
  a guess (konzum precedent).
- Per-store failure isolation: CSV first, XML fallback; a branch failing
  both is skipped, not the chain (crawl_chain logs and keeps the stores
  before it; the daily completeness gate catches the loss).
- `REQUEST_DELAY = 2.0` (politeness).
- Zero-price rows are skipped (`keep_row`, Ljekarne Srce pattern); none
  published today, the rule is armed.
- `fix_product_data`: on_special → special_price mirror (issue #37
  shape), dormant while the flag is published empty.

## Measurements (full chain, 2026-12-09, all 13 branches downloaded)

- 131,362 price rows total; 0 rows missing naziv/sifra/price; no
  zero-price rows; no prices in (0, 0.05).
- Distinct `sifra` = 27,033 (ChainWriter dedupes products by
  product_id, so EXPECTED products is the distinct count).
- Per-branch rows (std schema): motovun 6,616; svetvincenat 5,794;
  arena 13,370; buje 13,298; centar 9,961; fazana 7,231; forum 12,799;
  medulin 10,515; novigrad 6,763; umag 14,627; veruda 5,904; visnjan
  9,874. Vodnjan (variant schema): 14,610. Sum 131,362.
- EXPECTED entry: `(13, 27_033, 131_362)`.

## Files (all within the lane's owned globs)

- `crawler/store/istarske.py` (new) — the adapter.
- `tests/test_istarske.py` (new) — 22 fixture tests, no network.
- `evidence/istarske-971/` — the real files the tests run against:
  `index_20261209.html` (the full index page, 226 KB),
  `ljekarna-centar-083302573_roba_20261209.csv` (9,961 rows, std
  schema), `ljekarna-vodnjan-083902570_roba_20261209.csv` (14,610 rows,
  variant schema), `ljekarna-vodnjan-083902570_roba_excerpt.xml` (the
  first 3 `<zapis>` elements of the Vodnjan XML, verbatim). All
  downloaded 2026-12-09 from the live site with curl (custom UA, 2 s
  delays); fixture provenance is real published files, not hand-made.
- Registered (lead's correction — all four shared files, istarske only):
  `crawler/crawl.py` (CRAWLERS), `crawler/cli/daily.py` (EXPECTED),
  `service/chain_categories.py` ("pharmacy"), `service/chain_names.py`
  ("Istarske ljekarne"). Sibling lanes own their own chains' entries;
  merge conflicts are the merge gate's job.

## Checks

- `uv run --frozen ruff check` — All checks passed.
- `uv run --frozen ruff format --check` — 298 files already formatted.
- `uv run --frozen ty check` — All checks passed (changed files).
- `uv run --frozen pytest tests/test_istarske.py` — 22 passed.
- Full suite (`uv run --frozen pytest -q -o addopts=`): see lane-check
  log; lane-done re-runs it before pushing.

## Blockers

None.