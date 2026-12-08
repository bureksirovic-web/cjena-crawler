# completeness-79 report — post-run crawl completeness check (Fixes cjena-hr#79)

**Verdict: delivered.** New standalone check `ops/crawl-completeness.py` +
tests `ops/crawl-completeness.test.py`. `crawler/cli/daily.py`, `run-crawl.sh`
and systemd units were NOT edited (outside owned globs / rig rule).
Branch `lane/completeness-79`, worktree
`/home/tomi/worktrees/cjena-crawler/completeness-79`, remote `gh`
(bureksirovic-web/cjena-crawler). Not merged.

## Problem (cjena-hr#79)

`crawler.cli.daily run` exits 0 whenever at least one chain has data
(`main()` returns 1 only when no ZIP was published at all, daily.py ~L585-591).
A day where most chains fail publishes an incomplete ZIP silently, and the
retention plan (rebuild-from-ZIP) assumes every ZIP is a full day. The
exit-code policy lives in vendored upstream code that is never edited, so the
fix is a NEW post-run check, not a change to daily.py.

## Deliverables

1. **`ops/crawl-completeness.py`** — standalone (stdlib only; runs under
   bare `python3`, no project deps required). Modes:
   - data-dir mode: `python3 ops/crawl-completeness.py <root> --date YYYY-MM-DD`
     counts rows of `<root>/data/<DATE>/<chain>/{stores,products,prices}.csv`
     with the same definition of "complete" as daily (`daily.is_complete`
     mirrored: each count >= THRESHOLD * EXPECTED). `EXPECTED` and `THRESHOLD`
     (0.95) are read from `crawler/cli/daily.py` via **AST**, so there is no
     duplicated baseline to drift.
   - status mode: `--status-json FILE|-` consumes `daily status --json` output
     (recomputes completeness from the JSON's actual counts; warns on date or
     threshold mismatch).
   - Policy: exit **0** only when every expected chain is complete
     (default); `--min-complete N` relaxes to "at least N complete"; exit **1**
     below threshold with every incomplete chain named and its real counts +
     reason; exit **2** on usage/environment errors.
   - Data honesty: no fabricated counts. Missing data dir, missing chain dir,
     missing CSVs and sub-threshold counts are each reported with their real
     values. `get_chains()` is cross-checked when importable and divergence is
     warned, never silently absorbed.
2. **Expected chain set** — determined from the repo, measured not guessed:
   `crawler.crawl.get_chains()` (CRAWLERS keys) and `EXPECTED` in daily.py are
   kept equal by invariant (daily.py `parser.error`s on a missing EXPECTED
   entry; `tests/crawler/test_daily.py::test_expected_covers_all_chains`).
   Measured on this branch: **61 chains, zero divergence** (issue #79's "38"
   predates the NN 101/2026 registry expansion). The script uses the EXPECTED
   keys as the operative set. Caveat recorded in
   `evidence/completeness-79/expected-chain-set.md`: the NN-101 entries are
   hand-maintained lower bounds (#23/#643 pattern), so their "complete" means
   >= 95% of a documented lower bound.
3. **`ops/crawl-completeness.test.py`** — 14 unittest cases (pytest-style
   classes, runnable via `uv run python ops/crawl-completeness.test.py`;
   pytest cannot import the hyphenated filename as a module, see CI note):
   (a) all chains complete → exit 0 + PASS; (b) missing chains → exit 1 and
   each incomplete chain named in the output; sub-threshold counts (94% of
   stores vs 95% threshold) → incomplete; deleted CSV → "CSV files missing";
   missing data dir → "data dir missing"; (c) threshold logic: `--min-complete`
   passes at exactly the complete count, fails one above; default requires
   every chain. Status-JSON mode covered (pass, fail-and-name, date-mismatch
   warning). Tests invoke the script as a **subprocess**, proving standalone
   exit codes.
   - **Regression proof (mutation check):** flipping `EXIT_INCOMPLETE` to
     `EXIT_OK` in the script made the suite report `FAILED (failures=7)`.
4. **Wire-up note (documented, not applied — run-crawl.sh / timer are outside
   this lane's globs):** run-crawl.sh is not in this repo (it appears in rig
   logs, e.g. crawl-461-report.md `run-crawl.sh[3477633]`). One line to add
   after the `daily run` invocation in run-crawl.sh, so a partial day fails
   the service and the timer's `OnFailure=` alert (installed with issue #21)
   fires:

   ```sh
   python3 ops/crawl-completeness.py "$CRAWL_ROOT" --date "$CRAWL_DATE" || exit 1
   ```

   (Or, to keep the ZIP published but alert without failing the timer, replace
   `|| exit 1` with `|| notify-admin` / `|| logger -t crawl-completeness ...`.)
   CI note: `.github/workflows/ci.yml` runs bare `uv run pytest`, and pytest's
   `testpaths = ["tests"]` plus the default `python_files` patterns do not
   collect `ops/crawl-completeness.test.py` (hyphenated name). To run it in
   CI, change the pytest step to
   `uv run pytest tests ops/crawl-completeness.test.py --import-mode=importlib`
   or add `uv run python ops/crawl-completeness.test.py` as a step. Both are
   one-line edits outside this lane's owned globs.

## Checks run (2026-12-08, this worktree)

| Check | Command | Result |
|---|---|---|
| Unit tests | `uv run python ops/crawl-completeness.test.py` | **14 tests, OK** |
| Mutation check | sed EXIT_INCOMPLETE→EXIT_OK, re-run suite | FAILED (failures=7) — tests catch regression |
| Lint | `uv run ruff check ops/crawl-completeness.py ops/crawl-completeness.test.py` | All checks passed |
| Format | `uv run ruff format --check` (same files) | already formatted |

## Evidence

- `evidence/completeness-79/expected-chain-set.md` — how the expected set was
  determined, with the measured 61/61/none output.
- `evidence/completeness-79/demo-fail-output.txt` — 5/61 complete fixture →
  exit 1, all 56 incomplete chains named.
- `evidence/completeness-79/demo-pass-output.txt` — completed fixture →
  exit 0, PASS 61/61.
- `evidence/completeness-79/demo-min-complete-output.txt` — same partial
  fixture with `--min-complete 5` → exit 0 (threshold logic).

## Blockers / follow-ups

- None blocking. Follow-ups filed nowhere new (all within existing issues):
  the CI collection note above belongs to whoever owns `.github/workflows/`;
  the run-crawl.sh wiring belongs to the crawl-timer owner (issue #21).
- Not done (out of scope, per task): editing daily.py, run-crawl.sh, systemd
  units; no next build run.