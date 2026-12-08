# How the expected chain set was determined (cjena-hr#79)

Determined 2026-12-08 in worktree `/home/tomi/worktrees/cjena-crawler/completeness-79`
(branch `lane/completeness-79`). **Not ambiguous** — measured, not guessed.

## Method

Chains are enumerated in two places in the repo, and the repo keeps them equal
by invariant:

1. `crawler/crawl.py` — `CRAWLERS` dict, exposed via `get_chains()`
   (line 149: `return list(CRAWLERS.keys())`).
2. `crawler/cli/daily.py` — `EXPECTED: dict[str, tuple[int, int, int]]`, the
   per-chain (stores, products, prices) baseline. `main()` refuses to run when
   any registered chain lacks an EXPECTED entry
   (`parser.error(f"No EXPECTED entry for: ...")`, daily.py line ~602), and
   `tests/crawler/test_daily.py::test_expected_covers_all_chains` enforces the
   same invariant in CI.

Measured on this branch (2026-12-08):

```
$ uv run python -c "
from crawler.crawl import get_chains
from crawler.cli.daily import EXPECTED
c, e = set(get_chains()), set(EXPECTED)
print(len(c), len(e), sorted(c ^ e) or 'none')"
61 61 none
```

So the expected set = the 61 `EXPECTED` keys (= the 61 registered chains).
`ops/crawl-completeness.py` reads the `EXPECTED` keys directly from daily.py
via AST (single source of truth, no copy) and cross-checks `get_chains()`
when importable, warning on divergence rather than guessing.

## Caveats recorded, not hidden

- Issue #79's text says "38 chains"; that predates the NN 101/2026 registry
  expansion (#632, PR #98, and later adapter PRs). The repo now has 61.
- The 21+ NN-101-chain EXPECTED entries are hand-maintained **lower bounds**
  from adapter-lane evidence runs ("0 = not documented, ungated until the
  first full run establishes a baseline", daily.py comments; #23/#643 pattern).
  For those chains "complete" means >= 95% of a documented lower bound. That
  is the baseline the repo itself uses; the check does not invent stricter or
  looser numbers.
- `THRESHOLD = 0.95` (daily.py) is read from the file, not duplicated: a
  chain counts as complete only when each of stores/products/prices is
  >= 95% of its EXPECTED value, mirroring `daily.is_complete` exactly.