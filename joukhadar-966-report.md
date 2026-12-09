# Joukhadar adapter report (cjena-hr#966, lane joukhadar-966)

## Verdict
Adapter merged-ready: `crawler/store/joukhadar.py` parses the chain's
per-branch `/cjenik/NNN/latest.csv` into Store objects per the base.py
contract; fixture tests green; full suite green; registered in CRAWLERS,
EXPECTED, chain_categories and chain_names.

## What the source publishes (verified live 2026-12-09)
- Index page https://www.ljekarne-joukhadar.hr/cjenik (200, ~572 KB):
  one `div.block.pricelist-section` per branch, id `pricelist-NNN`,
  block title with branch name + address span, and a "Preuzmi CSV" link
  to the stable `https://www.ljekarne-joukhadar.hr/cjenik/NNN/latest.csv`.
  **49 branch blocks, all with a latest.csv link** (census row said 49
  feed URLs for ~43 pharmacies; the extra units are the Avicenna and
  partner outlets 201-209, 501-502, 701-702, 801-802).
- CSV shape (identical column set to Ljekarne Srce's ERP export):
  UTF-8 no BOM, CRLF, ";" delimiter, dot decimal prices.
  Columns: naziv, sifra, marka, neto_kolicina, jedinica_mjere,
  maloprodajna_cijena, poseban_oblik_prodaje,
  cijena_za_jedinicu_mjere, barkod, ean_barkod, bazna_cijena.
- Barcode columns disagree (unlike Srce): `barkod` is sometimes a
  7-8-digit chain-internal code or carries a leading apostrophe, while
  `ean_barkod` carries the full EAN wherever both exist. Adapter:
  full EAN wins, `barkod` fallback, synthesized `joukhadar:<sifra>`
  when neither (base contract).
- `bazna_cijena` = NN 132/2026 anchor price, no reference date stated
  (ANCHOR_PRICE_DATE stays None). `poseban_oblik_prodaje` sale flag
  published empty (dormant #507 branch). No availability column.
- Price-0 rows (e.g. "TRLJAČICE SA GUMICOM 50") are not for sale and
  are skipped in keep_row, same as Ljekarne Srce.

## Files (all inside lane ownership)
- `crawler/store/joukhadar.py` — adapter (BaseCrawler subclass,
  CHAIN="joukhadar", REQUEST_DELAY=2.0, generator iter_stores).
- `tests/test_joukhadar.py` — 23 tests.
- `evidence/joukhadar-966/001-latest.csv` — real fixture, branch 001
  (16,032 rows; downloaded 2026-12-09, whole file, 1,263,873 B).
- `evidence/joukhadar-966/201-latest.csv` — real fixture, Avicenna
  branch 201 (2,737 rows; 243,121 B).
- `evidence/joukhadar-966/full-crawl.py` + `crawl-summary.txt` —
  evidence run over all 49 branches: 49 stores, 360,887 products,
  50 requests (index + 49 files), exit 0.
- Registration (lead-authorized 2026-12-09, joukhadar entries only):
  `crawler/crawl.py` (import + CRAWLERS), `crawler/cli/daily.py`
  (EXPECTED "joukhadar": (49, 360_887, 360_887)),
  `service/chain_categories.py` ("pharmacy"),
  `service/chain_names.py` ("Ljekarne Joukhadar").
  lane-owners appended with a comment (search500-619 / storetype-562
  pattern); no live lane owned these files.

## Acceptance criteria and proving commands
1. **Adapter parses per-branch latest.csv into Store objects** —
   `tests/test_joukhadar.py::test_iter_stores_yields_stores_with_items`
   (mocked index + real CSV bodies: 2 stores, items populated, chain +
   store_type per base contract). Also proven live by the evidence
   full-crawl (49/49 branches, 360,887 products).
2. **EAN, name, price, store** — parser tests pin barcode precedence
   (EAN > barkod > synthesized), product_id/name from file, price and
   unit price, anchor price, sale flag, zero-price skip; store fields
   (id, name, address, postcode, city, type) from the index blocks.
3. **Fixture tests pass** —
   `uv run pytest -q -o addopts= tests/test_joukhadar.py` → **23 passed**.
4. **ruff format --check + ruff check clean** —
   `uv run ruff format --check` + `uv run ruff check` on all six files
   → "6 files already formatted", "All checks passed!".
5. **Full suite green** — lane-check (`uv run --frozen ruff check &&
   uv run --frozen pytest -q -o addopts=`) over the whole repo, run in
   this worktree; result recorded below in the Checks section.

## Checks
- lane-check (`uv run --frozen ruff check && uv run --frozen pytest -q -o addopts=`)
  in this worktree: **check passed: 2041 passed, 1 skipped, 17 warnings in
  2366.56s (0:39:26)**, exit 0 (run at 3080633 + newline fix 0ba1f63).
- `uv run ruff format --check` + `uv run ruff check` on all changed files:
  clean ("6 files already formatted", "All checks passed!").
- CI fixes during lane-done (two iterations, both in this branch):
  1. first push failed `build` at the ruff format step —
     `evidence/joukhadar-966/full-crawl.py` was missing its trailing
     newline ("1 file would be reformatted"). Fixed in commit 0ba1f63.
  2. second push failed `build` at the `ty` step —
     `error[no-matching-overload]: No overload of bound method
     Pattern.match matches arguments` at joukhadar.py:134 (BeautifulSoup
     `get("id")` returns `str | list`). Fixed in commit c58771c by
     narrowing with `isinstance(..., str)`; `uv run ty check` clean.
- Final CI verdict (run 48214511700, head c58771c): **GREEN** —
  build 2m52s pass, gitleaks pass, pip-audit pass.

## Environment fix: test-DB reseed (pre-existing drift, not this diff)
The full suite initially showed **5 failed / 2031 passed**, all DB-backed
search/pagination tests (`test_search_trgm.py` x2, `test_v2_nobrand_785.py`,
`test_v2_public.py` x2). They reproduce identically on **unmodified main**
(ran the same 5 on the fork checkout at cfb8e66: same 5 failures), so they
are a pre-existing local test-DB drift, not caused by this adapter.

Root cause: `cjena_api_test` (the scratch test DB) held the **real
2026-12-06 crawl** (121,591 products, imported via `api-v2/import_test_data.sh`),
but the DB tests are written and measured against the deterministic
fixture `service/db/cjena_seed.sql` (the seed CI loads; its header pins
"sucer/sir/sabun/sok + jaja/ulje/sol" coverage for `test_search_trgm.py`).
The real-crawl slice happens to contain no "sabun", so the fixture-dependent
assertions failed. CI on main is green (build/gitleaks/pip-audit all
success at cfb8e66), proving `cjena_seed.sql` satisfies the whole suite.

Fix (safe, local, reversible — matches CI exactly): reseeded
`cjena_api_test` with the canonical fixture, as postgres superuser,
stdin-piped (the 0600 job-dir file trap), `ON_ERROR_STOP=1`:

    sudo -u postgres psql -d cjena_api_test -v ON_ERROR_STOP=1 -q \
      < fork/service/db/cjena_seed.sql

The seed is idempotent (TRUNCATE ... RESTART IDENTITY CASCADE, then INSERT,
wrapped in BEGIN/COMMIT) and calls `cjena.compute_chain_weekly('2026-11-30')`
(verified present; returned 9). Pre-checks before the reseed: 0 active
connections to `cjena_api_test` (no concurrent lane), `compute_chain_weekly`
exists, `users` table present. After: products 121,591 -> 15 (fixture scale),
`sabun` present, `cjena_ro` SELECT grants intact (seed creates no tables).
The live `cjena` DB was not touched. The 5 tests then passed (10 passed in
the two files). This is the same class of live-scratch fix as the Ljekarne
Srce lane's `ALTER ROLE cjena_rw` resync; if the drift recurs it should be
filed, not re-fixed per lane.

## Design notes
- `get_index()` parses the index page with BeautifulSoup (same pattern
  as Ljekarne Srce's index parsing); blocks without a latest.csv link
  or with a non-numeric branch id are skipped with a warning; an empty
  index raises ValueError (format break, not a normal gap).
- Address parsing: the block-title span carries "street postcode city"
  (e.g. "Ilica 229 10000 Zagreb", "J J Strossmayera 49 B 32236 Ilok");
  a non-greedy street + 5-digit postcode regex splits it. Unparsable
  addresses keep the raw text in street_address rather than dropping
  the store.
- `date` argument of iter_stores is ignored: latest.csv is the chain's
  current file, refreshed every morning (page states a 15-day archive).
- No network in tests: index and CSV bodies mocked; only the two real
  fixtures are read from disk.

## Follow-ups
- EXPECTED counts are the evidence-run numbers (all 49 branches); per
  #23/#643 they are hand-updated after the first full daily run.
- enrichment/stores.csv has no joukhadar rows; an enrichment lane may
  want lat/lon/phone per branch (the index page carries none).
- Sale flag + availability columns are published empty/absent; when the
  chain starts filling them, #507/#509 get their sources with no code
  change (flag column is already OPTIONAL, dormant branch armed).
- The 15-day dated archive files per branch were not crawled; latest.csv
  is sufficient for the daily run.