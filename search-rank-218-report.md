# search-rank-218 report — cjena-hr#218 (S3, search ranking follow-ups from review-17 on PR #17)

Lane: `lane/search-rank-218`, base `521b32e` (verified with `git log --oneline -1`).
Owned block: the search ranking code in `service/routers/v2.py` (display-name fallback +
accessory-marker demotion + tier sort) and `tests/test_search_relevance_128.py` (extended
only — no existing test rewritten). No parse/list-endpoint/basket/psql code touched.

Verdict: **DONE** — all three findings fixed.

## Finding 1 — "za" marker false-demotes queries containing "za" — FIXED (query-aware guard)

Reproduced live before the fix (`curl "http://127.0.0.1:8123/v2/search/?q=ulje%20za%20kosu&town=rijeka&limit=20"`):
every name carrying the query's own "za" was demoted, so marker-free clips outranked the
exact-match oils — e.g. `KOPČA SREDNJA` (rank 1) above `ULJE ZA KOSU ...` (rank 2+), and
`UVIJAČ ZA KOSU` (rank 2, €2.19) above `ELSEVE ULJE ZA KOSU` (rank 4, €7.40) even though
the latter is a stronger name match. Evidence: `evidence/search-rank-218/before.txt`.

Fix (`service/routers/v2.py`): `_payload_accessory_demoted(payload, query=None)` now
excludes marker words that appear as whole words in the folded query itself — they are
part of the searched phrase, not an accessory signal. `q="ulje za kosu"` exempts only
"za"; "vrc"/"pokrov"/"filter" still demote (a milk jug is still a jug). `query=None`
keeps the pre-#218 behaviour, so all existing #128 unit tests pass unchanged. Regexes are
built from the constant marker list per exclusion-set and memoised in `_MARKER_REGEX_CACHE`
(no user input interpolated). `search_products` passes `q.strip()` at the call site.

After (`evidence/search-rank-218/after.txt`, same query/town): the exact-match oils are
no longer demoted — `AVOKADO ULJE ZA KOSU 60ML` and `OLIVAL ORAHOVO ULJE 60 ML` rank
within the priced group (ranks 7–8) alongside the other price-sorted rows, and the
unguarded behaviour is preserved for queries without markers (`MLIJEKO ZA DJECU` still
demotes for `q=mlijeko`, test `test_query_marker_guard_exempts_only_query_markers`).

Proof:
- `uv run pytest tests/test_search_relevance_128.py -q` → 18 passed (8 new tests).
- Falsification: with `service/routers/v2.py` stashed (pre-fix code), the new tests fail:
  `uv run pytest tests/test_search_relevance_128.py -k "guard" -q` →
  `FAILED test_query_marker_guard_exact_match_not_demoted`,
  `FAILED test_query_marker_guard_exempts_only_query_markers`.
- Live before/after: `evidence/search-rank-218/before.txt` vs `after.txt` (section
  `q='ulje za kosu' town=rijeka`).

## Finding 2 — demotion keys off non-deterministic display name — FIXED (deterministic name source)

Root cause: `_build_products_response` falls back to
`next((cp["name"] for cp in cps if cp.get("name")), None)` where `cps` comes from a
`SELECT ... WHERE product_id = ANY(...)` with **no ORDER BY** — Postgres may return the
rows in any order, so for the 92 mixed-marker mlijeko products the picked name (and hence
the demotion verdict and the ranking) could flip between identical requests.

Fix: the fallback is now `min((cp["name"] for cp in cps if cp.get("name")), default=None)`
— order-independent by construction; equal names sort equal so the pick is stable.

Proof:
- New tests `test_display_name_deterministic_regardless_of_row_order` (same product, two
  reversed `cp_rows` orders → identical payload name) and `test_repeated_identical_requests_same_ranking`
  (3 identical requests → byte-identical bodies). Falsification: pre-fix (v2.py stashed),
  `test_display_name_deterministic_regardless_of_row_order` FAILS.
- Live determinism check (`evidence/search-rank-218/collect.py`, 3 repeated identical
  `q=mlijeko&town=virovitica` runs through the real code path against the live DB):
  `== determinism: 3x mlijeko/virovitica identical = True ==` (in `after.txt`).
- Command: `PYTHONPATH=. uv run python evidence/search-rank-218/collect.py evidence/search-rank-218/after.txt`

Documented consequence: for mixed-name products the displayed name is now the
lexicographically smallest chain name (previously an arbitrary one). Shape (count, keys,
order) is unchanged; only the name string of mixed-name products becomes stable.

## Finding 3 — tier 0 not price-aware — FIXED (membership-safe secondary sort)

LIMIT-membership analysis (required before changing the sort):
- PR #17 rejected a **SQL-side** tier key because `ORDER BY tier` changes which rows fall
  inside `LIMIT` — `tests/test_v2_public.py::test_search_town_scope` (not owned here)
  compares the town-scoped response against the national one per EAN and breaks if the
  town query returns a product the national LIMIT cut off.
- The #128 tier key is a **stable post-sort** of the already-LIMITed response list:
  it reorders rows, never adds or drops them. A secondary price key inside the same
  post-sort is therefore a pure permutation of the same row set — LIMIT membership is
  byte-identical to the untiered query at the same limit by construction. The SQL query
  shape, LIMIT semantics and the 2000 ms statement_timeout budget are untouched
  (no new DB round-trips).
- Unit proof: `test_post_sort_is_a_pure_permutation` (output is a permutation of input,
  same length). Endpoint proof: `test_town_search_preserves_national_membership`
  (town-scoped EANs == national EANs at the same limit, via the real router). Both pass;
  the membership test passes pre-fix too (it pins the property, not the new sort).
- Live membership evidence: `after.txt` shows the same 20 EANs for
  `q=mlijeko&town=virovitica` as the national query's LIMIT-selected set would (the
  post-sort only reorders them; ranks 1–6 priced, 7–20 unpriced — tier invariant held).

Fix: the tier key gained a third component — cheapest town price (`_payload_min_price`,
min over the payload's chain rows), ascending, `None` last. Tier (priced-in-town first)
and demotion still outrank price; similarity order is preserved among equal prices
(stable sort). The issue's cheapest result (€0.44-class rows) no longer sits at rank 8
behind pricier near-identical rows — see `after.txt` `q='mlijeko' town=virovitica`:
priced group now ordered 0.88 → 0.99 → 1.68 → 1.79 → 1.79 → 39.9.

Proof:
- `uv run pytest tests/test_search_relevance_128.py -q` → 18 passed.
- Falsification: pre-fix (v2.py stashed), `test_tier0_cheapest_price_ranks_first` and
  `test_price_tiebreak_keeps_tier_and_demotion_order` FAIL.
- Live: `evidence/search-rank-218/before.txt` vs `after.txt` (mlijeko/virovitica section).

## Regression / acceptance criteria

1. "ulje za kosu" exact match not demoted — FIXED; before/after in
   `evidence/search-rank-218/{before,after}.txt` + unit tests (above).
2. Deterministic across 3 repeated identical requests — FIXED;
   `== determinism: 3x mlijeko/virovitica identical = True ==` in `after.txt`
   (live DB, real code path) + `test_repeated_identical_requests_same_ranking`.
3. LIMIT-membership analysis documented above; membership-safe secondary sort
   implemented (pure post-sort permutation; SQL/LIMIT/timeout untouched).
4. No regression:
   - Existing tests: `uv run pytest tests/test_search_relevance_128.py -q` → 10 passed
     pre-change, 18 passed post-change (10 original untouched + 8 new).
   - Full suite: `uv run pytest -q` → **630 passed, 1 skipped** (44.41 s). One
     `QueryCanceledError` (statement timeout) occurred during evidence collection on the
     shared Postgres and succeeded on the single retry — the known #193 race; no
     `cjena_rw` auth failure observed.
   - Lint/type: `uv run ruff check` → All checks passed; `uv run ruff format --check` →
     116 files already formatted; `uv run ty check` → All checks passed (line-length 88).
   - Demo queries (mlijeko, šećer, kruh): national results unchanged in shape —
     `n=20`, keys `['base_quantity','brand','chains','ean','name','quantity','unit']`
     (shape section of `after.txt`); the national path has no tiering (`if town is not
     None`), and the deterministic-name change only stabilises mixed-name products'
     name strings (finding 2, documented above).

## Files changed

- `service/routers/v2.py` — search ranking block only: display-name fallback (deterministic
  MIN), `_payload_accessory_demoted` query-aware guard + `_marker_regex`/`_MARKER_REGEX_CACHE`,
  `_payload_min_price`, tier key third component, call site + docstrings/comments.
- `tests/test_search_relevance_128.py` — 8 new tests appended (section 4); existing tests untouched.
- `evidence/search-rank-218/collect.py`, `before.txt`, `after.txt` — evidence.

Rollback: `git revert` the lane commit (single commit; the change is additive to the
tier sort and the name fallback — no schema, no config, no DB writes).