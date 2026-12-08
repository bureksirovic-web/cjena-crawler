# chaincode-719 — crawler-side validation of synthesized pseudo-EANs

Issue: bureksirovic-web/cjena-hr#719 (S3, web). Fix option (a): crawler-side
assertion/test that every chain's synthesized code matches the web parseId
charset. URL grammar on the web side stays untouched.

## What was built

- `common/barcodes.py`: `WEB_CHAIN_CODE_RE`, `is_web_chain_code()` and
  `synthesize_chain_code(chain, product_id)`.
  - empty/whitespace `product_id` -> `ValueError` (a `chain:` tail can never
    match the route's product-id pattern; the row is dropped with the error
    logged by the row-level callers).
  - `chain` outside `[a-z0-9]+([._][a-z0-9]+)*` -> logged warning ONCE per
    process, code kept as-is (no row loss). The set is module-private and
    resettable for tests.
- `crawler/store/base.py` `fix_product_data`: synthesis now goes through
  `synthesize_chain_code` (was `f"{self.CHAIN}:{data['product_id']}"`).
- `crawler/store/output.py` `product_row`: same, for the fallback branch.
- `tests/test_chain_code_charset.py`: enumeration test over every registered
  crawler's CHAIN and every `CHAIN = "..."` literal in `crawler/store/*.py`,
  pinning the known-violation list in BOTH directions; unit tests for the
  helper, the warning-once behaviour, the empty-product_id raise, the
  `product_row` fallback, and a restatement of the route's anchored pattern.

## Key finding (contradicts the issue's evidence)

The issue states "All 40+ current chain codes are safe (verified read-only:
lowercase/underscore/digits only)". That inventory missed one:
**`trgovina-krk`** (`crawler/store/trgovina_krk.py:24`) is hyphenated and
live: registered in `CRAWLERS` (crawler/crawl.py:93), added 2025-07-05
(3a9abfa), 754 stores in the daily run (crawler/cli/daily.py:72). Its rows
without a published barcode synthesize `trgovina-krk:<id>`, which parseId
splits at the last dash into ean `krk:<id>` -> no match -> every such product
URL 404s. So the gap is not purely hypothetical.

Why not fixed here: renaming the chain code is a data migration — the DB
keys chains by the crawl directory name (`service/db/import.py`:
`code = chain_dir.name`, `add_chain` by `chains.code`), and the live DB and
the daily expected counts (`crawler/cli/daily.py`) reference `trgovina-krk`.
Both files are outside this lane's ownership, and the rename would orphan
the existing chain row / duplicate it under a new code. Fixing the live 404s
needs either that migration or issue #719 option (b) (web-side grammar);
both are follow-up decisions for the tracker, not something this lane can
safely do unilaterally. Hence: warn-and-keep at synthesis time + a pinned
exception list, so the status quo is loud and any NEW violating chain fails
CI.

## Checks

- `uv run --frozen ruff check` + `ruff format --check`: green (own files).
- `uv run --frozen pytest -q -o addopts= tests/test_chain_code_charset.py
  tests/common/test_barcodes.py tests/crawler/store/test_anchor_date.py`:
  93 passed.
- Full project check via `lane-done` (ruff + full pytest).

## Ownership

Owned and committed: `common/barcodes.py`, `crawler/store/base.py`,
`crawler/store/output.py`, `tests/test_chain_code_charset.py`,
`chaincode-719-report.md`. NOT touched: `crawler/store/boso.py` (bosco-77),
`enrichment/stores.csv`. No chain codes invented. No DB writes (scratch DB
not needed; all tests are hermetic).

## Follow-ups filed

- bureksirovic-web/cjena-hr#748 (S3): trgovina-krk chain code violates the
  parseId charset — live 404s for its synthesized pseudo-EANs; needs
  chain-code migration or web-side grammar extension (#719 option (b)).