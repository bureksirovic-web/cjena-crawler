# Lane report — dvorzak-443

**Issue:** bureksirovic-web/necesrazbojnice-crawler#443 — new store adapter for
ljekarne-dvorzak.hr pharmacy price lists (chain "Ljekarne Dvoržak", 5 pharmacies
in census). This chain publishes **XML** price lists (not CSV).

**Branch:** `lane/dvorzak-443` (base main @ `5127d8fee3cdbd6f0bf6b3a0da2f7b5e3e658e27`).
**Worktree:** `/home/tomi/worktrees/necesrazbojnice-crawler/dvorzak-443`.

## What was built

A new XML store adapter, `crawler/store/dvorzak.py`, class `DvorzakCrawler(BaseCrawler)`,
`CHAIN = "dvorzak"`. It follows the XML-parsing pattern of the cited references
(`crawler/store/istarske.py:159-219,381-439`, `crawler/store/gljz.py:119-257`, and the
XML adapters `prima_pharme.py` / `gljz.py`), reusing `crawler/store/base.py` helpers
(`parse_price`, `fix_product_data`, `parse_xml_product`, `check_xml_columns`,
`_xml_text`, `_throttle`/`_with_retry`, `parse_anchor_date`).

Key implementation points (all per the binding ENRICHED guide):

- **Daily links discovered from publisher HTML.** `INDEX_URL` is the archive page
  `https://www.ljekarne-dvorzak.hr/arhiva-cjenika/`; `parse_index` selects the
  requested-date `ROBA` files from the linked `.xml` hrefs. Stale or duplicate
  editions are rejected: a branch with several files for the date keeps the one
  published last (by the file-name time). Off-chain hosts are skipped before fetch
  (the `istarske.py` ALLOWED_HOSTS pattern, Luna review PR #210; the guard is now
  pinned by a test whose off-chain link carries a well-formed file name, PR #485
  review S2-2). Links whose path carries ".." traversal segments are rejected before
  fetching (the vzz.py pattern, PR #485 review S3-1): urljoin folds them onto the
  chain host, and the folded form would otherwise pass the host and filename checks.
- **Branch identifier and date parsed from the published file name.** The file name
  `21981372220_003_SLAVENSKOG610000ZAGREBHRVATSKA_002_ROBA_0009_20261211_0700.xml`
  is matched by `FILE_PATTERN`: company OIB, **branch code `"003"` preserved with
  leading zeros**, an unbroken address blob, goods-list number, the `ROBA` type, a
  sequence number, and the publication date + time. The address blob
  (`SLAVENSKOG610000ZAGREBHRVATSKA`) is split by `ADDRESS_PATTERN` into street,
  house number, five-digit postcode and city, cross-checked against the census
  address "Slavenskog 6, 10000 Zagreb". The adapter uses only the final file
  name segment, which the site publishes un-encoded; the directory segment
  (`3%20-%20Zagreb%20Pre%C4%8Dko`) is used as published — the adapter performs
  **no percent-decoding** (PR #485 review S3-2: the earlier wording "percent-encoded
  paths are decoded" overstated the code; the test `test_percent_encoded_path_is_decodable`
  is a property assertion on the census URL string, not adapter behavior).
- **Field mapping** (chain's own tag names): `ID`→product_id, `Barkod`→barcode,
  `Naziv`→product, `JedinicaMjere`→unit, `MPC`→price, `Raspolozivo`→available
  (DA/NE), `SidrenaMPC`→anchor_price, `DatumSidreneCijene`→anchor_price_date.
  The chain publishes no unit price, so the base price = unit-price fallback
  applies.
- **ISO timestamp normalization.** `DatumSidreneCijene` is published as an ISO
  timestamp (`2026-09-10T00:00:00`); `fix_product_data` normalizes it to the date
  part before the base `parse_anchor_date` runs.
- **`USE_CHAIN_ID_FOR_INVALID_GTIN = True`** per #416: a non-GTIN `Barkod` is
  replaced by the `dvorzak:<ID>` synthesis.
- **Politeness.** `REQUEST_DELAY = 2.0` (≥1 s between every request, retries
  included, via the base `_with_retry` pacing). robots.txt is fetched before any
  page or price list is fetched (RFC 9309, the lepes.py pattern, PR #485 review
  F1/S2-1): a disallowed URL raises `CrawlerBlocked`; a 404 robots.txt means "no
  rules" (allow all); 403, 429, 5xx and network errors fail closed. The
  robots.txt is fetched once per host.
- **Provenance (#581).** Each product carries `published_date` (from the file
  name), `source_url` and `source_file`. Never guessed.
- **Census reconciliation.** The 5 census records are reconciliation candidates;
  unmatched branches are reported (the crawler yields only branches that actually
  publish a file for the date) and actual priced coverage is measured from the
  published files, not the census count.

### Registered (additive, minimal — see collision note)

- `crawler/crawl.py`: one import line + one `CRAWLERS` entry.
- `crawler/cli/daily.py`: one `EXPECTED["dvorzak"]` entry.
- `service/chain_names.py`: `CHAIN_DISPLAY_NAMES["dvorzak"] = "Ljekarne Dvoržak"`.
- `service/chain_categories.py`: `CHAIN_CATEGORIES["dvorzak"] = "pharmacy"`.

### Fixture / evidence

- `tests/fixtures/dvorzak/precko-20261211.xml` — closed `Cjenik/Artikal` fixture.
  Built **only** from real captured values (no invented prices/EANs/dates): the
  census 2 KB range-fetch capture (`verify/samples/ljekarne-dvorzak.hr.txt`) is
  truncated mid-element at `<N`, and the `verify/verify.json` head excerpt ends at
  `<SidrenaMPC>60.75000`. The fixture closes the document using only values from
  those two real captures (`Naziv`, `Raspolozivo`, and the `SidrenaMPC` prefix from
  verify.json). The raw capture is preserved at
  `evidence/dvorzak/sample-raw-capture.txt`.
- `evidence/dvorzak/sample.xml` — same closed sample for reference.

## Red → green evidence

- **RED:** `evidence/dvorzak-443/red.log`. Captured at revision
  `5127d8fee3cdbd6f0bf6b3a0da2f7b5e3e658e27` (base main, before the adapter). The
  new test module failed to import (`ModuleNotFoundError: No module named
  'crawler.store.dvorzak'`), i.e. red for the right reason.
- **GREEN:** `evidence/dvorzak-443/green.log`. Captured at base revision
  `5127d8fee3cdbd6f0bf6b3a0da2f7b5e3e658e27` with the lane changes in the working
  tree (uncommitted at capture time). Results:
  - `uv run pytest tests/test_dvorzak.py -v` → **16 passed**.
  - `uv run ruff check` → All checks passed.
  - `uv run ruff format --check` → 406 files already formatted.
  - `uv run ty check` → All checks passed.
  - `uv run pytest -q` (full suite) → **1 failed, 2893 passed, 470 skipped**.

### The one full-suite failure is pre-existing (not this lane)

`tests/test_towns_117_fix.py::test_fixed_csv_is_a_pure_reorder_of_the_original`
fails. It is **pre-existing data drift**, not caused by this lane:

- Verified by stashing all lane changes and re-running on a clean tree at
  `5127d8f` — the same test fails identically.
- Root cause: the external live register
  `/home/tomi/Research/jobs/2026-12-06-cjena-hr/data/towns.csv` (mtime 2026-12-10)
  gained an additive `status` column (values: 6788 empty, 1 `retired`) on top of
  the already-tolerated additive `non_spatial` column. The test (last touched by
  `5c67d3d`, "tolerate additive 'non_spatial' column (#256)") asserts
  `set(extra) <= {"non_spatial"}`, so the new `status` column trips it.
- The task brief stated "main fixed the towns_117 failure"; against the current
  live-register state it is not fixed. The fix would be to tolerate `status` the
  same way `non_spatial` is tolerated — but `tests/test_towns_117_fix.py` is not in
  this lane's owned files, so it is **deferred** (see below). This lane's own
  tests are fully green; the branch is as green as main.

## Check results summary

| Check | Result |
|---|---|
| `uv sync --frozen` | OK (own `.venv`) |
| `uv run pytest tests/test_dvorzak.py -v` | 16 passed |
| `uv run ruff check` | All checks passed |
| `uv run ruff format --check` | 406 files already formatted |
| `uv run ty check` | All checks passed |
| `uv run pytest -q` (full suite) | 1 failed (pre-existing towns_117), 2893 passed, 470 skipped |

## Shared-file collision note

Parallel lanes (#429/#445/#449/#448) also edit `crawler/crawl.py`,
`crawler/cli/daily.py`, `service/chain_names.py`, `service/chain_categories.py`.
All four edits in this lane are **additive and minimal** — a single import line, a
single `CRAWLERS` entry, a single `EXPECTED` entry, and one line each in the two
service dicts. `git diff --stat` shows **14 insertions, 0 deletions** across the
four shared files; no existing line was reformatted or reordered. Merge conflicts
in these four files are expected and are resolved by the orchestrator at merge
time; this lane did not coordinate with the other lanes.

## Deferred items (not owned by this lane)

- **`enrichment/stores.csv`** — the guide mentions appending verified branch
  addresses/coordinates keyed by publisher code, but this lane does not own the
  file. **Deferred.** Geocoding/stores.csv and the staging load are deferred; the
  census count of 5 is not a download target.
- **`CHANGELOG.md`** — the guide mentions an Unreleased entry, but this lane does
  not own the file. **Deferred.**
- **`tests/test_towns_117_fix.py`** — the pre-existing towns_117 data-drift fix
  (tolerate the additive `status` column). Not owned by this lane. **Deferred**;
  recommend a follow-up lane or orchestrator action.

## PR status: HELD

The team's open-PR cap is ≤2. At finish time `gh pr list --state open` showed 7
open PRs (#462, #461, #426, #422, #414, #412, #394) — well above the cap, and Team
F already has #426 and #461 using the 2 slots. Per the brief, this lane **pushed
the branch but did NOT open a PR**:

- `git push -u gh lane/dvorzak-443` (branch pushed).
- **PR held for a team slot.** `~/bin/lane-done` was not run (it would open a PR).
- No `gh issue close` was run.

## Blockers

- **No external DNS.** This rig cannot resolve `ljekarne-dvorzak.hr`, so the daily
  links and full-chain priced coverage could not be verified against the live
  site. The offline fixture (built from the real census capture) stands in for the
  network path; the index/network paths are mocked in tests. Full-chain counts in
  `EXPECTED["dvorzak"]` are a documented lower bound from the offline sample and
  must be hand-updated after the first full run (#23, #643 pattern).
- **Pre-existing towns_117 failure** (data drift, see above) keeps the full suite
  at 1 failure. Not this lane's regression; fix deferred (file not owned).
- **Branch-code collapse is unobservable without DNS (PR #485 review F5).** The
  `parse_index` "best file per branch" dict is keyed by the bare branch code; the
  lepes #448 precedent (same base, PR #467 review S2-1) shows two physical
  locations can share one branch id and collapse into one entry, silently dropping
  one location's price list. The census maps all 5 dvorzak rows to distinct branch
  codes, but the rig cannot resolve ljekarne-dvorzak.hr to confirm the live shape.
  Watched after the first full run; the orchestrator files the tracker issue
  separately (remedy if a branch id repeats at distinct addresses: key by
  oib+branch+address blob, the lepes fix).

## Data clearance

Public price-list data (NN 132/2026), class public, ruling owner Tomi 11.12
(census request). No credentials, no client/member data.
## Review round 1 fixes (PR #485 adversarial review, 2026-12-12)

The separate-lane adversarial review of PR #485 (`/tmp/review-485/review-485-report.md`)
returned REQUEST-CHANGES: 0 S1, 2 S2, 3 S3. All five findings are addressed below.
Red-first evidence for each fix is in `evidence/dvorzak-443/`.

### F1 (S2) — robots.txt fail-closed gate was absent

- **Finding:** the gate claimed by the PR body AC1 and the CHANGELOG was absent from
  `crawler/store/dvorzak.py` (`grep -c robots` = 0); the sibling `crawler/store/lepes.py`
  (in this PR's own base) implements exactly that gate.
- **Fix:** ported the lepes.py pattern into dvorzak.py: `_load_robots` (fetches
  `<scheme>://<host>/robots.txt` once per host, cached), `_robots_allows`,
  `fetch_polite` (text) and `fetch_binary_polite` (binary). Posture (RFC 9309):
  403 (base `BLOCKED_STATUS` → `CrawlerBlocked`), 429 and 5xx → fail closed
  (`CrawlerBlocked`); network errors → fail closed; 404 → "no rules", allow all;
  a Disallow rule matching a URL → `CrawlerBlocked` and the file is skipped.
  `get_index` and `iter_stores` now fetch through the gate; `iter_stores` sets the
  blocked flag and re-raises `CrawlerBlocked` on a robots refusal (chain incomplete,
  the lepes/base contract).
- **Red:** `evidence/dvorzak-443/red-f1.log` — the 8 new robots tests fail with
  `AttributeError` (gate absent); 16 pre-existing tests pass.
- **Green:** `evidence/dvorzak-443/green-f1.log` — 24 passed.
- **Mutation:** `_robots_allows` weakened to `return True` → **CAUGHT**: 7 of the 8
  robots tests fail (`evidence/dvorzak-443/mutation-f1.log`). The 404 test passes
  trivially (with or without the gate, "no rules" is the same posture); the other
  seven pin the gate.

### F2 (S2) — foreign-host guard survived mutation (untested claimed guard)

- **Finding:** the existing off-chain test link had a MALFORMED filename
  (`SOME_10000_SOMEHRVATSKA` breaks the `address_\d+_ROBA_` grammar), so `FILE_PATTERN`
  rejected it before the host check ran; the `_is_chain_url` mutant survived.
- **Fix (test only):** the off-chain sibling now carries a WELL-FORMED filename
  (`21981372220_004_ZAGREB10000ZAGREBHRVATSKA_002_ROBA_0001_20261211_0700.xml`), so
  the host check is the only reason it is skipped. No adapter change.
- **Red:** `evidence/dvorzak-443/red-f2.log` — with the host check weakened to
  `return True`, the full module still passes (24 passed): the mutant SURVIVES.
- **Green + mutation:** `evidence/dvorzak-443/mutation-f2.log` — the SAME mutant, run
  against the fixed test, now FAILS `test_parse_index_selects_requested_date_latest_per_branch`
  (the off-chain link would be accepted as a second entry); restoring the guard →
  `evidence/dvorzak-443/green-f2.log` — 24 passed.

### F3 (S3) — "traversal rejection" claim overstated

- **Finding:** `../../etc/<well-formed>.xml` hrefs are urljoin-folded onto the chain
  host and ACCEPTED (probe: 2 entries), not rejected; no host escape, but the claim
  overstated the bytes.
- **Fix:** explicit `".."` rejection on the raw href path, the vzz.py idiom
  (`crawler/store/vzz.py:319`): `if ".." in urlsplit(href).path.split("/")` → skip,
  checked before the folded URL is trusted. The report wording above is corrected to
  match (rejection, not folding-acceptance).
- **Red:** `evidence/dvorzak-443/red-f3.log` — the probe shows the traversal link
  accepted (2 entries); the new test fails before the fix.
- **Green:** `evidence/dvorzak-443/green-f3.log` — 25 passed.
- **Mutation:** the `".."` check removed (`if False`) → **CAUGHT**:
  `test_parse_index_rejects_traversal_links` fails
  (`evidence/dvorzak-443/mutation-f3.log`).

### F4 (S3) — report wording "percent-encoded paths are decoded" corrected

- **Finding:** the lane report claimed the adapter decodes percent-encoded paths; in
  fact the adapter uses only the final, un-encoded filename segment and performs no
  percent-decoding; the only test is a property assertion on the census URL string.
- **Fix:** report wording corrected (see the address-blob bullet above); the test
  comment in `tests/test_dvorzak.py` now states it is a property assertion on the URL
  shape, not adapter behavior. No code change.

### F5 (S3) — branch-code collapse: noted, code untouched

- **Finding:** the `parse_index` "best file per branch" dict is keyed by bare branch
  code; the lepes #448 precedent shows branch-id collapse is a real failure mode.
  Unobservable without DNS.
- **Fix:** none to the code (per the review). One sentence added to the Blockers
  section above: watched after the first full run; the orchestrator files the tracker
  issue separately.

### Mutation matrix

| Mutant | Change | Caught by |
|---|---|---|
| F1 gate bypass | `_robots_allows` → `return True` | 7 robots tests fail (disallow-blocks, 429, 500, 403, network-error, once-per-host, disallow-on-price-list); `evidence/dvorzak-443/mutation-f1.log` |
| F2 host guard | `_is_chain_url` → `return True` | `test_parse_index_selects_requested_date_latest_per_branch` fails (with the fixed well-formed off-chain link); `evidence/dvorzak-443/mutation-f2.log` |
| F3 traversal | `".."` check removed (`if False`) | `test_parse_index_rejects_traversal_links` fails; `evidence/dvorzak-443/mutation-f3.log` |

Every mutant was restored and the module re-run green after each verification
(`grep -c MUTANT crawler/store/dvorzak.py` = 0 at the end).
