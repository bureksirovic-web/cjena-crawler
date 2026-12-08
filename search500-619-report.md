# cjena-hr#619 — `/v2/search/` HTTP 500 for multi-word queries (`q="pasta za zube"`, `town=virovitica`)

**Verdict: NOT already fixed on main — a real fix was implemented.**

## Symptom

`GET /v2/search/?town=virovitica&limit=24&q=pasta%20za%20zube` returned HTTP 500
(text/plain "Internal Server Error") on the live deployment; the client page fell
back to "Veza s API-jem cijena nije dostupna." The catalog plainly contains dental
paste products, and other ("ten staples") searches worked.

## Verification on current main (step 1)

Reproduced against the live cjena DB (977,199 `chain_products` rows) with the
**current main checkout** (HEAD `5611a96`), read-only (`cjena_ro`), on a scratch
port (8147 — never :3210/:3211/:8125/demo-frozen-*):

```
BEFORE (unfixed main): HTTP 500 in 2.02 s   (evidence/search500-619/before_http.txt)
```

So the bug was still present on main; the "already fixed" hypothesis is refuted by
measurement. Evidence in `evidence/search500-619/`.

## Root cause

The v2 search predicate ORs a pg_trgm `%` branch with a LIKE substring branch. The
`%` branch's candidate-set size is governed by the pool-wide
`pg_trgm.similarity_threshold` (0.15, `service/db/ro.py`). Issues #166/#167 already
raised the threshold **transaction-locally to 0.3 for queries ≤5 base characters**,
because at 0.15 short queries share trigrams with most of the table and the scan is
cancelled by the 2 s `statement_timeout`.

A **multi-word** query hits the same explosion: `pasta za zube` combines several
common words, so at 0.15 the `%` branch matches a huge candidate set. Measured on the
live DB (`evidence/search500-619/root_cause_sql.txt`):

- 3,859 matched product_ids, **2,358 ms** wall time → cancelled at the 2 s budget → 500.
- EXPLAIN ANALYZE (30 s budget): 2,440 ms; BitmapOr of two bitmap index scans; the `%`
  branch alone returned **296,194 index rows** (290,432 removed by recheck).

The existing short-query rule only looked at *length*, so a 12-character multi-word
query fell through to 0.15.

## Fix (minimal, `service/routers/v2.py`)

`_fuzzy_set_config` now raises the threshold to 0.3 for **multi-word queries too** —
the same override the short queries have used since #166/#167:

```python
if _query_base_len(q) <= _SHORT_QUERY_MAX_LEN:
    return (("pg_trgm.similarity_threshold", _SHORT_QUERY_FUZZY_THRESHOLD),)
if len(q.split()) > 1:
    return (("pg_trgm.similarity_threshold", _SHORT_QUERY_FUZZY_THRESHOLD),)
return ()
```

Single long words keep the 0.15 pool default, so the typo tolerance that
`tests/test_v2_public.py::test_search_typo_tolerance_and_chain_filter` relies on is
**unchanged**. No DB-schema, config, or other-file changes.

## After (step 2) + ranking safety

```
AFTER (fixed): HTTP 200 in ~0.8–1.1 s, 24 relevant dental products returned
               (evidence/search500-619/after_http.txt)
```

Raising to 0.3 keeps the **identical top-24 ordering** for the issue repro
(`evidence/search500-619/ranking_equivalence.txt`), so the fix changes no ranking —
it only prevents the timeout. Single-word controls (`mlijeko`, `sir`, `pasta`) return
200 both before and after.

## Regression test

`tests/test_search500619.py` — pins the policy deterministically (no DB) and adds
integration + live-DB timing proofs that skip when their DB is unavailable:

- `test_multiword_queries_take_the_threshold_override` — core guard; the issue query
  `pasta za zube` and siblings get the 0.3 override.
- `test_single_long_word_keeps_pool_default` — long single words stay at 0.15.
- `test_short_and_multiword_boundaries`, `test_nfd_multiword_query_takes_the_override`.
- `test_search_passes_override_for_multiword_fuzzy` — wiring guard (override reaches
  the DB for `fuzzy=True`, absent for `fuzzy=False`).
- `test_multiword_queries_answer_200_on_test_db`, `test_issue_repro_with_town_answers_200`.
- `test_live_multiword_queries_within_statement_timeout` — live-DB timing proof.

All 8 pass (`uv run pytest tests/test_search500619.py`).

## Checks (targeted only, per operator 21:45 — no full-suite re-run)

- `ruff check` + `ruff format --check` on `service/routers/v2.py` and
  `tests/test_search500619.py`: clean.
- `ty check` on both files: clean.
- Targeted tests: `tests/test_search500619.py` (8 passed), `tests/test_v2_public.py`
  (20 passed alone). Note: running `test_search_trgm.py` + `test_v2_public.py`
  together shows 6 pre-existing failures (test-isolation/ordering, `KeyError:
  'scope'` etc.) that reproduce identically on clean HEAD — **not caused by this
  change**.

## Rollback

`git revert` the single commit (only `service/routers/v2.py` + the new test file +
evidence). No schema or data migration; safe to redeploy.