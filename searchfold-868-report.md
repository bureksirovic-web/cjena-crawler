# searchfold-868 — ALL-UPPERCASE diacritic town search (cjena-hr#868, S3)

Lane: `searchfold-868` · worktree `~/worktrees/cjena-crawler/searchfold-868` ·
branch `lane/searchfold-868` · date 2026-12-08 · data clearance: public AGPL
code (class=code), no sensitive data.

## Verdict

**Root cause: the issue's literal repro strings were client-side
mis-encodings, not a fold gap.** `cjena.f_unaccent` is complete — measured
0 mismatches over all 6,791 register towns in upper-case form. The real
server-side dead-end in the same class is **whitespace padding** (`q=Čepin␣`
→ 0), fixed by trimming `q` in `search_towns` (the issue's own "while
there" item, same class as #820). No `f_unaccent` change, therefore **no
re-fold/re-import of stored `name_norm` rows is needed**.

## Diagnosis (DB-side, as the issue required)

Evidence: `evidence/searchfold-868/diagnose_fold.py` (re-runnable,
read-only) + `diagnosis-output.txt`; HTTP probes in `http-probe.md`.

1. **The fold is complete.** `cjena.f_unaccent` = `public.unaccent('public.unaccent', …)`
   (unaccent extension 1.1 + the standard 2,661-line rules file, which
   carries Č/Đ/Š and the combining marks U+0301/U+030C). Exhaustive check on
   the live `cjena` DB (read-only, as `cjena_ro`): for every one of the
   6,791 towns, `cjena.f_unaccent(lower(upper(name)))` == stored `name_norm`
   — **0 mismatches, 0 LIKE-misses**. NFD-decomposed input also folds
   (`'C' || U&'\030C' || 'EPIN'` → `cepin`).
2. **The issue's repro strings decode to non-towns.** `%C4%8CPIN` →
   **ČPIN** (U+010C + "PIN"; the E is missing — no town contains "cpin", so
   0 is the *correct* answer). `%C8%8CA` (issue comment) → `POPOVAȌA` with
   U+020C (O with double grave), not Č. Properly-encoded `ČEPIN`/`ČEPINSK`/
   `POPOVAČA` resolve on the live demo :8123 (httpx, exact encoding):
   2 / 1 / 2 results. The audit lane's "0 results" rows came from truncated
   percent-encodings, not from the server.
3. **The whitespace dead-end is real and reproducible.** `q='ČEPIN '` folds
   to `'cepin '` (trailing space kept) and the LIKE matches 0 rows; same for
   `' ČEPIN'`, `'cepin '`, and whitespace-only queries. This is the #820
   class and the one-line fix below.

## Fix chosen (smaller, safer)

`service/routers/v2.py` · `search_towns` only (+15 lines, docstring + 3 code
lines):

```python
q = q.strip()
if not q:
    return {"towns": []}
```

Rationale for NOT touching `f_unaccent` / `cjena_schema.sql`: the rules are
measured complete, so a schema change would be unverifiable surplus. The
trim mirrors the guard v1 product search already applies
(`service/routers/v1.py`: `if not q.strip(): return ...[]`) and is the
minimal change that closes the reproducible dead-end. `name_norm` is stored
folded with the SAME function the query uses, so exact/prefix/substring
matching of existing rows is unaffected — pinned by
`test_stored_name_norm_agrees_with_uppercase_fold`.

**Migration note:** none. No re-fold/re-import needed; stored `name_norm`
values were folded with the current function (verified above and by the
test). If `f_unaccent` rules ever change, a re-import WOULD be needed —
that risk is unchanged by this fix.

## Tests — `tests/test_search_fold_868.py` (6 tests)

Scratch DB via `tests/_db_provision.py` (per-run unique DB+role, never the
live cjena DB) with the REAL `service/db/cjena_schema.sql` (generated
`name_norm`, real `f_unaccent`) and the issue's case towns seeded; endpoint
called directly with an asyncpg-backed `_v2db` double (the established
`tests/test_basket_store_type_800.py` pattern — no HTTP server, no ports).

| test | what it pins |
|---|---|
| `test_uppercase_accented_query_resolves` | q=ČEPIN, q=ČEPINSK return the town(s) |
| `test_existing_case_variants_still_resolve` | Čepin/čepin/CEPIN/Cepin/ŠIBENIK/ĐAKOVO still resolve; exact match first |
| `test_trailing_whitespace_does_not_dead_end` | q='ČEPIN ' == q='ČEPIN' |
| `test_leading_and_mixed_whitespace_does_not_dead_end` | leading/tab/multi-space padding |
| `test_whitespace_only_query_returns_empty_list` | whitespace-only → [] |
| `test_stored_name_norm_agrees_with_uppercase_fold` | stored folds == uppercase folds (no re-import needed) |

## Falsification (revert → fail, restore → pass)

`evidence/searchfold-868/falsification-output.txt`:

- fix reverted: **2 failed, 4 passed** (the two whitespace tests fail;
  `q='ČEPIN '` dead-ends with `[]`).
- fix restored: **6 passed**.

The two uppercase/accented tests pass before AND after the fix — expected:
the fold was already complete, so they are regression guards pinning the
measured property, not the falsification axis. The falsification axis is the
trim, and it fails cleanly when reverted.

## Checks (touched files)

`evidence/searchfold-868/checks-output.txt`:

- `ruff check` + `ruff format --check` on `service/routers/v2.py`,
  `tests/test_search_fold_868.py`: clean.
- `ty check`: clean.
- existing town tests `tests/test_towns_117_fix.py`,
  `tests/test_town_filter.py`: **12 passed, 1 skipped** (the skip is the
  documented data-dependent one; no regression).

## Commit / CI status

Committed locally on `lane/searchfold-868` ONLY (CI HOLD, operator 19:2x
CET): no push, no PR, no lane-done. Owned files only:
`service/routers/v2.py`, `tests/test_search_fold_868.py`,
`searchfold-868-report.md`, `evidence/searchfold-868/*`.
`service/db/cjena_schema.sql` untouched (no f_unaccent change).

## Needs a new issue?

1. **Issue-comment correction (cjena-hr#868):** the repro table's
   `%C4%8CPIN` / `%C8%8CA` strings are mis-encoded (ČPIN / POPOVAȌA); worth
   a comment on the issue so the audit record matches the measurement.
2. **Demo process staleness (ops, not code):** the :8123 demo process
   (started 18:59:38) predates HEAD 5d87965 (19:12:08) — a #841-class stale
   process. It happens to run identical town-search code, so no behaviour
   delta was observed, but the deploy should be refreshed. Filed as nothing
   here (outside owned files); orchestrator may want an ops note.
3. **No fix needed for the fold itself** — measured complete; no follow-up
   issue for f_unaccent.