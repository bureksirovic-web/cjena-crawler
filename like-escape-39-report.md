# like-escape-39 report — cjena-crawler#39 (F08, S2)

**Issue:** bureksirovic-web/cjena-crawler#39 — "The v2 substring search
fallback concatenates user input into a LIKE clause without escaping SQL
LIKE metacharacters (%, _, \)."

## Root cause

`service/routers/v2.py`:

- `_search_matched_product_ids` built the substring LIKE pattern as
  `LIKE '%' || lower(immutable_unaccent($1)) || '%'` with the RAW query
  as `$1`. A query of "50%" became the pattern `%50%%` — a wildcard — so
  "50%" matched every row containing "50" followed by any character;
  "a_b" matched "axb"; a trailing backslash could escape the pattern's
  own closing `%`.
- `search_towns` had the same class of bug: `name_norm LIKE '%' || $1 || '%'`
  with raw folded input, in both the WHERE and the ORDER BY prefix branch.

SQL stayed parameterized (no injection of arbitrary SQL — only LIKE
semantics were broken), but the fallback matched unintended rows.

## Fix

- New helper `_escape_like(s)`: escapes the LIKE escape character first
  (`\` -> `\\`), then `%` -> `\%`, `_` -> `\_`.
- `_search_matched_product_ids`: LIKE operand now uses a separate bound
  parameter `$4` carrying the escaped input, with an explicit
  `ESCAPE '\'` clause. The trigram `%` operator and `<->` distance keep
  the raw `$1`, so similarity scoring is unchanged.
- `search_towns`: equality/prefix ORDER BY keeps the raw fold (`$1`);
  LIKE operands take the escaped fold (`$2`) with `ESCAPE '\'`.
- Parameterization preserved throughout: user input never enters SQL text.

## Tests (DB-free)

`tests/test_v2_search_39.py` — recording fake pool monkeypatched over
`v2._v2db` (same pattern as test_v2_akcija_wiring.py::FakeDB); a local
re-implementation of PostgreSQL LIKE+ESCAPE semantics (`pg_like`) proves
the matching behaviour without a database:

- (a) "50%" post-fix matches only literal "50%" rows, not "500 ml"
  (pre-fix wildcard behaviour demonstrated as a counter-check).
- (b) "a_b" does not match "axb".
- (c) `100\`, `100"`, `50%_\` do not break the query; backslash arrives
  doubled; user input never reaches SQL text (parameterization proof).
- (d) normal inputs ("kruh") pass through unchanged; SQL shape pinned
  for fuzzy and substring branches; towns search escapes its LIKE params.

One subtlety: the test module imports `service.routers.v2` lazily. A
collection-time import froze the module-level `_limiter` at the default
120/min before conftest's `client` fixture could patch settings, causing
~44 unrelated 429 failures in the full suite. The helper resets the
limiter to 100_000/min like the conftest fixture does. Verified by bisect:
with the lazy import, full suite is green.

## Acceptance check (quoted output)

```
$ uv run --frozen ruff check
All checks passed!
$ uv run --frozen pytest tests/test_v2_search_39.py -q -o addopts=
.......                                                                  [100%]
7 passed in 0.20s
```

Full suite: `797 passed, 6 skipped` (baseline 790 passed + 7 new tests).
Evidence: `evidence/like-escape-39/acceptance.txt`,
`evidence/like-escape-39/v2.py.diff`.

## Scope

- Owned files committed only: service/routers/v2.py,
  tests/test_v2_search_39.py, like-escape-39-report.md,
  evidence/like-escape-39/*.
- No demo services (:3210/:8123) touched. No other lanes' files touched.
