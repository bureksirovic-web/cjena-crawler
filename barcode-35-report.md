# barcode-35 report — issue #35 (F02, S1): restricted-circulation barcodes merged across chains

Lane: `barcode-35` · worktree `/home/tomi/worktrees/cjena-crawler/barcode-35` · branch `lane/barcode-35`
Repo: bureksirovic-web/cjena-crawler · data clearance: public code only, no DB, no live API touched.

## Verdict

FIXED. Restricted-circulation (non-GS1) barcodes are now resolved **per chain**
(chain-scoped map key, raw digits preserved); genuine GS1/EAN codes keep their
global cross-chain resolution. `common/barcodes.py` already preserved raw digits
for restricted codes (it leaves them un-stripped); the merge bug was in the
import path, which keyed the GLOBAL product map (`products.ean`, UNIQUE) by the
code alone regardless of restriction status.

## The bug (located by content — audit cites were stale)

- `common/barcodes.py:77` (`if not stripped or _is_restricted(stripped):`) —
  `normalize_barcode` correctly leaves restricted codes as-is (raw digits
  preserved). No change needed to this behaviour; only a public predicate was
  added so other modules can classify without re-implementing the rule.
- `service/db/import.py` `process_products()` — the product-map resolution:
  `barcodes` (seeded from `db.get_product_barcodes()`, i.e. `products.ean → id`,
  shared across ALL chains in `_import`) was keyed by the bare barcode string.
  A restricted code like `2001234500009` at chain A and the same digits at chain
  B hit the same key → one `db.add_ean` row → one global "product" → the two
  retailers' goods merged. (The audit's `import.py:526` cite
  `n_inserted = await db.add_many_prices(prices_to_create)` is the prices phase;
  the resolution bug is in the products phase above it.)

## The fix (minimal, owned files only)

1. `common/barcodes.py`: added public `is_restricted(barcode)` — mirrors exactly
   the restricted branch of `normalize_barcode` (same `_is_restricted` core,
   same guards: synthetic `chain:code`, short/non-numeric, all-zeros excluded).
   No behavioural change to existing functions.
2. `service/db/import.py`: added `product_map_key(barcode, chain_code)` —
   returns `f"{chain_code}:{barcode}"` for restricted codes (reusing the
   importer's existing `chain:code` synthetic convention, which `products.ean`
   already accepts and which is chain-local by construction), else the barcode
   unchanged. All three sites in `process_products` that used the bare barcode
   as the map key now use `product_map_key(..., chain_code)`:
   - the new-or-changed comparison (`barcodes.get(...)`),
   - the `db.add_ean` creation loop (key AND the `products.ean` value stored),
   - the `products_to_create` lookup.
   Effect: restricted digits at two chains → two keys → two `products` rows
   (UNIQUE on `ean` no longer collides across chains); genuine EANs → identical
   key everywhere → one shared product, unchanged behaviour. Raw digits are
   preserved verbatim inside the chain-scoped key; `chain_products.code`
   keeps the chain's internal code as before.

## Tests — tests/test_barcodes_restricted.py (new, 22 tests, DB-free)

Pure unit tests, no database, no network, no skip markers:

1. **Restricted code NOT merged across chains**: `product_map_key` yields
   different keys for `spar` vs `konzum`; wiring test runs `process_products`
   for two chains with the same restricted digits through a fake `db` that
   models `UNIQUE(products.ean)` in memory and asserts two distinct product ids
   and two chain-scoped `add_ean` calls.
2. **Genuine EAN still resolves globally**: same fake-db wiring test asserts one
   `add_ean` for the genuine EAN and the SAME product id in both chains.
3. **Raw digits preserved**: `normalize_barcode` returns restricted codes
   unchanged; the chain-scoped keys embed the untouched digits; names/metadata
   land on the correct per-chain rows.
Plus parametrized coverage of `is_restricted` (RCN-8, RCN-13 prefix 20–29,
number-system 2/4 UPC-A, padded variants, synthetic/short/non-numeric/None) and
agreement between `is_restricted` and `normalize_barcode`'s own branch.

## Proof commands + outputs

```
$ uv run --frozen ruff check
All checks passed!                                                        (exit 0)

$ uv run --frozen pytest -q -o addopts= tests/test_barcodes_restricted.py
22 passed in 0.09s                                                       (exit 0)

$ uv run --frozen pytest -q -o addopts=          # full acceptance check
755 passed, 5 skipped, 17 warnings in 134.80s                            (exit 0)
```

The 5 skips are the pre-existing DB-dependent tests skipping offline (no
`CJENA_V2_TEST_DSN`); the new tests need no DB and never skip. Raw outputs in
`evidence/barcode-35/{ruff.txt,pytest-new-tests.txt,pytest-full.txt}`.

## Files changed (all within owned globs)

- `common/barcodes.py` — added `is_restricted` public predicate (+29 lines).
- `service/db/import.py` — added `product_map_key`; three resolution sites now
  use it (+61/−8).
- `tests/test_barcodes_restricted.py` — new, 22 offline tests.
- `barcode-35-report.md`, `evidence/barcode-35/*` — this report + outputs.

## Rollback

`git revert` the lane commit, or re-run the import from the previous release
tag; no schema change, no migration — the fix is pure importer logic. Existing
rows already merged in `products` under a bare restricted-code key keep their
ids; a re-import after the fix will create chain-scoped rows for restricted
codes (old merged rows become unused; no data loss).

## CI fix round

First `lane-done` run: CI failed on `ruff format --check` (CI formats, local
`ruff check` does not) — 2 files needed reformatting. Applied
`uv run --frozen ruff format` to the two owned files, re-ran the full
acceptance check (exit 0, 755 passed, 5 skipped), refreshed evidence, and
re-ran `lane-done`.

## Notes

- Addendum from lead (applies after lane-done): DONE. lane-done had titled the
  PR body "Fixes bureksirovic-web/cjena-hr#35"; corrected via
  `gh pr edit 47 -R bureksirovic-web/cjena-crawler --body ...` so the body's
  first line is `Fixes bureksirovic-web/cjena-crawler#35` (PR title was already
  correct). Precedent: crawler PR #46.
- No live API (:8123), no :3210, nothing restarted.