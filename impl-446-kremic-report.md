# impl-446-kremic report — Ljekarna Kremić price-list adapter (#446)

Lane: impl-446-kremic · branch lane/impl-446-kremic · 2026-12-12

## Verdict

DONE. New chain `kremic` (Ljekarna Kremić) implemented red-first, registered,
measured live, all checks green. 40/40 proving tests pass; full suite
3,754 passed, 450 skipped.

## What was built

- `crawler/store/kremic.py` — `KremicCrawler(BaseCrawler)`:
  - CHAIN "kremic", SITE/BASE_URL https://www.ljekarna-kremic.hr,
    REQUEST_DELAY 1.0, USE_CHAIN_ID_FOR_INVALID_GTIN True,
    ANCHOR_PRICE_DATE None (per-row `sidrena_cijena_datum` wins).
  - Discovery: the publisher page `ljekarna_kremic.html` is fetched each run;
    the single `.csv` link is discovered dynamically (never pinned to the
    November sample). Foreign hosts, non-default ports, userinfo and path
    traversal are rejected. Missing or ambiguous (>1 different) discovery
    blocks the run. The `/cjenici/` directory answers 403 (no listing).
  - robots.txt fetched once per run through throttled base requests; the
    live file answers 404 (allow-all, RFC 9309, Aromatica convention); BOM
    stripped before parsing; fetch failures fail THIS run closed and leave
    the loaded flag unset (retryable on a later run); 403 fails closed.
  - CSV parsing: `parse_csv(content, delimiter=";")`, UTF-8 with BOM
    tolerance; `keep_row` filters `vrsta != "proizvod"` (case-insensitive;
    empty vrsta kept, Farmacia convention) and rejects missing/malformed/
    non-positive retail prices BEFORE the base unit_price fallback.
  - Branch metadata: three retail outlets per the parent DECISION — Nin,
    Posedarje, Privlaka. The Zadar V.Novaka 6 record is the chain's
    sjedište and gets NO store row. One shared chain-wide CSV is downloaded
    and parsed exactly once per run and distributed to all three outlets
    (independent item lists), the PharmAD #442 / ljekarna_sb #432 pattern.
  - Provenance (#581): source_file/source_url stamped from the actual
    download; published_date parsed from the file name's timestamp
    (20261117T091918 → 2026-11-17), never relabeled with the crawl date;
    a file name without a parsable timestamp keeps None.
  - Barcodes: valid GTINs preserved as published strings (incl. 126
    leading-zero UPC-A values); empty/invalid barkod → base synthesizes
    `kremic:<sifra>` (#416 pattern). No fraction parser, no invented
    promotion fields (the schema carries no special-form column).
- `tests/test_kremic.py` — 27 tests, all offline (every network path
  mocked); fixture `tests/fixtures/kremic/cjenik-prefix.csv` is the header
  plus six representative rows captured byte-for-byte from the live file
  (verified byte-identical to `evidence/impl-446-kremic/sample.csv`).
- Registration (the four shared registry files, pre-approved by the
  orchestrator) + `enrichment/stores.csv` rows 10691–10693 (above main max
  10680 and the #505 reservation 10681–10690, per the DECISION).

## Measured live (2026-12-12, via crawl_chain; evidence/impl-446-kremic/)

- robots.txt → HTTP 404 (evidence/impl-446-kremic/robots.txt).
- Publisher page → HTTP 200, exactly one CSV link (captured:
  evidence/impl-446-kremic/ljekarna_kremic.html).
- Sample CSV → HTTP 200, 755,892 bytes, 8,197 data rows
  (evidence/impl-446-kremic/sample.csv). Measured: 8,197 unique sifra, all
  vrsta "proizvod", 2,358 dostupno / 5,839 nedostupno, 5,185 blank units,
  4,230 valid GTINs, 85 internal barkod codes, 3,882 empty barkod, 126
  leading-zero barcodes, every row has an anchor price; no price contains
  "/" — matching the guide's measured sample.
- crawl_chain measurement (evidence/impl-446-kremic/scratch_counts_output.txt):
  stores=3, products=8,197, prices=24,591, 0 blocked. EXPECTED entry added
  as (3, 8_197, 24_591) — measured live, not derived by multiplying sample
  rows by outlet count (documented lower bound 1/1/1 beside it).
- Posedarje geocoding (DECISION's blocked item): census address
  "Ante Starčevića 13A" geocoded via the repo's self-hosted Nominatim and
  cross-checked against public Nominatim — both agree on 44.2122289 /
  15.4732364 (street level, quality "street"). Publisher variant (house
  number 3) and the Privlaka street-type variant recorded in
  evidence/impl-446-kremic/geocoding.md. Census addresses/coords used for
  Nin and Privlaka per the DECISION.

## Red-first proof

- RED: `evidence/impl-446-kremic/red-first.log` — tests failed before the
  adapter existed (ModuleNotFoundError: crawler.store.kremic).
- GREEN: `evidence/impl-446-kremic/pytest-green.txt` — proving command:
  `uv run --frozen python -B -m pytest -s -p no:cacheprovider
  --basetemp=/tmp/kremic-$$ -q tests/test_kremic.py tests/test_registry.py
  tests/test_chain_categories.py` → 40 passed.

## Luna FIX round 1 (2026-12-12)

Two review findings fixed red-first (regression tests written first, failed
against f97644ba, pass after; red evidence:
evidence/impl-446-kremic/red-fix-round1.log):

1. Publication date fail-closed: `_published_date_from_file_name` now
   documents the file-name timestamp as the publisher's explicit date field
   (the page publishes no date of its own, measured 2026-12-12), and the
   caller fails closed (CrawlerBlocked) when no parsable timestamp exists
   instead of silently stamping None. Query-string URLs keep their date
   (path-only parsing); percent-encoded file names are decoded before the
   date check.
2. Discovery hardening: `_is_chain_url` percent-decodes the path before the
   traversal check (a `/cjenici/%2e%2e/other.csv` link no longer evades it)
   and requires the decoded path to stay under `/cjenici/`; the CSV
   extension check also accepts percent-encoded extensions.

New regression tests (5): missing-date blocks, query-string date kept,
encoded extension discovered, `%2e%2e` traversal rejected, link outside
/cjenici/ rejected. Proving command after the fix: 44 passed
(test_kremic.py 31 + registry/categories).

## Deviations / notes

- Owned-files scope: the brief listed only kremic.py + test_kremic.py +
  report + evidence, but test_registry.py (in the proving command) enforces
  that every adapter file under crawler/store/ is registered in CRAWLERS,
  CHAIN_CATEGORIES and CHAIN_DISPLAY_NAMES, and daily.py refuses to run a
  chain without an EXPECTED entry. The orchestrator pre-approved the four
  registry files; `enrichment/stores.csv` rows are required by
  get_mapped_store and the DECISION's store-ID instruction (ids above main
  max), so they were added too (3 additive rows, no existing row touched).
- Rebased onto gh/main (9e6005a0) before any registration edits, per the
  orchestrator's guidance; rebase was clean.
- The site answers any User-Agent (measured); the adapter still sends a
  descriptive UA (BigBang/Farmacia pattern).
- Politeness: ≥1 s between requests (REQUEST_DELAY 1.0); manual evidence
  fetches were spaced ≥1.2 s; only 4 polite requests total were made to
  the host during development plus the two crawl_chain runs.

## Rollback

Single additive change; rollback = revert the merge commit (or
`git revert` on main). No DB schema, production or census changes.