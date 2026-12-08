# daily-expected-643 report — issue bureksirovic-web/cjena-hr#643

**Verdict: already resolved on `gh/main` by PR #98 (commit 6a40b4d); this lane
verified the fix and records the evidence. No code change was needed.**

## What the issue asked

Issue #643 (filed 2026-12-08T00:13:45Z) reported that the registry lane
registered 18 NN 101/2026 chains in `crawler/crawl.py` CRAWLERS but never added
the matching EXPECTED entries in `crawler/cli/daily.py` (daily.py was outside
the registry lane's owned globs). That blocked the daily runner
(`parser.error("No EXPECTED entry for: ...")`) and the test
`tests/crawler/test_daily.py::test_expected_covers_all_chains`.

## What actually happened

PR #98 "Register NN 101/2026 price-list adapters in CRAWLERS + display names
(cjena-hr#632)" (commit 6a40b4d, merged 2026-12-08T00:34:34Z — 21 minutes
after the issue was filed) included the daily.py update itself: 21 EXPECTED
entries (the 18 registry chains plus auto_hrvatska #93, babycenter #97,
deichmann #94, which merged mid-lane). The issue's premise ("never updated")
was stale by the time this lane started (01:53 local).

## Verification on this lane's branch (== gh/main tip 2d56ff5)

All checks run 2026-12-08 ~02:00 local in worktree
`/home/tomi/worktrees/cjena-crawler/daily-expected-643`, branch
`lane/daily-expected-643` (fast-forwarded onto gh/main before verification):

| Check | Command | Result |
|---|---|---|
| Target test | `uv run pytest tests/crawler/test_daily.py -k expected_covers` | **1 passed** (evidence/daily-expected-643/target-test.log) |
| Coverage | `set(get_chains())` vs `set(EXPECTED)` | 59 chains / 59 entries, missing=[], extra=[] (evidence/daily-expected-643/coverage-check.log) |
| Daily runner | `uv run python -m crawler.cli.daily status /tmp/daily-643-status --json` | exit 0, no "No EXPECTED entry" hard-fail |
| ruff check | `uv run --frozen ruff check` | clean |
| ruff format | `uv run --frozen ruff format --check .` | 216 files already formatted |
| ty | `uv run --frozen ty check` | All checks passed (ty 0.0.83) |
| Full suite | `uv run --frozen pytest -q -o addopts=` | **1378 passed, 7 skipped, exit 0** (550 s; evidence/daily-expected-643/pytest-full.log) |

The registry lane's verified patch
(`evidence/registry-main/daily-expected.patch`, committed by #98) no longer
applies cleanly (`git apply --check` fails) precisely because it was already
applied in the same PR — consistent with the fix being in main.

## Files changed by this lane

Docs/evidence only (owned globs): this report + `evidence/daily-expected-643/`.
The PR records the verification and closes #643 on merge; the functional fix
is already in main via #98.

PR: https://github.com/bureksirovic-web/cjena-crawler/pull/112 (opened via
lane-done; CI watch output in evidence/daily-expected-643/ci-watch.log).
Not merged — merge gate enforced in code.

## Blockers

None.
