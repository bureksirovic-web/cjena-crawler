# #448 — Ljekarne LEPEŠ adapter: report

Issue: bureksirovic-web/necesrazbojnice-crawler#448 (new store adapter for
ljekarne-lepes.hr; chain "Ljekarne LEPEŠ", 3 pharmacy rows in the census).

Lane: `lane/lepes-448` in worktree `/home/tomi/worktrees/necesrazbojnice-crawler/lepes-448`,
base main @ 5127d8f. No `git worktree add`; no other worktrees touched.

## What was built

- `crawler/store/lepes.py` — `LepesCrawler(BaseCrawler)`, `CHAIN = "lepes"`:
  - **Discovery through the Cjenik index** `https://ljekarne-lepes.hr/web/cjenik/34141/`
    (never the hardcoded dated sample URL). File names are parsed for the
    branch identifier, `ROBA`/`USLUGE` type token, publication date and
    time (`<branch>_<...>_ROBA_<seq>_<YYYYMMDD>_<HHMM>.CSV`, matched
    case-insensitively). Services files excluded; per branch the newest
    file published on or before the wanted date wins.
  - **Schema**: the NN schema shared with Ljekarne Srce / Ljekarna Čakovec /
    Istarske ljekarne (`naziv;sifra;marka;neto_kolicina;jedinica_mjere;
    maloprodajna_cijena;poseban_oblik_prodaje;cijena_za_jedinicu_mjere;
    barkod;ean_barkod;bazna_cijena`), `;`-delimited. `bazna_cijena` is the
    NN 132/2026 anchor price; `ANCHOR_PRICE_DATE` stays None (no reference
    date published). No availability column.
  - **Barcode preference** (#448 guide): `ean_barkod` when a valid GTIN,
    else `barkod` when valid, else empty → base synthesizes `lepes:<sifra>`
    via `USE_CHAIN_ID_FOR_INVALID_GTIN` (#416 mechanism). Unlike Istarske
    ljekarne, an invalid `ean_barkod` falls through to `barkod`.
  - **Robots.txt** (RFC 9309): checked per host before any fetch
    (`fetch_polite`); disallowed → `CrawlerBlocked`; 404 robots.txt =
    "no rules" (allow all); 403/429/5xx/network errors fail closed;
    fetched once per host. `REQUEST_DELAY = 2.0` (base throttle).
  - **Incomplete chain** (cakovec pattern): index failure, missing
    branch file, or malformed branch file → `self.blocked = True` +
    `CrawlerBlocked`.
  - **Stores**: one per branch file found, keyed by the file's branch
    identifier; addresses/coordinates deferred to `enrichment/stores.csv`
    via `get_mapped_store` (append deferred, see below); `lat`/`lon` stay
    None — census coordinates are blank and town centroids are never
    fabricated (issue #93). Per-price provenance (#581): `source_file`,
    `source_url`, `published_date` from the file name, never guessed.
- Registration (additive, one entry each): `crawler/crawl.py` (import +
  `CRAWLERS`), `crawler/cli/daily.py` (`EXPECTED["lepes"] = (2, 2, 2)`,
  lower bounds — see below), `service/chain_names.py`
  (`"Ljekarne LEPEŠ"`), `service/chain_categories.py` (`pharmacy`).

## Census facts used (binding, from the #448 ENRICHED guide)

- Census 2026-12-11 records 3 Ljekarne LEPEŠ rows at 2 addresses:
  Trg S. Tuđmana 4, 49214 Veliko Trgovišće (HQ row + dispensing-unit row at
  the same address) and Gajeva 4, 49215 Tuhelj. Only **2 verified
  dispensing locations**; the duplicate HQ record is excluded. The census
  count of 3 is not a download target.
- Census coordinates are blank — never fabricate.

## Fixture (real data, never invented)

- `evidence/lepes/sample.csv` — byte-exact copy of the census sample
  (`~/Research/jobs/2026-12-06-cjena-hr/pharmacies-20261211/verify/samples/
  ljekarne-lepes.hr.txt`) minus the census tool's two `#` provenance lines:
  header + 2 complete rows + the truncated partial row the 2 KB range
  fetch left, CRLF endings preserved. The rig cannot resolve
  ljekarne-lepes.hr (no DNS), so the census sample is the only real
  artifact; the truncated row carries no price and is rejected during
  parsing (test asserts it never becomes a product). No prices, EANs or
  dates were invented anywhere.
- Tests mock at the adapter's `fetch_text` boundary (test_cakovec /
  test_istarske pattern); no test touches the network.

## Red → green evidence

- RED: `evidence/lepes-448/red.log` — HEAD 5127d8f (adapter did not
  exist): `ModuleNotFoundError: No module named 'crawler.store.lepes'`,
  1 collection error.
- GREEN: `evidence/lepes-448/green.log` — HEAD 5127d8f (pre-commit; the
  commit SHA follows below):
  - `uv run pytest tests/test_lepes.py -v` → **27 passed**
  - `uv run ruff check` → All checks passed
  - `uv run ruff format --check` → 406 files already formatted
  - `uv run ty check` → All checks passed
  - `uv run pytest -q` (full suite) → **1 failed, 2904 passed, 470 skipped**
    — the single failure is the pre-existing
    `tests/test_towns_117_fix.py::test_fixed_csv_is_a_pure_reorder_of_the_original`
    (#413/#427), the expected baseline profile. No other failure.

## Expected counts honesty (`daily.py`)

`EXPECTED["lepes"] = (2, 2, 2)` — 2 stores = the verified dispensing
locations; product/price counts are lower bounds from the census sample
(2 rows × the truncated fetch) because the rig cannot reach the live site.
Hand-update after the first full run establishes a baseline (#23, #643
pattern), exactly as the cakovec/istarske entries document.

## Shared-file collision note

`crawler/crawl.py`, `crawler/cli/daily.py`, `service/chain_names.py` and
`service/chain_categories.py` are edited concurrently by parallel lanes
(#429/#445/#449). All four edits here are strictly additive single-line
insertions next to existing entries (no reordering, no reformat), so
merge conflicts should be trivial; the orchestrator resolves them.

## Deferred (not owned this lane)

- `enrichment/stores.csv` append (guide's :2665) + geocoding of the two
  dispensing locations + staging load — deferred; the adapter reads the
  map via `get_mapped_store` and warns (never crashes) on unknown branch
  ids, so the chain works without the append.
- Census download target (census count 3 is not a download target).

## Blockers

None. The rig cannot resolve ljekarne-lepes.hr (no DNS), so all network
paths are mocked and the live-site validation is deferred to the first
real run; that is a rig limitation, not an adapter blocker.

## PR status

**Held.** `gh pr list --state open` at finish time shows 7 open PRs
(#462 lane/vzz-431, #461 lane/skupnjak-445, #426 cat8-410, #422, #414,
#412, #394) — none of them this lane's. The team cap is 2 open PRs, so
`lane/lepes-448` is pushed to `gh` (de8339b) and the PR is held for a
team slot; `~/bin/lane-done` was not run (cap ≥ 2 non-mine PRs open).