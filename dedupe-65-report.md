# dedupe-65 report — central deterministic dedupe at archive write time (S1, cjena-hr#65)

**Verdict: FIX SHIPPED.** `prices.csv` can no longer contain a duplicate
`(store_id, product_id)` key: `ChainWriter` (crawler/store/output.py) keeps the
**first** row per key and logs the dropped count. File rows now equal distinct
keys, matching importer `ON CONFLICT DO NOTHING`, so gate rule 7
(`import_fidelity`, strict file-vs-DB row-count equality) passes for
lidl/tommy/studenac with **no gate or importer change**.

## Chosen semantics: FIRST-WINS, justification

- The importer inserts with `ON CONFLICT DO NOTHING` (`upstream/service/db/psql.py`, #31), so the DB already keeps the first row per key. First-wins at write time makes file == DB **without changing either side**, which is the only option that unblocks rule 7 without touching gate semantics (#31 protection stays intact).
- Evidence check for a last-wins signal: issue #65's crawl-461 comment measured lidl's 5,428 conflicting keys as **0 price conflicts** — all value-differing dupes are `unit_price`-only (identical `price`, varying `unit_price` from pack-size variants collapsed onto one `product_id`). No timestamp or source-order column marks a later row as a correction (`price_row()` emits no barcode/variant field, so variants are indistinguishable in the archive). A "keep the sale row" preference exists only in `petrol.py:303` (its own file-level dedupe); no chain-wide correction signal exists, so first-wins is the documented default.
- The residual data loss is now visible: dropped-dupes are counted and logged per chain-date (identical vs value-differing), satisfying issue #65's option 3.
- The durable variant-barcode fix (carry `BARKOD_ROBE` into `prices.csv`) is a separate crawler-side change (lidl.py / price_row), noted on #65; out of scope here.

## Implementation

`crawler/store/output.py`, `ChainWriter._write_prices`:

- Per store, after the existing stable sort by product_id (which preserves add order within equal keys), rows are collapsed by `product_id` keeping the first occurrence; the surviving insertion order is unchanged.
- Dropped rows are counted, split into **identical** (byte-equal rows) vs **value-differing**, logged at INFO: `dropped N duplicate (store_id, product_id) rows, keeping the first per key (#65): X identical, Y value-differing`.
- `ChainWriter.n_prices` now reports the rows actually written (post-dedupe), so `crawl.py`'s per-chain summary shows the true archive size; new counters `n_dups_identical` / `n_dups_differing`.
- `products.csv` was already one-row-per-product (first store's listing wins); unaffected.

## Measured effect on the 2026-12-06 numbers (reproduced cheaply, read-only)

CSV pass over `~/Research/jobs/2026-12-06-cjena-hr/crawl-root/data/2026-12-06/*/prices.csv` — matches the issue table exactly:

| chain | file rows | distinct keys | dupes identical | dupes differing | rows after fix (= DB rows) |
|---|---:|---:|---:|---:|---:|
| lidl | 1,087,674 | 352,351 | 709,199 | 26,124 | **352,351** |
| tommy | 1,688,945 | 1,688,652 | 293 | 0 | **1,688,652** |
| studenac | 3,963,810 | 3,963,387 | 350 | 73 | **3,963,387** |

The expected lidl figure (1,087,674 → 352,351 distinct) reproduces exactly. Evidence: `evidence/dedupe-65/2026-12-06-dupes.json`.

Post-fix, the 2026-12-06 archives would contain exactly the DB row counts for all three chains, so rule 7 passes for lidl, tommy and studenac. (Existing archives on disk are unchanged; the effect lands with the next crawl, or with a re-import after cleaning existing dirs — the crawl-461 lane already notes ops re-import/re-fold as a separate step.)

## Tests

New `tests/crawler/store/test_dedupe_65.py` (7 tests): (a) identical dupes collapse to one; (b) value-differing dupes collapse first-wins (incl. parametrized identical/differing pairs and a cross-add same-store_id case); (c) clean archives pass through unchanged in order; (d) determinism — same input written twice gives byte-identical `prices.csv`; plus dropped-dupe log assertion and products.csv unaffected.

- `uv run --frozen pytest tests/crawler/store/ -x -q` → **664 passed** (15:59)
- `tests/crawler/store/test_dedupe_65.py` + `test_output.py` → 12 passed
- Other tests touching `output.py`: `tests/crawler/test_provenance.py`, `tests/crawler/store/test_store_coords.py` → 18 passed

Full suite not run, per brief.

## Files changed

- `crawler/store/output.py` (dedupe in `ChainWriter._write_prices`; counters + log)
- `tests/crawler/store/test_dedupe_65.py` (new)
- `evidence/dedupe-65/2026-12-06-dupes.json` (new)
- `dedupe-65-report.md` (new)

No files outside owned globs needed; `lane-owners` untouched. No gate-side or importer-side change was required, so the STOP-and-report branch of the brief did not trigger.

## Notes for next audit

- The dedupe log line gives the next crawl audit the per-chain dropped-dupe counts directly; identical-vs-differing split shows whether variant collapse (lidl) or true price conflicts (studenac-style) recurred.
- lidl's 26,124 value-differing dupes are `unit_price`-only (variant barcodes dropped by `price_row()`, issue #65 comment); the durable fix is carrying the variant barcode into `prices.csv` — separate lane.