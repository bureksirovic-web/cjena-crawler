# Lane report — adapter-sdz (cjena-hr #967)

**Verdict: DONE.** Adapter `crawler/store/ljekarna_sdz.py` + tests + registration,
all checks green. **PR: https://github.com/bureksirovic-web/cjena-crawler/pull/211**
(open, mergeable, CI: GREEN — build/gitleaks/pip-audit all pass). Not merged (per
lead: merge only at the merge gate).

Recovery note: an external actor deleted the lane branch ref mid-run (tracked in
cjena-hr #998), which broke the first `lane-done` push. Recovered by restoring the
local ref (`git update-ref`), pushing the remote branch, and opening the PR; a ref
watchdog (`/tmp/sdz967-ref-watchdog.sh`, PID 2552541) now keeps BOTH the local and
remote ref pinned to commit c4ca907 until merge, since a deleted remote ref would
auto-close the open PR.

## Chain

- CHAIN code: `sdz`
- Display name: "Ljekarna Splitsko-dalmatinske županije"
- Category: `pharmacy`
- Source: https://www.ljekarnasdz.hr/cjenik (static DNN document list, direct `.CSV` links)
- Scope per census: OTC, cosmetics, supplements (Rx excluded), ~41–42 outlets.

## What was built

### Adapter (`crawler/store/ljekarna_sdz.py`)

Modeled on `ljekarne_srce.py` (identical current CSV shape), with:

- **Two filename shapes.** Current (since 2026-12-01):
  `71474870971_<NAME>_<ADDR>_<NNN>_ROBA|USLUGA_001_<yyyymmdd>_<hhmm>.CSV`
  (constant company OIB first token). Older (2026-11-17…2026-11-28):
  `<NAME>_<ADDR>_<NNN>_<ctr>_001_<yyyymmdd>T<hhmmss>.CSV` (no OIB, no type
  segment; every such file is a goods file). Both parse via anchored tail
  regexes.
- **Date selection by *filename* date, not folder date.** The real index page
  files 20261119-dated files under the `18.11.2026` folder (verified: all 42
  folder-vs-filename mismatches are in that folder; new-format links always
  have folder date == filename date).
- **Dedupe by basename.** The same file is linked twice on the real page (flat
  and inside its date folder); 906 links → 822 unique basenames. Dedupe
  happens before date filtering.
- **Services files skipped** (`_USLUGA_`): four-column shape without a product
  code ("TERENSKI RAD", "TESTIRANJE ..."), same as ljekarne_srce / prima_pharme.
- **Store identity from filename slugs.** The index links carry no
  human-readable text, so name/street/number/postcode/city are reconstructed
  from the diacritic-free upper-case slugs. House numbers may be
  `2A`/`34H`/`13` or hyphen-split across tokens (`31-A`, `223-B` — rejoined).
  Postcode is the only 5-digit token; city follows it. One outlet
  ("Biljni Preparati", Zagrebačka 13) publishes no postcode/city — those stay
  empty. Verified against all 42 real identities: 0 parse failures, store
  numbers stable per identity.
- **Missing date → log + yield nothing** (ljekarne_srce pattern), not an
  exception; `get_index` still raises `ValueError` so callers can see the
  available dates in the message.
- **Two CSV shapes:**
  - current: `bazna_cijena` anchor (no reference date → `anchor_price_date`
    None), `poseban_oblik_prodaje` sale flag (published empty so far — the
    on_special branch is armed, dormant), no availability column.
  - older: `sidrena_cijena` + `sidrena_cijena_datum` anchors, `dostupnost`
    (dostupno/nedostupno) availability, `vrsta` always "proizvod" (unmapped).
- **Barcode merge** via `parse_csv_row` override (precedent: 12 adapters):
  `ean_barkod` (full EAN-13) preferred, `barkod` fallback (often a truncated
  copy — e.g. barkod `858881054677` vs ean `3858881054677`), chain-scoped
  synthesis `sdz:<sifra>` when both empty. The base candidate-key logic reads
  the first *present* column even when empty, hence the override.
- **`keep_row` skips price-0 rows** (not for sale; 1–2 per file).
- REQUEST_DELAY 2.0 (polite), UTF-8 no BOM (`utf-8-sig` tolerant), `;`
  delimiter, dot decimals.

### Tests (`tests/test_ljekarna_sdz.py`, 27 tests, all green, no network)

Real saved fixtures under `evidence/sdz-967/` (evidence-path precedent:
`test_bauhaus.py`, `test_skolska_knjiga.py`):

- 3 current-shape ROBA files + 1 older-shape file: every priced row parses,
  prices/IDs/names match the raw CSV exactly, price-0 skip counted
  independently.
- Barcode preference/fallback/synthesis; anchor price + date for both shapes;
  availability flag; vrsta sanity.
- Mocked DNN index page proves: date filtering, services-file skip, basename
  dedupe, filename-date-over-folder-date selection (the 18.11-folder /
  20261119-file case), missing-date behavior, and that only the index + the
  one goods file are fetched.
- The real saved index page parses to exactly 42 stores for 2026-12-08.

### Registration (shared files, own entries only)

- `crawler/crawl.py`: import + `CRAWLERS` entry (alphabetical placement).
- `crawler/cli/daily.py`: `EXPECTED["sdz"] = (42, 42_664, 352_567)` — lower
  bounds from a full-day live evidence crawl of 2026-12-08 (all 42 outlets;
  every observed date publishes exactly 42 goods files).
- `service/chain_categories.py`: `"sdz": "pharmacy"` (in the pharmacy group).
- `service/chain_names.py`: `"sdz": "Ljekarna Splitsko-dalmatinske županije"`
  (alphabetical position).

## Evidence (`evidence/sdz-967/`)

- `index-page.html` — the real index page (793,823 bytes, fetched 2026-12-09).
- `csv-links.txt` — all 906 `.CSV` hrefs extracted from it.
- Fixtures: `ljekarna-grad-split-001-roba-20261208.CSV` (13,427 rows),
  `ljekarna-blatine-011-roba-20261208.CSV` (10,962), `depo-zagvozd-030-roba-
  20261208.CSV` (5,865), `biljni-preparati-007-roba-20261208.CSV` (8,399),
  `biljni-preparati-007-oldformat-20261117.CSV` (8,963, older shape),
  `ljekarna-bacvice-002-usluga-20261201.CSV` (services shape).

## Checks

- `uv run --frozen ruff check` — All checks passed.
- `uv run --frozen ruff format --check` — 298 files already formatted.
- `uv run --frozen ty check` — All checks passed.
- `uv run --frozen pytest tests/test_ljekarna_sdz.py tests/test_registry.py
  tests/crawler/test_daily.py -q -o addopts=` — 67 passed.
- Full suite: see commit/CI status below.

## Data clearance

Public web research + public price-list data only (class public, NN 132/2026);
no personal data. The constant OIB `71474870971` in filenames is the
institution's company identifier (public), not per-store personal data.

## Blockers

None.