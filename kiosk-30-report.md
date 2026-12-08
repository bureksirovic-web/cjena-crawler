# kiosk-30 report — Tisak/iNovine kiosk rows carry no city (cjena-hr#30)

Lane `kiosk-30` · branch `lane/kiosk-30` · worktree `~/worktrees/cjena-crawler/kiosk-30` · 2026-12-08

## Verdict

The 736 Tisak (555) + iNovine (181) rows of `enrichment/stores.csv` — the curated
store registry the town mapper reads as its store list — were committed with
`address`/`city`/`zipcode` empty, so all 736 were mapped by nearest-centroid
inference (0.90–0.97) instead of by name (0.98+). The crawler adapters DO extract
these fields and the crawl write path preserves them; the missing step was the
one that carries them into the curated registry. Fixed with a reproducible,
offline, idempotent heal script — **no network call, no re-crawl, no DB touched.**

## Where the fields are "dropped" (file:line)

- `crawler/store/tisak.py:173` `make_store()` extracts street/zipcode/city from
  the price-file name (`ADDRESS_PATTERN`, line 60) and sets them at lines
  203–206. `crawler/store/inovine.py:157` `make_store()` extracts them from the
  store dropdown (`STORE_PATTERN`) and sets them at lines 188–190.
- `crawler/store/output.py:63` `store_row()` writes `address`/`city`/`zipcode`
  (columns at lines 22–24) into each chain's crawl `stores.csv`.
- The drop is **not in code**: no writer exists for `enrichment/stores.csv`
  (grep: the only CSV writers are `output.py` per-chain crawl output and
  `service/db/enrich.py` which *reads* the registry). The registry's kiosk rows
  were added field-empty from the start (Tisak: `c044937`, iNovine: `525b52f`),
  and the 2026-12-06 crawl that DID capture the kiosk fields
  (`crawl-root/data/2026-12-06/{tisak,inovine}/stores.csv`: 557 + 193 rows,
  0 empty city) was never carried into the registry.
  Confirmed by prior lanes `city-fields` (job-repo `city-fields-report.md`) and
  `adapter-30` (`adapter-30-report.md`); re-verified here.

## What changed (owned files only)

1. **`enrichment/stores.csv`** — the 736 kiosk rows' `address`, `city`,
   `zipcode` filled from the existing 2026-12-06 crawl output (pipeline-
   normalized values, same convention as every other chain's registry rows).
   Verified: exactly 736 changed lines, every one a `,tisak,`/`,inovine,` row;
   per-row CSV-parsed diff shows only the three named columns changed —
   `id`/`type`/`lat`/`lon`/`phone`/`chain_code`/`code` untouched; non-kiosk
   rows byte-identical. Samples: tisak 900020 → `Trg Bana Jelačića 15,
   Zagreb, 10000`; inovine 009 → `Vukovarska 120 (autobusna stanica),
   Rijeka, 51000`.
2. **`scripts/fill_kiosk_store_fields.py`** — the reproducible heal
   (`--crawl-dir <existing crawl>`; `--check` verifies no-op/idempotence).
   Fills empty kiosk fields only; never overwrites a curated city; reports
   codes the crawl cannot supply. Idempotence verified: second run + `--check`
   → exit 0, "already carries every kiosk field".
3. **`tests/test_fill_kiosk_store_fields.py`** — 10 tests: the sample kiosk
   row's city survives the heal (both chains), non-kiosk rows untouched,
   existing cities never overwritten, absent codes reported not invented,
   idempotence, `--check` semantics, and a regression lock on the committed
   registry (736 kiosk rows, 0 empty city/address/zipcode, sample values).
4. **`evidence/kiosk-30/`** — `mapper_before_after.py` +
   `mapper-before-after-output.txt` and the mapper outputs
   (`before/after_store_town.csv` etc.); `registry_before.csv` (HEAD snapshot).

## Measured effect (offline mapper, `cjena_etl/towns.py`, no network/DB)

Run twice on identical inputs, differing only in the registry:

| kiosk rows (736) | before (HEAD) | after (this branch) |
|---|---|---|
| method | geocode 736 (nearest-centroid) | city 680, zipcode 53, manual 3 |
| confidence | 0.97×418, 0.95×167, 0.93×75, 0.90×76 | **0.98×685**, 0.93×41, 0.95×2, 0.92×3, 0.90×5 |
| empty city | 736 | **0** |
| geocode rows, all chains | 736 | **0** |

685/736 (93.1%) now match by name at ≥0.98; the remaining 51 are still
name-based (ambiguous city names / aliases), none centroid. 149 rows were
reassigned to their chain-declared town — cross-checked by the `adapter-30`
lane against the town-quality lane's independent verdicts (all 57 boundary
errors and all 87 review rows resolve to the declared town). Aggregate
coverage unchanged: mapped 2,633/2,635, ≥0.90: 2,632, residual 3 — the fix
moves confidence *within* the mapped set.

## Checks

- `uv run --frozen pytest tests/test_fill_kiosk_store_fields.py -q` → 10 passed.
- `uv run --frozen ruff check` → All checks passed; `ruff format --check` on
  both new files → clean.
- Full suite: `uv run --frozen pytest -q -o addopts=` → see PR body verdict.
  (First attempt was killed by the rig crash at 06:00; re-run once after
  recovery per orchestrator instruction.)

## Hard-rule compliance

- No network call: the heal reads the existing 2026-12-06 crawl output;
  the mapper run reports "geocode cache rows: 0 (no network calls made)".
- Live cjena DB never touched; no scratch DB needed (all verification offline;
  `tests/_db_provision.py` not required).
- Committed only owned globs: `enrichment/stores.csv`,
  `scripts/fill_kiosk_store_fields.py`, `tests/test_fill_kiosk_store_fields.py`,
  this report, `evidence/kiosk-30/*`. Pre-commit hook enforces this.
- `gh`/`git push` only to `github.com/bureksirovic-web/cjena-crawler` (remote `gh`).
- No PR merged.

## Remaining work (not this lane's files)

- Mapping-side application: `load_mapping.sql` regeneration + live
  `store_town` load + `scripts/check_mapping.sql` re-run — cjena-hr#69 /
  mapping lane (the registry fix is the input it needs).
- Kiosk load into live `cjena` — ETL decision (per the `city-fields` lane).
- The registry's kiosk `type` column is still empty (crawl says `kiosk` for
  Tisak and `kiosk`/`prodavaonica` for iNovine); the issue names only
  city/address/postcode, so `type` was left out of scope here.
- 14 crawl store codes exist in the fresh crawl but not in the registry
  (registry stale) — upstream registry fix draft in the job repo
  (`upstream-bug/ISSUE-DRAFT.md`).