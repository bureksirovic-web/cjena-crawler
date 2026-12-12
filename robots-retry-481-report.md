# robots-retry-481 report — robots.txt fetch failure is not retryable (issue #481)

Lane: robots-retry-481 · Branch: `lane/robots-retry-481` · Base: `961c583c` (main)
Issue: bureksirovic-web/necesrazbojnice-crawler#481 (S2 robustness)
Guide: /tmp/cr-481-guide.md (ENRICHED, codex gpt-6.3-astra, authoritative)

## The bug

`_ensure_robots()` in `crawler/store/zadar.py` (L412 at base) and
`crawler/store/skupnjak.py` (L193 at base) set `self._robots_loaded = True`
**before** the robots.txt fetch, regardless of the fetch outcome. If the first
fetch failed (transient network error / 5xx), the "loaded" flag was already
cached as successful: every later call on the same instance short-circuited
(`if self._robots_loaded: return`), `_robots` stayed `None` (fail-open,
`_robots_allow` returns True), and the crawler proceeded without honoring
robots.txt forever — never re-attempting, even if the site later published
exclusions.

## The fix

Mirrors the proven vukovic pattern (`crawler/store/vukovic.py` L189–202,
PR #477 "Luna r1"; the same fix already landed for shibenik under #435):

- Move `self._robots_loaded = True` from before the fetch to immediately
  after `self._robots = parser` (i.e. set only after a successful fetch AND
  parse).
- Failure semantics unchanged: `CrawlerBlocked` (e.g. 403) still propagates
  immediately; ordinary fetch exceptions still log "allowing all" and the
  current run proceeds fail-open — but the flag stays unset, so the next run
  retries.
- Success caching unchanged: a successful fetch (permissive or empty) sets
  the flag and the early-return guard prevents refetching.
- No retry loop, immediate second request, per-run reset or cache
  expiration introduced.

Files changed (exactly four production/test files + evidence + docs):

| File | Change |
|---|---|
| `crawler/store/zadar.py` | `_ensure_robots`: flag assignment moved after successful parse; docstring notes retryable semantics |
| `crawler/store/skupnjak.py` | same |
| `tests/test_zadar.py` | new `test_robots_fetch_failure_is_retryable` after `test_robots_missing_allows_all` |
| `tests/test_skupnjak.py` | new `test_robots_fetch_failure_is_retryable` after `test_robots_missing_allows_all` |

Not touched: vukovic.py / test_vukovic.py (reference), constructors,
`_robots_allow()`, `iter_stores()`, index discovery, CSV parsing, download
logic, exception handling, logging, URL construction, blocked-state
handling, shared infrastructure, schemas, other adapters.

## Red-first evidence

`evidence/robots-retry-481/pytest-red.txt` — both new tests fail at base
`961c583c` exactly as the guide predicted:

```
>       assert crawler._robots_loaded is False
E       assert True is False
2 failed in 0.34s   (EXIT=1)
```

The first run proceeds fail-open (1 store yielded, `blocked is False`), but
the flag was wrongly cached True; the retry assertions would then never run.

## Green evidence

`evidence/robots-retry-481/pytest-green.txt` — after the fix:

```
2 passed in 0.31s   (EXIT=0)
```

Both tests now assert the full contract: failed first fetch leaves
`_robots_loaded is False` and `_robots is None`; the second run on the same
instance re-fetches robots.txt, honors `Disallow: /`, raises `CrawlerBlocked`,
and sets the flag True only on that successful second fetch
(`attempts == [robots_url, robots_url]`).

## Proof commands and results

| Check | Command | Result |
|---|---|---|
| New regressions | `uv run pytest -q tests/test_zadar.py::test_robots_fetch_failure_is_retryable tests/test_skupnjak.py::test_robots_fetch_failure_is_retryable` | RED 2 failed → GREEN 2 passed |
| Adapter suites | `uv run pytest -q tests/test_zadar.py tests/test_skupnjak.py tests/test_vukovic.py` | 66 passed |
| Full suite | `uv run pytest -q` | 3644 passed, 471 skipped, 0 failed (261 s) |
| Lint | `uv run ruff check` | All checks passed |
| Format | `uv run ruff format --check` | 459 files already formatted |
| Typecheck | `uv run ty check` | All checks passed |
| Whitespace | `git diff --check` | clean |

Diff stat (scope check): `crawler/store/zadar.py` +7/-1 region,
`crawler/store/skupnjak.py` +7/-1 region, `tests/test_zadar.py` +49,
`tests/test_skupnjak.py` +43 — 4 files, 104 insertions, 2 deletions
(+ evidence, report, CHANGELOG added separately).

## Edge cases covered by the tests / preserved behavior

- Transient network exception (OSError) → flag False, `_robots` None,
  current run proceeds permissively (existing `test_robots_missing_allows_all`
  still green in both modules).
- `CrawlerBlocked` from `fetch_text` (403) propagates immediately, flag
  unset; zadar's existing 403 regression (`test_robots_403_blocks_chain`)
  untouched and green.
- Successfully fetched restrictive robots.txt sets the flag True even when
  the exclusion check blocks the crawl (second-run assertions).
- Existing disallow/404 tests untouched and green.

## Rollback

`git revert <this commit>` on the branch — pure adapter change, no schema,
DB, dependency or config impact.