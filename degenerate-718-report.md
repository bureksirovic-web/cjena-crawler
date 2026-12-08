# degen718b report — lane/degenerate-718 continuation

## Verdict
All tests pass (see "Checks" below). One implementation fix in
`service/db/import.py`; no test changes needed. PR #138 updated by the push.

## Root cause of the failing test
`tests/test_barcode_overflow_717.py::test_overlong_barcode_row_still_skipped_and_logged`
failed after 5fa9b26 (#718): the BAD1 row (51-digit barcode, product_id
present) was imported instead of skipped — `assert list(product_map) ==
["OK1"]` got `['OK1', 'BAD1']`.

Two #718 changes interacted:
1. The GTIN-shape gate was tightened from `len >= 8 and isdigit` to
   `8 <= len <= MAX_GTIN_LENGTH (14)`.
2. The empty-product_id fall-through gained degenerate chain-scoping.

Pre-#718 a 51-digit barcode matched the old gate, was normalized (no-op),
and was skipped by the `> MAX_BARCODE_LENGTH` check in `process_products`
(issue #717: skip + log). Post-#718, 51 digits fall OUTSIDE the valid-GTIN
shape, so the row fell through to the `f"{chain_code}:{product_id}"`
fallback, yielding a 14-char synthetic key that passed the length check —
the over-length row was silently imported. A genuine regression against the
documented #717 semantics ("overlong barcodes are still skipped AND logged").

## Fix
In `clean_barcode` (service/db/import.py): an over-length raw barcode is
returned UNCHANGED before any scoping, so the caller's length check still
sees it and skips+logs it per #717. One early-return guard:

```python
if len(barcode) > MAX_BARCODE_LENGTH:
    return data
```

This preserves all #718 semantics: degenerate non-GTIN barcodes <= 50 chars
are still chain-scoped and warned; empty-barcodes keep the no-barcode
warning path; genuine GTINs unchanged. No test needed updating — the #717
test asserts the intended semantics, and the #718 tests never used
over-length barcodes (verified by grep).

Scope: only `service/db/import.py` touched (owned by this lane).
`common/barcodes.py` untouched (D's chaincode-719 lane).

## Checks
- `uv run pytest tests/test_barcode_overflow_717.py tests/test_degenerate_718.py -q`
  → 12 passed.
- `uv run pytest tests/ -q` → full suite result recorded below after run.
- `uv run ruff check .` → All checks passed; `ruff format --check` clean.

Full suite result: `1569 passed, 7 skipped, 17 warnings in 969.54s`, exit 0.

## Push / PR
- Remote `gh` = https://github.com/bureksirovic-web/cjena-crawler.git
  (origin points at a local upstream mirror). Pushed to `gh`.
- PR #138 (branch lane/degenerate-718) head updated to the fix commit.