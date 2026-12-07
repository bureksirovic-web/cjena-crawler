# crawl-461 report — S1 incomplete crawl ZIP (cjena-hr#461) + duplicate-row gate block (cjena-hr#65)

Lane: `crawl-461` · Worktree: `~/worktrees/cjena-crawler/crawl-461` (branch `lane/crawl-461`, repo **bureksirovic-web/cjena-crawler**) · Date: 2026-12-07
Issues: [#461](https://github.com/bureksirovic-web/cjena-hr/issues/461) (S1, this lane) and [#65](https://github.com/bureksirovic-web/cjena-hr/issues/65) (S1, scope added by lead).

## Verdict (conclusion first)

**The 2026-12-07 ZIP is not a regression — it is 4 chronic source/credential gaps plus 1 already-recovered deploy gap, and 1 stale baseline.** The completeness check (`ops/check-crawl-completeness.sh`, job repo) correctly reported `33/38` and failed the unit; the check is working as designed. The fixes are **data/config/source-side**, and the two code locations that would fix them (`crawler/cli/daily.py` EXPECTED baselines, and the job-repo `ops/` scripts / unit env) are **outside this lane's owned globs**, so they are proposed here, not committed.

- **brodukomerc** — source outage: `http://www.brodokomerc.hr/cijene` returns **HTTP 522** (Cloudflare origin down), confirmed live at 22:44 and again at 23:59. Absent on 12-06 too. Retry cannot help until the origin recovers.
- **stanic** — missing credential: needs `GOOGLE_API_KEY` (Google Drive API), not provisioned anywhere on the rig (`db-setup-report.md:278` records it empty). Absent on 12-06 too. Chronic until a key is provisioned and wired into the unit env.
- **lorenco** — source published only **3 of 6** store price lists today (38 390/60 123 prices = 64%). Absent on 12-06. Either the 6-store `EXPECTED` baseline is wrong or 3 stores rotate their publish day — needs a history check before any baseline change.
- **bure** — **stale baseline**, not a failure: the source ZIP (bure.hr archive 572) legitimately yields 15 845 products / 28 406 prices across 3 grocery stores = **92% < 95%** threshold. The `EXPECTED` entry (17 283 / 30 888) predates the chain dropping two non-grocery stores (45 clothing, 55 café — both skipped in the 19:03 log). Fix = update `EXPECTED["bure"]`.
- **mueller** — **already recovered**: the 08:22/10:34/13:01 failures were `mueller-index` ENOENT (helper binary not yet installed). The helper was installed 19:24; the 19:27 crawl succeeded (95 stores, "replaced"). Current status is **34/38 complete**; mueller is no longer incomplete. No action beyond noting the check ran before recovery.

Current live status (read-only `daily status`, 23:59): **34/38 complete**; still incomplete: `brodukomerc, bure, lorenco, stanic`.

## #461 — root cause per chain (evidence)

| chain | ZIP presence | status at 19:08 check | root cause | fix | fix location |
|---|---|---|---|---|---|
| brodokomerc | **absent** | discarded, "no-data" | source HTTP 522 (origin down) | monitor; retry on recovery; file upstream if it persists | source-side (external) |
| bure | present | discarded, 92% | **stale `EXPECTED` baseline** (source shrank) | update `EXPECTED["bure"]` → (3, 15 845, 28 406) | `crawler/cli/daily.py` — **outside this lane's globs** |
| lorenco | present | replaced, 3/6 stores | source published only 3 of 6 lists today | verify real store count vs baseline before changing `EXPECTED` | needs history check; baseline in `daily.py` |
| mueller | present | discarded at check time | `mueller-index` helper missing (deploy gap) | **resolved** — helper installed 19:24, crawl succeeded 19:27 | none (done) |
| stanic | **absent** | discarded, "no-data" | `GOOGLE_API_KEY` not provisioned | provision key + wire into unit env | config/credential + `ops/systemd/cjena-crawl.service` (job repo) |

### Why the ZIP has 36 chains but the check says 33/38

38 chains are in `EXPECTED`. The ZIP contains **36** (missing `brodukomerc` and `stanic` entirely — verified by set-diff of ZIP paths against `EXPECTED` keys). Of the 36 in the ZIP, **3 were incomplete at the 19:08:54 check** (`bure` 92%, `lorenco` 64%, `mueller` pre-recovery), so complete = 36 − 3 = **33**. 33 + 5 incomplete = 38. The numbers reconcile exactly; there is no hidden data loss beyond the 5 named chains.

### Journal excerpt (the failure)

```
Dec 07 19:08:52 run-crawl.sh[3477633]: 33/38 complete; crawled 5, replaced 1
Dec 07 19:08:54 check-crawl-completeness.sh[3523775]: check-crawl-completeness: 2026-12-07 INCOMPLETE 33/38 chains (required >= 38)
Dec 07 19:08:54 check-crawl-completeness.sh[3523775]:   incomplete: brodokomerc,bure,lorenco,mueller,stanic
Dec 07 19:08:54 systemd[1837]: cjena-crawl.service: Failed with result 'exit-code'.
Dec 07 19:08:54 systemd[1837]: cjena-crawl.service: Triggering OnFailure= dependencies.
```

### Per-chain log evidence

- **brodukomerc** (`crawl-root/logs/2026-12-07/brodukomerc.log`): `httpx.HTTPStatusError: Server error '522' for url 'http://www.brodokomerc.hr/cijene'` → `No stores imported` → `exit 0: no data, discarded`. Live re-checks at 22:44 and 23:59 both return 522.
- **bure**: 19:03 log shows `Skipping Bure store 55 (drinks only... café)` and `Skipping Bure store 45 (clothing)`, then `3 stores, 15845 products, 28406 prices ... discarded`. The source ZIP (bure.hr archive 572) was downloaded and parsed fully; the counts are the source's real counts, below the stale baseline.
- **lorenco**: 19:03 log fetched exactly 3 CSVs (`PJ01` Zagreb, `PJ04` Povljana, `PJ09` Povljana) → `3 stores, 26586 products, 38390 prices ... replaced`. The index page (`lorenco.hr/dnevne-cijene/`) currently lists only 3 `.csv` files dated 07.12.2026.
- **mueller**: 08:22/10:34/13:01 logs show `mueller-index failed: [Errno 2] No such file or directory: 'mueller-index'` + `HTTP 403`. The helper `~/.local/bin/mueller-index` has mtime **2026-12-07 19:24:07** (installed after those slots). The 19:27 crawl succeeded: `95 stores, 135817 products, 3390994 prices ... replaced`.
- **stanic**: every slot logs `No Google API key found for Google Drive access` → `No stores imported` → discarded. `GOOGLE_API_KEY` is not set in the unit env or on the rig.

### Baseline numbers (bure)

| | stores | products | prices | % of EXPECTED |
|---|---|---|---|---|
| `EXPECTED["bure"]` (daily.py:78) | 3 | 17 283 | 30 888 | — |
| actual 12-07 (and 12-06, identical) | 3 | 15 845 | 28 406 | 92% / 92% |

Both 12-06 and 12-07 produce the same 15 845/28 406, so the source is stable at the lower count; the baseline is stale, not the data.

## Proposed fix for #461

1. **bure — update the stale baseline** (the only true "fix" among the five). Change `EXPECTED["bure"]` in `crawler/cli/daily.py` from `(3, 17_283, 30_888)` to `(3, 15_845, 28_406)`. **This file is in this repo but outside the lane's owned globs** (`ops/*`, `tests/*crawl*`, `tests/*completeness*`), so it is proposed, not committed. Needs an orchestrator edit or a follow-up lane owning `crawler/cli/daily.py`.
2. **stanic — provision `GOOGLE_API_KEY`** and wire it into `cjena-crawl.service` (e.g. `EnvironmentFile=`). Config/credential change; the key is not on the rig, so this needs the owner/orchestrator. Until then stanic will fail completeness every night.
3. **brodukomerc — source outage (522).** Transient from the crawler's view; no crawler fix. If it persists beyond ~48 h it is a real source outage worth an upstream report. Monitor.
4. **lorenco — verify the store baseline.** The index lists only 3 lists for today; decide from history whether 6 stores is the true baseline or the source rotates. Do **not** change `EXPECTED` until that is settled.
5. **mueller — resolved** (helper deployed). No action.
6. **Completeness threshold design decision.** The check requires **all 38** chains. Given chronic source-limited chains (brodukomerc, stanic, possibly lorenco), the day will fail completeness nightly until those are fixed, which is alert fatigue. Options for the owners: (a) fix the chains (preferred), or (b) wire `--min-complete N` / an exemption list into the job-repo `ops/check-crawl-completeness.sh` + unit. The check script lives in the **job repo (cjena-hr/ops/)**, not this crawler-fork worktree, so it is not committable here.

**Blockers for a code fix in this lane:** the two code/config locations that would actually change the outcome — `crawler/cli/daily.py` (EXPECTED) and the job-repo `ops/` scripts + unit env — are outside the owned globs. This lane therefore delivers diagnosis + documentation + issue comments.

---

## #65 — duplicate `(store_id, product_id)` rows; gate rule 7; freshness nulls

Scope added by the lead. Three questions answered with measurement.

### (a) Are the dup rows still in today's crawl output? — **YES**

Measured directly on `crawl-root/data/2026-12-07/*/prices.csv` (full pass):

| chain | rows | distinct (store,product) | identical dupes | value-differing dupes |
|---|---:|---:|---:|---:|
| lidl | 1 998 347 | 649 590 | 1 300 819 | **47 938** |
| tommy | 1 689 056 | 1 688 763 | 293 | 0 |
| studenac | 3 964 100 | 3 963 678 | 349 | **73** |

So the 2026-12-07 crawl re-introduces the duplicates. The problem is **not** fixed at the source; it recurs every day.

### (b) Does gate rule 7 still block lidl/tommy/studenac? — **YES**

`cjena.fold_runs` (live DB, read via `sudo -u postgres psql`):

```
chain_id | price_date | verdict | reason (truncated)            | prices_in
        5 | 2026-12-06 | blocked | import_row_count_mismatch ... |        0   (lidl)
        7 | 2026-12-06 | blocked | import_row_count_mismatch ... |        0   (tommy)
        8 | 2026-12-06 | blocked | import_row_count_mismatch ... |        0   (studenac)
```

Rule 7 (`import_fidelity`, `cjena_etl/checks.py`) compares file row count vs DB row count with **strict equality** and is `Severity.ERROR`, so any duplicate row blocks publication. The gate is working as designed; the block is real. There are **0 `fold_runs` rows for 2026-12-07** — today's crawl has not been imported/folded yet, so the current nulls concern the 2026-12-06 data.

### (c) Why does `/v2/freshness/` still show `latest_price_date: null`? — **the "MERGED" dup fix was a cleaning tool, not a crawler fix**

`/v2/freshness/` (`service/routers/v2.py`) reads `cjena.fold_runs` and reports a date only for `verdict='folded'`. lidl/tommy/studenac are `blocked`, so they return `null`.

The prior dup-dedupe lane (#65) merged `cjena_etl/dedupe.py` — a **post-hoc cleaning tool** that produces cleaned copies + conflict manifests. It did **not**:
1. change the crawler to stop emitting duplicates (verified: no dedupe in `fork/crawler/store/output.py`; today's output still has them), and
2. re-import/re-fold the cleaned data into the live DB (its own report states studenac "stays BLOCKED on live until re-import").

So the live DB still reflects uncleaned imports → rule 7 still blocks → freshness still null. The "MERGED" claim was accurate for the cleaning tool but did not unblock the fold.

### Root cause of the duplicates (from #65 body + dup-dedupe report, corroborated)

- **lidl:** package-size variants share one `product_id`; `price_row()` (`fork/crawler/store/output.py`) emits no barcode field, so variants collapse onto one `(store, product)` key with differing `unit_price`. The variant barcode is known at crawl time (`lidl.py` maps `BARKOD_ROBE`) but dropped.
- **tommy/studenac:** the chains' own source feeds repeat rows (tommy: 293 byte-identical; studenac: 349 identical + 73 genuinely different regular prices).

### Proposed fix for #65 (durable)

The durable fix is **crawler-side**, in this repo but **outside this lane's owned globs**:
1. `fork/crawler/store/output.py` / `lidl.py`: carry the variant barcode (or a variant column) into `prices.csv`, or dedupe deterministically at write time.
2. Alternatively/additionally, an ETL decision on rule-7 semantics for byte-identical dupes (would unblock tommy) — but that is `cjena_etl/checks.py` (A's files), not mine.
3. Ops: re-import the cleaned archives and re-fold so the live `fold_runs` rows become `folded` and freshness stops returning null.

Because `output.py`/`lidl.py`/`checks.py` are outside my globs, #65 is **documented + commented here**, not fixed in this lane.

---

## What this lane commits

- `crawl-461-report.md` (this file) — owned glob.
- `evidence/crawl-461/current-status.txt`, `evidence/crawl-461/journal-1908.txt` — owned glob `evidence/crawl-461/*`.

No `ops/` or `tests/` change is committed: the fixes that would alter the outcome live in `crawler/cli/daily.py` (EXPECTED), the job-repo `ops/` scripts, the unit env, and `fork/crawler/store/*` / `cjena_etl/*` — all outside the owned globs `ops/*`, `tests/*crawl*`, `tests/*completeness*`. Forcing them in would be refused by the lane pre-commit hook.

## Blockers / asks for the orchestrator

1. **bure baseline:** needs a `crawler/cli/daily.py` edit (no lane currently owns it) — one-line `EXPECTED["bure"]` change.
2. **stanic:** needs `GOOGLE_API_KEY` provisioned + wired into `cjena-crawl.service` (owner/credential decision).
3. **lorenco:** needs a history check to decide whether the 6-store baseline is wrong.
4. **#65 durable fix:** needs a lane owning `fork/crawler/store/output.py` + `lidl.py` (crawler-side dedupe/variant barcode), plus an ops re-import/re-fold of cleaned data.
5. **Completeness policy:** owners to decide whether to relax the all-38 requirement (`--min-complete`/exemptions) in the job-repo check script, or treat nightly incompleteness as a real alert until the chronic chains are fixed.