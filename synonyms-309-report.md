# crawler#309 — A1-BUCKETS#3 bucket synonyms (lane/synonyms-309)

Base: gh/main `9e6005a0` (fast-forwarded). Branch: `lane/synonyms-309`. Commit only; the orchestrator pushes via lane-done.

## What changed

### `service/basket_lines.py`
1. **Three verbatim `_QUERY_NAMES` entries** (per the ticket, string content exact; the file's double-quote style kept):
   - `"mlijeko 2,8"` → `("mlijeko 2,8", "trajno mlijeko 2,8", "mlijeko uht 2,8", "mlijeko 2.8")`
   - `"brasno t-550"` → `("brasno t 550", "brasno tip 550", "brasno glatko 550")`
   - `"jaja m"` → `("jaja m", "jaja vel m", "jaja velicina m")`
2. **Minimal tokenization fix (deviation, explained below; revised in the fix round):** `_passes_word_whitelist` tokenizes through `_whitelist_words`, which normalises digit-comma-digit to a dot and keeps digit-dot-digit as ONE token (`"2,8"`/`"2.8"` → `"2.8"`). `_words`, `_query_names` and the subset-matching engine are byte-unchanged.

### `tests/test_basket_lines.py`
New parametrized test `test_word_whitelist_bucket_synonyms` (9 cases) next to the existing `test_word_whitelist`, covering exactly the ticket's cases:
- `mlijeko 2,8`: `MILBONA TRAJNO MLIJEKO 2,8% 1L` → True; `MLIJEKO 2.8% 1L` → True; `MLIJEKO 3,2% 1L` → False; `MLIJEKO 8,2% 1L` → False
- `jaja m`: `JAJA L 10/1` → False; `JAJA VELIČINA M` → True
- `brasno t-550`: `BRAŠNO GLATKO 550` → True
- protected-token behavior (see below): `mlijeko bez laktoze 2,8` → `MLIJEKO 2,8% 1L` False; `MLIJEKO BEZ LAKTOZE 2,8%` True

### `CHANGELOG.md`
One entry under Unreleased (repo DoD item 6). The pre-commit hook refused it at first (not in the worktree's lane-owners); per the ticket instruction I appended `CHANGELOG.md` to the worktree's lane-owners file (`$(git rev-parse --path-format=absolute --git-dir)/lane-owners` — an untracked git-dir file, so no repo file outside my ownership changed) and noted it here.

## Tokenization deviation and reasoning

The ticket anticipated this: "if a query with a hyphen or comma-decimal cannot match through the existing tokenization, fix the MINIMAL tokenization needed (e.g. in `_words`)".

- **Hyphens needed no fix.** `brasno t-550` is a dict *key* looked up on the folded query string (not tokens), and the alternates contain no hyphen; `-`/`.`/`,`/`%` are already token separators, so `BRAŠNO T-550` and `BRAŠNO GLATKO 550` tokenize to the alternate words.
- **Comma-decimals DID need a fix.** `_words` splits on punctuation, so `"2,8"` and `"8,2"` both yield the token set `{"2","8"}` — order-insensitive. The ticket's case `mlijeko 2,8` vs `MLIJEKO 8,2% 1L` → False was therefore RED before the fix (proven in `evidence/synonyms-309/red.log`). Fix (as revised in the fix round below): normalize digit-comma-digit to a dot and keep digit-dot-digit as ONE token (`"2,8"`/`"2.8"` → `"2.8"`), making `"8.2"`/`"3.2"`/`"28"` distinct protected tokens while keeping both decimal spellings equivalent.
- **Why the join lives in the whitelist predicate, not in `_words`:** `_words` also feeds the DB-side candidate search (`_query_line_candidates` builds anchor/`matches_all` regexes from `_words(alternate)`, matched against `lower(immutable_unaccent(cp.name))` in v2.py). If `_words` itself joined decimals, the new alternates would produce the regex token `28`, which never occurs in raw names written `"2,8"` — the strict DB path would find zero candidates for `mlijeko 2,8`. With the join scoped to `_passes_word_whitelist`, the search side keeps the existing tokenization (`2` and `8` match inside `"2,8"` at word boundaries) and the whitelist predicate remains the single strict enforcement point — exactly the ticket's architecture ("strict whitelist token enforcement through `_QUERY_NAMES` only"). The matching engine (whole-word subset per alternate) is unchanged; existing entries contain no digit-decimals, so their behavior is bit-identical (the full pre-existing suite stays green, incl. `MLIJE DUKAT 1 l TRAJ.2,8% PET` → True for `mlijeko`).

## Protected-token behavior (`mlijeko bez laktoze 2,8`)

No such `_QUERY_NAMES` entry exists and adding one is out of the verbatim-three scope, so the behavior is tested **through the existing fallback mechanism**: `_query_names` returns `(query,)` for unknown queries, so the query's own words (`mlijeko`, `bez`, `laktoze`, `28` after the join) are required in the name. `MLIJEKO 2,8% 1L` → False (lacks `bez`/`laktoze`); `MLIJEKO BEZ LAKTOZE 2,8%` → True. Noted in the test's comment and here, per the ticket.

## Red → green evidence

- RED (before implementation, new tests only): `uv run --frozen pytest -q "tests/test_basket_lines.py::test_word_whitelist_bucket_synonyms"` → **2 failed, 7 passed** — exactly the two cases the fix targets (`MLIJEKO 8,2% 1L` wrongly True; `BRAŠNO GLATKO 550` wrongly False for `brasno t-550`). Saved: `evidence/synonyms-309/red.log`.
- GREEN (after implementation, FULL file): `uv run --frozen pytest -q tests/test_basket_lines.py` → **81 passed, 9 skipped, 1 warning in 0.82s**. Saved: `evidence/synonyms-309/green.log`.
- Cross-check (read-only): the other test files importing `basket_lines` (`test_alias602.py`, `test_basket_lines_rc2.py`, `test_basket_plan_qty.py`, `test_search_171_172.py`, `test_v2_public.py`) → **18 passed, 25 skipped**.

## Deferred items (per the binding parent DECISION)

Issue comments **7650583793**, **7650586836**, **7650587086** (bureksirovic-web/necesrazbojnice-crawler#309): the `requiredTokens` request field, its 422 validation, and the `requiredTokensEnforced` badge wiring are DEFERRED to a dependent ticket. This PR does NOT thread `requiredTokens` through `_validate_lines`/`QueryLine`/response — enforcement is through `_QUERY_NAMES` only.

## Do-not-touch confirmation

`service/routers/v2.py`, `_STAPLE_EXCLUSIONS`, `basket_opt.py`, UI copy and flexible substitution (C2) untouched. `git status` shows only: `service/basket_lines.py`, `tests/test_basket_lines.py`, `CHANGELOG.md` (lane-owners append, noted above), `synonyms-309-report.md`, `evidence/synonyms-309/*`.

## Blockers

None.

## Fix round (refuter finding, post-review)

**Finding (real, over-match):** round 1's `_whitelist_words` joined digit-`[.,]`-digit by *stripping* the separator, so `"28"` and `"2,8"` both normalized to `"28"` — a name like `"MILBO 28% MLIJEKO"` (28% fat) would pass the `"mlijeko 2,8"` whitelist.

**Fix (tests-first):**
- New regression case added: `("mlijeko 2,8", "MILBO 28% MLIJEKO", False)`. Confirmed RED before the fix: `1 failed, 9 passed` (evidence `evidence/synonyms-309/red-fix-round.log`).
- `_whitelist_words` now *normalizes* instead of strips: a digit-comma-digit becomes a dot (`_DECIMAL_COMMA.sub(".", ...)`) and a digit-dot-digit is kept as ONE token (`_WHITELIST_WORD = re.compile(r"\d+\.\d+|[^\W_]+")`). So `"2,8"` → `"2.8"`, `"28"` stays `"28"`, `"8,2"` → `"8.2"` ≠ `"2.8"` (round-1 regression stays fixed), `"28"` ≠ `"2.8"` (this round's fix). Non-digit dots remain separators (`"T.P."` → `{"t","p"}`), so the existing `"toaletni papir"` abbreviation test stays green — an intermediate attempt that kept every dot inside tokens broke `test_toilet_paper_abbreviation_matches_retailer_name` and was corrected before committing.
- `_words`, `_query_names` and the DB-side anchor construction are still untouched.

**Evidence:** RED `evidence/synonyms-309/red-fix-round.log` (1 failed, 9 passed); GREEN full file `evidence/synonyms-309/green-fix-round.log` → **82 passed, 9 skipped, 1 warning in 0.85s**. Cross-check of the other basket_lines-importing suites: 18 passed, 25 skipped.