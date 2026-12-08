# psql-fix-686 report — cjena-hr#686: apply the #31 re-import no-op fix to the fork

## Verdict

**DONE.** `add_many_prices` in `service/db/psql.py` no longer uses a bare
`ON CONFLICT DO NOTHING`: a corrected re-import now lands (guarded
`DO UPDATE`), an unchanged re-import is a zero-row no-op, and
intra-statement duplicate keys cannot error ("cannot affect row a
second time", review-60 S2). 4 scratch-DB tests pass on local PostgreSQL
18.6 with `CJENA_REQUIRE_DB=1`; 3 of the 4 fail without the fix
(falsification run recorded below). Full lane check
(`ruff check && pytest -q -o addopts=`) green.

## What changed

`service/db/psql.py` only (owned file):

1. **Guarded conflict clause** on the prices INSERT (~line 794 before the
   change): `ON CONFLICT DO NOTHING` →
   `ON CONFLICT (chain_product_id, store_id, price_date) DO UPDATE SET`
   the 8 mutable columns (`regular_price`, `special_price`, `unit_price`,
   `best_price_30`, `anchor_price`, `available`, `special_sale_type`,
   `anchor_price_date`) `WHERE <prices cols> IS DISTINCT FROM
   <excluded cols>`. Same guarded form as the #43 precedent already in
   this file (`add_many_chain_products`). The provenance columns
   (`source_file`, `source_row`, `published_date`, `source_url`) are
   deliberately **not** in the update set: the first import's provenance
   stays attached to the row.
2. **First-wins dedupe** of the input batch at the top of
   `add_many_prices`: a dict pass keyed on
   `(chain_product_id, store_id, price_date)` keeps the FIRST row per key.
   This is the review-60 S2 requirement — under `DO UPDATE`, two rows of
   ONE statement hitting the same conflict key error with "cannot affect
   row a second time", which the old bare `DO NOTHING` silently tolerated.
   First-wins preserves the old `DO NOTHING` winner semantics exactly (the
   first row of a duplicate pair was inserted, later ones skipped), so
   measured importer proofs stay green: `tests/crawler/store/test_europa92.py`
   pins `n_anchor == 32433`, and a last-wins variant was measured to break
   it (32432 — the malformed no-anchor duplicate row would win instead of
   the anchored first row). The dict pass is the same pattern the importer
   uses for chain products (issue #100 P2); placed here so every caller is
   protected, including `process_prices` (which does not dedupe today).

**Rowcount semantics:** with the `WHERE` guard, unchanged rows are
excluded from the count, so the returned rowcount is inserted + updated.
"Expected N rows" warnings at callers stay meaningful; an unchanged
re-import still returns 0.

**No bare `ON CONFLICT DO NOTHING` remains** in `service/db/psql.py`
(verified by grep; the remaining mentions are docstrings describing the
old behavior).

## Draft patch origin

The fix is the verified patch drafted at
`/home/tomi/Research/jobs/2026-12-06-cjena-hr/upstream-bug/fix-31-reimport-noop.patch`
(upstream senko/cijene-api#31, merged upstream via PR #672,
`git apply --check` clean on pin c88ca36), applied to the fork and adapted:

- conflict key verified against the fork schema:
  `UNIQUE (chain_product_id, store_id, price_date)` at
  `service/db/psql.sql:148` (the issue body cites psql.sql:121; the
  constraint is at 148 in the fork's file);
- the patch's dedupe requirement (review-60 S2) is implemented here as a
  Python-side first-wins dict pass rather than left to the caller; the
  issue body suggested "last-wins", but the measured constraint is the
  existing importer proof `tests/crawler/store/test_europa92.py`
  (`n_anchor == 32433`), which depends on the FIRST row of a duplicate
  pair winning — exactly the old DO NOTHING semantics. A last-wins
  variant was measured to break it (32432: the malformed no-anchor tail
  row would win over the anchored row that precedes it).
- comment references updated to the fork's issue numbers (#31 upstream /
  #686 fork; #43 precedent kept).

## Tests

`tests/test_reimport_686.py` — scratch-DB only (per-run
`tests/_db_provision.py` pattern; the live cjena DB is never touched),
SKIP without local postgres unless `CJENA_REQUIRE_DB=1`:

| test | proves |
|---|---|
| `test_corrected_reimport_lands` | (a) corrected re-import UPDATEs the row; rowcount 1; stored price is the corrected one |
| `test_unchanged_reimport_is_a_zero_row_noop` | (b) unchanged re-import: rowcount 0, same row id, same values |
| `test_intra_statement_duplicates_do_not_error` | (c) one statement with the same key twice: no error, exactly 1 row, FIRST value wins (old DO NOTHING semantics) |
| `test_dedupe_winner_is_first_not_last` | dedupe winner is deterministic (first occurrence, incl. provenance column) |

Measured 2026-12-08, PostgreSQL 18.6, `CJENA_REQUIRE_DB=1`:

```
tests/test_reimport_686.py ....                                 [100%]
4 passed in 7.67s
```

**Falsification 1** (dedupe removed, guarded DO UPDATE kept):

```
2 failed, 2 passed in 8.51s
FAILED test_intra_statement_duplicates_do_not_error (CardinalityViolationError)
FAILED test_dedupe_winner_is_first_not_last         (CardinalityViolationError)
```

i.e. intra-statement duplicates hit PostgreSQL's "cannot affect row a
second time" under DO UPDATE without the dedupe — the review-60 S2 hazard.

**Falsification 2** (whole fix stashed, bare DO NOTHING restored):

```
1 failed, 3 passed in 9.15s
FAILED test_corrected_reimport_lands (correction dropped, rowcount 0)
```

The dedupe tests pass under bare DO NOTHING by design (it tolerated
intra-statement duplicates and kept the first row); they pin the
same semantics the guarded version must now preserve.

The unchanged-data no-op test passes with and without the fix by design:
it pins the shared semantics (re-import of unchanged data inserts
nothing).

## Not changed (owned-file boundary) + follow-up

- `service/db/import.py` is NOT owned by this lane. Its
  `PriceImportSummary` docstring (~line 209) still says
  "``add_many_prices`` is ON CONFLICT DO NOTHING, so a re-import of
  unchanged data inserts nothing" — the claim still holds under the guard
  (unchanged rows are no-ops), but the mechanism name is stale. Filed as
  bureksirovic-web/cjena-hr#688 instead of editing an unowned file.
- `tests/test_freshness_import.py::test_reimport_does_not_change_the_freshness_row`
  mentions DO NOTHING in its docstring but mocks `add_many_prices`, so it
  passes unchanged; left alone (unowned).
- No crawler/store adapter, no `service/routers/v2.py`, no live DB, no
  :3210/:3211/:8123/:8125 touched.

## Rollback

`git revert` the single commit on `lane/psql-fix-686`; the change is
confined to one SQL conflict clause + a Python dedupe pass, both additive
to the schema. No migration, no data rewrite.