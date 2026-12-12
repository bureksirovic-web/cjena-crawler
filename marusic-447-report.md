# marusic-447 report — Ljekarna Marušić adapter (issue #447)

## What was added

- `crawler/store/marusic.py` — `MarusicCrawler(BaseCrawler)`, `CHAIN = "marusic"`.
  Crawls the chain's NN 101/2026 `<Cjenik>`/`<Artikl>` XML price lists on
  `ljekarna-marusic.s3.amazonaws.com/media/cjenici/`, discovered via the
  archive page `www.ljekarna-marusic.hr/cjenik/`.
- Registration (additive, 4 shared files): `crawler/crawl.py`,
  `crawler/cli/daily.py` (EXPECTED), `service/chain_names.py`,
  `service/chain_categories.py`.
- `enrichment/stores.csv` rows 10673/10674 — the chain's two physical
  publish locations (branch 01 IV Maksimirsko naselje 21, branch 02 Fallerovo
  šetalište 44), with census-OSM coordinates, none invented (#93).
- `tests/test_marusic.py` — 27 offline tests, all fixture rows verbatim
  copies of the live capture (no invented prices/EANs/dates); HTTP mocked.
- Evidence: raw capture under `evidence/marusic/`; red/green logs, mutation
  matrix and live-run log under `evidence/marusic-447/`.

## Data rules honoured

- Offline proving from census samples only; fixture rows are immutable copies
  of the real captured sample (`evidence/marusic/census-sample.txt` is a
  byte-exact prefix of the live store-02 file).
- Politeness: `REQUEST_DELAY = 1.0` (>= 1.0 required); robots.txt consulted
  per origin fail-closed (403/unreachable block; the site's 404 and S3's
  AccessDenied 403 for a missing object are measured "no rules" states);
  foreign-host links and path traversal rejected; incomplete download ->
  `CrawlerBlocked` (Čakovec rule).
- Live capture is legitimate verification: DNS resolves on this rig.

## Measured EXPECTED (never invented)

`EXPECTED["marusic"] = (2, 14_397, 16_338)` — measured 2026-12-12 via
`crawl_chain("marusic", date, tmpdir)`: both branch files parsed, 2 rows
dropped for empty `SifraArtikla` (store 01). Evidence:
`evidence/marusic-447/scratch_counts_output.txt` and
`evidence/marusic-447/live-run.txt` (fresh run: 2 stores, 14397 products,
16338 prices, complete=True).

## Red-first and mutation testing

- Red: `evidence/marusic-447/red.log` / `pytest-red.txt` — collection
  `ModuleNotFoundError: No module named 'crawler.store.marusic'` before the
  adapter existed.
- Green: 27 marusic tests pass; full suite green (counts below).
- Mutation matrix: 16/16 mutants caught
  (`evidence/marusic-447/mutation-matrix.txt`). Each mutant removes a guard
  (unit-price split, foreign-host guard, path-traversal guard, Usluga filter,
  future-date filter, robots 403 fail-closed, S3 missing-object tolerance,
  S3 disallow check, EAN preference, barkod passthrough, invalid-GTIN
  synthesis, sale flag, per-row anchor date, download-failure blocked, empty
  file blocked, robots-unreachable fail-closed) and the targeted test fails.

## Checks (all green before commit)

- `uv sync --frozen` OK; `uv run pytest -q -o addopts=` full suite (counts in
  the commit message / lead report); `uv run ruff check` clean;
  `uv run ruff format --check` clean; `uv run ty check` clean.

## Deviations and deferred items

- Geocoding IS implemented for marusic (real census-OSM coords in
  `enrichment/stores.csv`); the remaining acceptance criteria — "stores
  geocoded" pipeline refresh and staging load — are deferred to #464 (same
  as lepes/talan/vukovic).
- CHANGELOG.md entry included (lead-approved scope extension).
- `store_type` set to `"pharmacy"` at chain level (lepes precedent), since
  the enrichment map is appended in #464 and carries no type yet.
- Barcode handling hands the raw `Barkod` to the base, where
  `USE_CHAIN_ID_FOR_INVALID_GTIN` clears non-GTIN values and empty barcodes
  are synthesised as `marusic:<sifra>` — behaviour identical to the
  #416/istarske pattern, with the base guard load-bearing.