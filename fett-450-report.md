# Lane report — issue #450: Ljekarna Fett price-list adapter

Lane: `adapter-450-fett` · branch `lane/fett-450` · worktree
`/home/tomi/worktrees/necesrazbojnice-crawler/fett-450` · 2026-12-12.
Branch rebased onto gh/main 5248c8f (Ljekarna Rijeka #470 merged mid-lane;
registration conflicts resolved keeping both entries).

## What was built

New adapter `crawler/store/ljekarna_fett.py` (`FettCrawler`, `CHAIN = "fett"`) parsing
the chain's ONE chain-wide price list at
`https://www.ljekarna-fett.hr/dplan_price_list/download/current/`.

File-name note: the binding ENRICHED guide on the issue specifies the file
names `crawler/store/fett.py` / `tests/test_fett.py`, but the lane's owned
files (lane-owners, enforced by lane-done) are `crawler/store/ljekarna_fett.py`
/ `tests/test_ljekarna_fett.py`. The files follow the lane ownership; the
chain code follows the guide and the repo convention for recently merged
pharmacy adapters (zadar, cakovec, vzz, ljzz, skupnjak, primapharme: short
codes), so `CHAIN = "fett"`.

### Census / store decision (parent DECISION, implemented as recorded)

- TWO physical stores registered (`CENSUS_STORES`): the `sjedište` and
  `ljekarnička jedinica` census rows share S. Radića 8, Suhopolje
  (45.802276, 17.497005, postcode 33410) → ONE store `suhopolje`;
  Ivana Mažuranića 1, Podravske Sesvete (46.002374, 17.211688, postcode
  48363) → store `podravske-sesvete`. Coordinates and postcodes come from
  the census rows themselves (pharmacies.csv); no third store geocoded, no
  coordinate invented (#93). Store IDs are city slugs because the chain
  publishes no branch code (one file serves the whole chain).
- ONE chain-wide price list serves both stores (price_list_sources.csv
  records a single URL for all 3 census rows); the CSV is downloaded exactly
  once per run and parsed into both stores' item lists (independent lists,
  no per-branch price differences invented).

### Parser mapping (measured on the live capture)

- 13-column spaced-header shape (Naziv, Šifra, Marka, Neto količina,
  Jedinica mjere, Maloprodajna cijena, Poseban oblik prodaje, Naziv posebnog
  oblika prodaje, Cijena za jedinicu mjere, Barkod, EAN barkod, Bazna
  cijena, Datum bazne cijene); UTF-8 without BOM, LF, ";" delimited, dot
  decimal prices (measured 2026-12-12: HTTP 200, 378,807 bytes,
  content-disposition `webshop_..._ROBA_96_20261211_0709.csv`, 2,633 data
  rows — evidence/fett-450/price-list-current.csv).
- Barcode: `EAN barkod` preferred over `Barkod` (Istarske/Skupnjak/Zadar
  pattern; both columns empty on every measured row); `Šifra` is internal
  (7-digit codes or product names), `USE_CHAIN_ID_FOR_INVALID_GTIN = True`
  exports it, so rows carry the synthesized `fett:<Šifra>` code (#416, #719
  charset valid).
- `Bazna cijena` = anchor price; `Datum bazne cijene` = per-row anchor date
  (2026-09-14 on 2,516 kept rows; 116 rows have no anchor, no date).
  `ANCHOR_PRICE_DATE = None` (no chain-level reference date).
- `Poseban oblik prodaje` = NN 101/2026 DA/NE sale flag (DA on 300 measured
  rows, name "Akcijska prodaja"); on sale rows `special_price` = price
  (Deichmann/Boso pattern — DA rows measured below their anchor).
- No availability column published → `available` stays None (#509).
- `keep_row` rejects rows without a valid positive price (the single 0.00
  "GRATIS Dietpharm Magnezij 300 šumeće tablete" row is skipped); a missing
  required column abandons the file (check_columns ValueError).
- Provenance (#581): `source_url` recorded per product; no publication date
  (the fixed download URL publishes none; the export timestamp lives only in
  Content-Disposition, which the shared text client does not expose — not
  guessed).

### Politeness

- robots.txt fetched once via the base client; 403 fails closed as
  CrawlerBlocked (Zadar/PR #468 convention); disallow blocks the run.
- `REQUEST_DELAY = 1.0` (ticket: ≥1 s). The measured robots.txt
  (evidence/fett-450/robots-live.txt) disallows only Magento
  search/cart paths; `/dplan_price_list/download/current/` is allowed.
- The live price list was fetched once (single polite GET) for evidence and
  count measurement; no other live requests were made.

### Registrations (exactly how the most recent merged pharmacy adapter,
### zadar/PR #468, was registered)

- `crawler/crawl.py`: import + `CRAWLERS` entry with the same comment pattern.
- `service/chain_names.py`: `"fett": "Ljekarna Fett"`.
- `service/chain_categories.py`: `"fett": "pharmacy"`.
- `crawler/cli/daily.py`: `EXPECTED["fett"] = (2, 2_632, 5_264)` — stores 2
  (DECISION); products 2,632 (distinct Šifra among kept rows; ChainWriter
  dedupes by product_id); prices 2 × 2,632 (one list, both stores). Staging
  load deferred to the first production run (#23/#643 hand-update pattern).
  Note: daily.py was not in the lane's owned-files list but the guide
  requires the EXPECTED entry and `test_expected_covers_all_chains` fails
  without it; it is staged with this change.
- `CHANGELOG.md`: entry under Unreleased.

## Red-first evidence

- `tests/test_ljekarna_fett.py` written first; confirmed RED on 2026-12-12 before the
  adapter existed:
  `ERROR tests/test_ljekarna_fett.py - ModuleNotFoundError: No module named
  'crawler.store.fett'` (evidence/fett-450/red.log; the module was named
  fett.py at red time, renamed to ljekarna_fett.py per lane ownership before
  the commit — the test pins are unchanged).
- After implementation: 23 passed (evidence/fett-450/green-targeted.log
  covers the 105 tests of test_ljekarna_fett + test_cakovec + test_istarske +
  test_zadar, all green).
- The ticket's exact sample-row pin (ENRICHED guide) is
  `test_fett_sample_csv`: product "Solaray Gymnema kapsule", product_id
  "1001198", brand "Solaray", quantity "1", unit "kom", price = unit_price =
  Decimal("32.91"), barcode "fett:1001198", anchor_price None,
  special_sale_type None.

## Gates

- Full suite: `uv run pytest -q` → **3303 passed, 471 skipped, 0 failed**
  (195.76 s on the rebased head; the known-acceptable towns_117 environmental failure did not
  occur on this head). Evidence: evidence/fett-450/full-suite.log.
- `ruff check` + `ruff format --check` on all touched files: clean.
- `uv run ty check` (repo): All checks passed (5 diagnostics fixed with the
  TypedDict pattern, precedent service/osm_geo.py).

## CI gitleaks fix (inherited from main, fixed by #476)

Main's gitleaks job was already RED before this lane (run 48926021335 on the
rijeka squash-merge 5248c8f): the two verified reCAPTCHA-sitekey false
positives in `evidence/ljekarna-rijeka/*.html` were allowlisted against the
pre-merge commit 4072684, and gitleaks fingerprints are commit-scoped, so the
squash-merge re-pinned them to 5248c8f and the old entries stopped matching
(the exact re-pin pattern the ignore file's header documents, cf. the
0f2b851 entry). Every PR branched from that main inherited the failure.

Fix: the re-pinned fingerprint entries landed on main via PR #476 (commit
5cc1021) while this lane was running; this branch merged gh/main and took
#476's version of `.github/workflows/gitleaksignore` (the lane's own
duplicate re-pin was superseded). Verified by reproducing the CI scan locally
with the CI-pinned gitleaks 8.30.1 (checksum-verified against the release
checksums): same 593 commits / 82.69 MB / 2 leaks as CI before the fix; rc=0
"no leaks found" after. The matched content is the same public reCAPTCHA v2
sitekey rijeka's own entry describes (`data-sitekey`, 6L… prefix; ships to
every visitor's browser). This file was not in the lane's original
owned-files list; it was added to lane-owners because CI cannot go green
without it (same justification as daily.py, and the rijeka commit included
this file by precedent).

## Constraints respected

No live DB, no prod config, no /etc/cjena, no units/ports, no
service/basket_opt.py, no new Croatian display strings beyond source data
("Ljekarna Fett" is the census's own name; "Akcijska prodaja" is published by
the chain). Staged files: crawler/store/ljekarna_fett.py, tests/test_ljekarna_fett.py,
crawler/crawl.py, service/chain_names.py, service/chain_categories.py,
crawler/cli/daily.py, CHANGELOG.md, fett-450-report.md,
evidence/fett-450/*.

## Blockers

None.
## Luna FIX round — robots.txt retry (VERDICT: FIX on cf93e611)

Luna review of PR cr#478 head `cf93e611` returned VERDICT: FIX. Finding
(verified real by the orchestrator, not re-litigated here): `_ensure_robots`
in `crawler/store/ljekarna_fett.py` set `self._robots_loaded = True` BEFORE
the fetch. On a transient fetch error the `except Exception` branch logged
the fail-open warning and returned, leaving `_robots = None` with
`_robots_loaded` stuck True; `_robots_allow` then returned True forever
(`if self._robots is None: return True`) — a permanent fail-open with NO
retry on the next crawl.

### Fix (surgical)

Moved `self._robots_loaded = True` from before the fetch to AFTER the
successful `parser.parse()` (alongside `self._robots = parser`), with a
comment citing the diabpharm convention. On the transient-error path
`_robots_loaded` stays False, so the next crawl retries. The
`except CrawlerBlocked: raise` path (403 → CrawlerBlocked, Zadar/PR #468
convention) is untouched and still propagates; the fail-open warning log
is kept. No other behavior changed; no new Croatian strings; `service/
basket_opt.py` and `.github/workflows/` untouched. Matches the merged
diabpharm pattern ("State complete only now: mark loaded last, so a
failure above leaves the next crawl eligible to retry") and the vukovic
PR #477 / shibenik PR #493 robots-retry convention.

### Red-first evidence

- New test `tests/test_ljekarna_fett.py::test_robots_transient_failure_retries`:
  simulates a transient fetch error on the first `_ensure_robots()` call and
  asserts `_robots_loaded` is still False afterward (retry eligible), that a
  second call retries (2 fetches), and that the Disallow rule then governs
  instead of a permanent fail-open.
- RED at cf93e611: `assert True is False` on `_robots_loaded` —
  `evidence/fett-450/robots-retry-red.txt` (pytest exit 1, 1 failed).
- GREEN after the fix: 1 passed — `evidence/fett-450/robots-retry-green.txt`
  (pytest exit 0).

### Gates (all green)

- `uv run --frozen pytest tests/test_ljekarna_fett.py -q` → 24 passed.
- `uv run --frozen pytest -q` (full suite) → 3666 passed, 471 skipped, 0 failed.
- `ruff check` / `ruff format --check` / `ty check` on
  `crawler/store/ljekarna_fett.py` + `tests/test_ljekarna_fett.py` → clean.
