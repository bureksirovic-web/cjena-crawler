# Report — issue #435: Ljekarna Šibenik adapter (lane/shibenik-435)

**Issue:** bureksirovic-web/necesrazbojnice-crawler#435 — new store adapter for
ljekarna-sibenik.hr (chain "Ljekarna Šibenik", census 2026-12-11: 9 pharmacy
rows, Šibenik + Pirovac + Primošten + Skradin + Tisno + Vodice).

**Branch:** `lane/shibenik-435` (base `main` @ `c04e0089bee24c817834dcffc9ed400962139efc`,
i.e. DVORŽAK #443 merged; the lane was aligned with main before the first commit —
see "Git note" below). Main then moved again (KRIZEVCI #439, `59d98ca6f8d1f9bf9027934ce0380a1e4926feaa`)
and was merged into the lane the same way siblings do (`git merge main`); both diffs
are purely additive, the three shared-file conflicts were parallel insertions
resolved keeping both entries, and all gates were re-run on the merged tree. Main
moved once more (CAT-8 wholesale #469, `6628036d`); that merge conflicted only in
CHANGELOG.md, was resolved keeping both entries, and all gates were re-run again
(merge commit `96436c411188493c8dada4e0d29a76e8815a84eb`). Main moved once more (KRAPINA #441, `afda07a9`); that merge conflicted in CHANGELOG.md, daily.py, crawl.py and chain_categories.py — all parallel insertions, resolved keeping both entries — and all gates were re-run again green (full suite 3574 passed, 471 skipped; merge commit `de7307566040358d6896850fb215c4bd0ba7c6d4`).

## What was built

`crawler/store/shibenik.py` — `SibenikCrawler(BaseCrawler)`, `CHAIN = "shibenik"`,
`BASE_URL = "https://ljekarna-sibenik.hr"`, `INDEX_URL = "https://ljekarna-sibenik.hr/cjenici/"`,
`REQUEST_DELAY = 2.0`, `USE_CHAIN_ID_FOR_INVALID_GTIN = True`.

Methods: `get_index(date)`, `get_index_page(html, date)`, `iter_stores(date)`,
`_make_store(stem)`, `parse_csv_row` override, `keep_row`, `fix_product_data`,
plus `_ensure_robots`, `_robots_allow`.

### Index handling — the one-letter trap

The chain publishes its goods CSVs under `https://ljekarna-sibenik.hr/cijene/`,
but `/cijene/` **as a directory** returns HTTP 403 (Plesk error page; directory
listing disabled — measured 2026-12-12, `x-powered-by: PleskLin`). The page that
actually lists the files is the WordPress "Cjenici" page at
`https://ljekarna-sibenik.hr/cjenici/` (one letter apart; 200, and the page's
own oembed URL confirms it). The individual CSV URLs under `/cijene/` return 200
each. The adapter therefore reads the index from `/cjenici/` and downloads the
files from `/cijene/`. Evidence: `evidence/shibenik-435/index.html` (byte-identical
to the live `/cjenici/` response, 220,158 bytes).

The index parser is structure-independent: it scans every `a[href]`, resolves
against the index URL, requires HTTPS on exactly `ljekarna-sibenik.hr` (foreign
hosts, subdomains and plain HTTP are skipped), URL-decodes the path, and matches
a single case-insensitive pattern that captures the branch stem, the ROBA
sequence, the date and the time:

```
^/cijene/\d+_(?P<stem>.+)_ROBA_(?P<seq>\d+)_(?P<date>\d{8})_(?P<time>\d{4})\.csv$
```

Only dated `_ROBA_` goods files match; the `_USLUGA_` service files, the XML
links and the old-format files without a ROBA stamp are skipped. Files are
deduplicated per branch stem: the newest `(file_date, stamp_time, seq)` wins
(the sequence breaks ties between same-stamp re-uploads). Links dated more than
`MAX_STALE_DAYS = 2` days before the requested date, or dated in the future, are
rejected as leftover links. If no current goods file is found, the chain is
abandoned (`ValueError` → `CrawlerBlocked` via `iter_stores`).

### Branch identity and addresses

The live index publishes exactly **8** branch files (stems):

```
BALDEKIN_S-RADICA-56A-SIBENIK-22000-SIBENIK_008
CENTRALA_S-RADICA-4J-SIBENIK-20000-SIBENIK_001
PIROVAC_TRG-DOMOVINSKOG-RATA-17-PIROVAC_009
PRIMOSTEN_GRGURA-NINSKOG-22-PRIMOSTEN_006
SKRADIN_OBALA-BANA-SUBICA-2-SKRADIN_003
TISNO_ISTOCNA-GOMILICA-3A-TISNO_004
VAROS_K-ZVONIMIRA-40-22000-SIBENIK_002
VODICE_ULICA-ROCA-PAVE-6-VODICE_012
```

`_make_store` parses the stem: first token = branch name, last token = the
publisher's stable branch code (the store ID, leading zeros preserved: "001",
"002", …), middle tokens = the published address. Street, postcode and city are
taken **as published** (the five-digit token is the postcode; Pirovac, Primošten,
Skradin, Tisno and Vodice publish no postcode, so the empty value stays empty
rather than guessed). Display names come from `BRANCH_NAMES`, exactly as the
index page's own section headings publish them (with diacritics: "Ljekarna
Primošten", "Ljekarna Varoš", …). No coordinates are invented (#93): lat/lon stay
None; the census coordinates belong to the deferred geocoding/staging step (the
#464 pattern for the sibling pharmacy chains).

**Centrala postcode decision (#435, binding):** the Centrala file name carries
postcode `20000` (Zagreb's range — a publisher data entry quirk), while the
census places Centrala at S. Radića bb, 22000 Šibenik. Per the issue decision the
store gets `22000`. Pinned by `test_make_store_branches`.

### Price-list parsing

The published CSV header (NN 132/2026 ERP shape, `;`-delimited, UTF-8 without
BOM, dot decimal prices):

```
sifra;naziv;marka;neto_kolicina;jedinica_mjere;maloprodajna_cijena;poseban_oblik_prodaje;barkod;ean_barkod;bazna_cijena;cijena_za_jedinicu_mjere
```

Maps: `maloprodajna_cijena` → price, `cijena_za_jedinicu_mjere` → unit_price,
`bazna_cijena` → anchor_price (no reference date, `ANCHOR_PRICE_DATE` stays None),
`poseban_oblik_prodaje` → on_special (published but empty on every measured row,
so the sale-price branch is armed but dormant; when set, `special_price` falls
back to `price`). Barcode preference follows the Istarske/Zadar/Vuković rule: a
valid `ean_barkod` wins over `barkod` — measured on the complete Centrala file:
246 rows carry differing pairs and 52 have an invalid `barkod` against a valid
`ean_barkod` (e.g. "9355A" vs "3837000026603"), so the value-based preference is
required, not presence-based. Rows whose barcode column holds no valid GTIN
export the chain product ID (`USE_CHAIN_ID_FOR_INVALID_GTIN`, #416 pattern).
Rows without a valid positive price are rejected in `keep_row` (logged; the
Centrala file carries 5 zero-price rows out of 13,685). No availability column
is published.

### Robots and politeness

The published `robots.txt` (`evidence/shibenik-435/robots.txt`) is fetched and
respected before every fetch (index, each branch file). Rules are kept as a
strict floor: CPython's `robotparser` percent-encodes "=" inside rule patterns
but not the URL query string, so the raw Disallow lines are matched alongside
the parser verdict (longest pattern wins, ties keep the disallow; the jagatic
implementation, copied exactly). Fetch failure → warn and allow all; HTTP 403 →
`CrawlerBlocked` (base-class `BLOCKED_STATUS`). `REQUEST_DELAY = 2.0` between
requests. A failed branch download, an unparsable file or an empty parsed branch
marks the chain incomplete (`CrawlerBlocked`); stores yielded before a failure
are kept by `crawl_chain`.

## Census reconciliation

The census (`pharmacies-20261211/pharmacies.csv`, read-only) lists **9** Ljekarna
Šibenik rows, but one is a duplicate: the unnamed `S. Radića 56A` row repeats the
Baldekin address (same address, same `price_list_url`; the duplicate carries no
name and no coordinates). The site publishes exactly **8** physical branch files.
All 8 are crawled; a ninth branch is never fabricated (binding decision, #435).

Deviations found (filed as issues per P9, duplicate-searched with `gh issue list`
first — no existing issue covers them):

1. **All 9 census rows point `price_list_url` at the CENTRALA file** — the same
   URL (`..._CENTRALA_..._001_ROBA_001_20261211_0700.CSV`) appears on every row,
   including Baldekin, Varoš, Skradin, Tisno, Primošten, Pirovac and Vodice,
   whose own branch files exist on the site. Consumers following
   `price_list_url` get Centrala's catalog for every branch. Plus the duplicate
   row above. → filed as **#489** (census data quality).
2. **Census addresses vs publisher file-name stems diverge** at three branches:
   Varoš census "Kralja Zvonimira 32" vs stem `K-ZVONIMIRA-40`; Tisno census
   "Istočna gomilica 6" vs stem `ISTOCNA-GOMILICA-3A`; Skradin census "Obala P.
   Šubića 22" vs stem `OBALA-BANA-SUBICA-2`. (Primošten matches on number: "G.
   Ninskog 22" vs `GRGURA-NINSKOG-22`.) The adapter uses the published stem
   tokens (binding decision); the census addresses matter for the deferred
   geocoding step — geocoding a wrong house number places the store at the wrong
   spot. → filed as **#490** (reconciliation before #464 geocoding).

The Centrala postcode quirk (20000 in the file name vs 22000 in the census) is a
binding #435 decision, documented above — not filed.

## Deferred acceptance criteria (#464)

Per the ticket and the sibling-chain pattern, two ACs are deferred:

1. **Store geocoding** — lat/lon stay None (#93: a coordinate is never invented).
   Note for #464: unlike the chains it currently enumerates (Talan/LEPEŠ/DVORŽAK,
   no coordinates at all), 7 of the 9 Šibenik census rows DO carry coordinates
   (OSM node ids); the two unnamed rows do not (the Baldekin duplicate and
   Vodice "Roca Pave 6"). The census address divergences (issue filed above) must
   be reconciled before geocoding.
2. **First staging load** — the rig HAS DNS for ljekarna-sibenik.hr (all 8 branch
   files were downloaded live on 2026-12-12 for the count measurement), so the
   first staging download can run from this rig; the EXPECTED entry below is
   measured, not a lower bound.

## Full-chain counts (measured live, 2026-12-12)

`evidence/shibenik-435/scratch_counts_output.txt` (script:
`evidence/shibenik-435/scratch_counts.py`): **8 stores, 23,909 distinct sifra
(products), 85,907 kept price rows**. Per-branch row counts differ (each branch
publishes its own catalog): Baldekin 15,701 / Centrala 13,680 / Pirovac 12,189 /
Primošten 12,571 / Skradin 8,805 / Tisno 9,959 / Varoš 5,639 / Vodice 7,363.
`crawler/cli/daily.py` EXPECTED: `"shibenik": (8, 23_909, 85_907)` — hand-update
after the first full run (#23, #643 pattern).

## Registrations (additive)

- `crawler/crawl.py`: import + `CRAWLERS` entry with census comment.
- `service/chain_names.py`: `"shibenik": "Ljekarna Šibenik"`.
- `service/chain_categories.py`: `"shibenik": "pharmacy"`.
- `crawler/cli/daily.py`: EXPECTED entry with measured-counts comment.
- `CHANGELOG.md`: Unreleased entry (newest-first position).

## Gates (all green, logs under `evidence/shibenik-435/`)

| Gate | Command | Result | Log |
|---|---|---|---|
| deps | `uv sync --frozen` | exit 0 | `gate-uv-sync.log` |
| format | `uv run ruff format --check .` | 452 files already formatted | `gate-ruff-format.log` |
| lint | `uv run ruff check .` | All checks passed | `gate-ruff-check.log` |
| types | `uv run ty check` | All checks passed | `gate-ty.log` |
| targeted | `uv run pytest -q tests/test_shibenik.py tests/test_registry.py` | 41 passed | `gate-targeted.log` |
| full suite | `uv run pytest -q` | **3642 passed, 471 skipped** | `gate-full.log` |

(All gate logs are from the final post-merge tree.)

Red-first proven: `evidence/shibenik-435/red-first.log` — with the adapter
absent, collection fails with `ModuleNotFoundError: No module named
'crawler.store.shibenik'` (both test files error); with it present, all pass.

## Files changed (owned globs only)

- `crawler/store/shibenik.py` (new)
- `tests/test_shibenik.py` (new, 32 tests)
- `crawler/crawl.py`, `crawler/cli/daily.py`, `service/chain_names.py`,
  `service/chain_categories.py`, `CHANGELOG.md` (additive edits)
- `evidence/shibenik-435/` (captures, red-first log, gate logs, count script)
- `shibenik-435-report.md` (this file)

## Rollback

## Review fixes (Luna FIX rounds on PR #493)

1. **Round 1 (robots retry):** `_ensure_robots` cached a transient fetch
   failure (`_robots_loaded = True` set before the fetch); the flag is now
   set only after a successful fetch AND parse (vukovic pattern, PR #477).
   Red-first: `evidence/shibenik-435/robots-retry-red-first.txt`.
2. **Round 2 (URL validation):** `get_index_page` accepted userinfo and
   non-default ports on the chain's own host; the new `_is_chain_url`
   (krapina pattern, PR #488) rejects userinfo and any port other than
   443/None, malformed ports included. Red-first:
   `evidence/shibenik-435/robots-port-red-first.txt`.

Purely additive; revert the merge commit:

```
git revert -m 1 <merge-commit-sha>
```

## Git note (lane setup)

The lane worktree was created with the base tree staged but no initial commit
(the branch was unborn). Before the first commit the lane was aligned with
`main`: `git update-ref` pointed the branch at `main` (`c04e0089`), the index
was reset to main's tree (`git read-tree main`), DVORŽAK's working files were
restored from the index, and this lane's edits to the five shared files were
re-applied with a three-way merge against base `ec55c732` (clean for four
files; CHANGELOG.md conflicted at the Unreleased heading — resolved keeping both
entries, newest first). The resulting diff vs main is this lane's work only,
purely additive.

After the commit, main moved again (KRIZEVCI #439, `59d98ca6`). Merged with
`git merge main` (the sibling pattern): both diffs are purely additive; the
three conflicts (`crawler/crawl.py`, `crawler/cli/daily.py`,
`service/chain_categories.py`) were parallel insertions of `krizevci` vs
`shibenik` entries, resolved keeping both. CHANGELOG.md auto-merged. All six
gates re-run on the merged tree: green (full suite 3535 passed, 471 skipped).

Main moved once more (CAT-8 wholesale #469, `6628036d`); the PR went CONFLICTING
against it. Merged with `git merge gh/main`: the only conflict was CHANGELOG.md
(parallel Unreleased insertions — shibenik #435 vs wholesale #469), resolved
keeping both entries, shibenik on top. All six gates re-run on that tree and
green (full suite 3538 passed, 471 skipped); merge commit `96436c411188493c8dada4e0d29a76e8815a84eb`.
Main moved once more (KRAPINA #441, `afda07a9`); that merge conflicted in
CHANGELOG.md, daily.py, crawl.py and chain_categories.py — all parallel
insertions, resolved keeping both entries, shibenik on top — and all six gates
were re-run again green (full suite 3574 passed, 471 skipped); merge commit
`de7307566040358d6896850fb215c4bd0ba7c6d4`. Main moved once more (MARUŠIĆ #447,
`fce43e83`); same four parallel-insert conflicts, same resolution; all six
gates re-run again green (full suite 3601 passed, 471 skipped; merge commit
`51d7cde`). Main moved once more (DUBROVNIK #438, `24a58916`); only
CHANGELOG.md conflicted (parallel Unreleased insertion), resolved keeping both
entries; all six gates re-run again green (full suite 3642 passed, 471 skipped;
merge commit `51db4c58`).