# Fix report — cjena-hr#814: boso product-name mojibake (ŠEÆER → ŠEĆER)

Lane: `fix-814-boso-encoding` (branch `lane/fix-814-boso-encoding`), cjena-crawler.
Issue: bureksirovic-web/cjena-hr#814 (S3, data). EAN 3859888112049 reached the UI
as `ŠEÆER KRIST 1 kg VIRO` instead of `ŠEĆER KRIST 1 kg VIRO`.

## Verdict

Fixed, boso-local only. `crawler/store/base.py` untouched. 26 new tests, all
green; existing boso tests green; ruff check + format clean.

## Root cause — refined against the live feed

The issue's hypothesis was "bytes are cp1250/ISO-8859-2, decoded as cp1252/latin-1".
Live probes on 2026-12-08 (read-only, ~12 store files fetched) showed the actual
mechanism is one step later:

- The boso CSV files **are valid UTF-8** (all sampled files decode cleanly as
  UTF-8; zero raw `0xC6` bytes; `0xC4 0x86` = UTF-8 Ć appears 506–2214×/file).
- But the **text inside them already contains the cp1252 misread**: boso's own
  export wrote the cp1252 characters for some Central-European bytes. In the
  live 2026-12-08 file for ANDRIJEVCI 2 the row is literally
  `ŠEÆER KRIST 1 kg VIRO;379506;...` (UTF-8 Æ = `C3 86`, 52 occurrences in that
  one file), while the same file spells `ŠEĆER PRAH`, `BOŽIĆ`-style words with
  correct `C4 86` bytes elsewhere.
- Therefore re-decoding the file at the call site (windows-1250/iso-8859-2)
  would corrupt the ~99.5% of rows that are already correct UTF-8: decoding
  valid UTF-8 text as cp1250 yields `ŠEÆER`-style mojibake for every diacritic.
  The issue's proposed fix option 1 (decode as cp1250) is wrong for this feed;
  option 2 (a name-repair pass mapping the known confusions back) is the correct
  one, and it is what was implemented.

Confirmed corruption set (scanned all three daily outputs 2026-12-06..08,
12,696–12,714 products each): exactly three corrupted characters, all
cp1250↔cp1252 single-byte confusions where the cp1250 reading is a Croatian
letter:

| misread char | byte | correct char | occurrences in 2026-12-08 output |
|---|---|---|---|
| Æ (U+00C6) | 0xC6 | Ć (U+0106) | 56 (54 product rows) |
| È (U+00C8) | 0xC8 | Č (U+010C) | 97 (91 rows) |
| Ð (U+00D0) | 0xD0 | Đ (U+0110) | 7 rows |

Other non-ASCII characters present (Ä in "DR.SCHÄR", lowercase ć/š/đ, €, –) are
legitimate feed text or benign; they are **not** mapped, so the repair cannot
invent Croatian prose. No other chain showed mojibake in the same outputs.

## The fix (crawler/store/boso.py only)

1. `CP1252_MISREAD` + `repair_cp1252_misread()`: a six-entry translate table
   (Æ→Ć, æ→ć, È→Č, è→č, Ð→Đ, ð→đ). Correct Croatian text contains Ć/Č/Đ and
   never Æ/È/Ð, so the repair is a no-op on clean rows and idempotent; foreign
   characters pass through untouched.
2. `BosoCrawler.fix_product_data()` applies the repair to every string value
   (product name, brand, category, …), leaving prices and flags alone.
3. The CSV call site now passes `["utf-8", "windows-1250", "iso-8859-2"]`:
   utf-8 first (verified correct today), Central-European fallbacks so a future
   encoding switch upstream degrades to a decode instead of losing a store's
   whole file. `fetch_text` already supported the `encodings` list — no
   base.py change was needed.

Mechanism proof (in the tests): `"ŠEĆER".encode("cp1250").decode("cp1252") ==
"ŠEÆER"` and `"ŠEÆER".encode("cp1252").decode("cp1250") == "ŠEĆER"`; correct
`"ŠEĆER"` raises on `.encode("cp1252")` (Ć is not a cp1252 character), which is
why the repair is safe on clean text.

One implementation note found by the tests: `str.translate` takes codepoint
(int) keys; a dict with string keys is a silent no-op. The repair converts
with `ord()`, and a test pins the mechanism so a future edit cannot silently
re-break it.

## Tests

`tests/test_boso_mojibake_814.py` — 26 tests, all fixture-based, no network/DB:

- the issue's exact string repairs to `ŠEĆER KRIST 1 kg VIRO`;
- 10 corrupted lines verbatim from real boso output 2026-12-06..08 repair
  correctly (including Æ+Ð in one line, and ROÐENDANSKE SVIJEÆICE);
- 8 correct lines (incl. correct Ć/Č/Đ/š/ć and a legitimate Ä) pass through;
- idempotence, ASCII/price untouched, map-contents invariant (every mapped
  target is a Croatian letter and every pair is a real cp1250/cp1252 byte
  confusion);
- `fix_product_data` repairs string fields only;
- end-to-end `parse_csv` on a verbatim feed row (EAN 3859888112049) yields the
  repaired name with numbers untouched;
- the fetch call-site encoding list is pinned by a monkeypatched test.

Existing `tests/test_boso_parse.py` (4 tests) still passes.

## Already-stored mojibake rows: re-crawl or one-time repair?

**No migration was run (per instructions); follow-up noted here.**

Measured in the demo DB (read-only, `cjena`): 58 boso `chain_products` rows
contain Æ (chain_id 4, all created 2026-12-06), e.g. `ŠEÆER KRIST 1 kg VIRO`
(code 379506), `PIÆE FANTA`, `BOŽIÆ …` (KAEMINGK), `SVIJEÆA ROÐENDAN`. These
are products, not prices: the repair is a pure function of the name text, so:

- **Preferred: one-time data repair, no re-crawl.** A one-off script can apply
  the same `repair_cp1252_misread` mapping to existing `chain_products.name`
  rows for chain `boso` (58 rows; the same mapping also fixes È/Ð rows — 0
  È/Ð mojibake rows were found in the DB, but the mapping covers them if they
  appear). This is safe because the mapping is a no-op on already-correct
  names, so it can be re-run after any future crawl without harm.
- **Alternative: re-crawl boso.** The next daily crawl after this PR merges
  writes corrected names for all products (the crawler output files for
  2026-12-06..08 in crawl-root still contain the mojibake; they are regenerated
  only by a re-crawl). A re-crawl also refreshes prices, at ~68 min per boso
  pass (measured 4055 s on 2026-12-08) and 289 AJAX+CSV requests.
- Either way the UI rows fix themselves once the data is corrected; no schema
  change is needed. The repair function is importable
  (`crawler.store.boso.repair_cp1252_misread`) for whoever runs the follow-up.

## Follow-ups filed / noted

- The demo UI (`:3210`) shows the stale stored rows until the data repair or
  re-crawl above runs; the issue's proposed UI-side sanity check (flag Æ/Å/Ã
  adjacent to letters at import) is a cjena-hr ETL concern, out of this lane's
  owned globs — noted for the orchestrator, not filed here (issue lives in
  cjena-hr; this lane owns only cjena-crawler files).
- No new user-facing strings were added (ŠEĆER is feed data, not UI text), so
  nothing goes into web/STRINGS-TODO.md.

## Evidence

- `evidence/fix-814-boso-encoding/` — live-feed probe outputs (byte counts,
  corrupted rows, DB row counts) captured during diagnosis.
- Test run: `uv run pytest tests/test_boso_mojibake_814.py -q` → 26 passed.
- `uv run ruff check` + `uv run ruff format --check` on both owned files → clean.
- Full suite: run in background with a 900 s timeout (result recorded in the
  final message / PR checks).

## Owned files touched

- `crawler/store/boso.py`
- `tests/test_boso_mojibake_814.py`
- `fix-814-boso-encoding-report.md` (this file)
- `evidence/fix-814-boso-encoding/*`

Nothing else. base.py, v2.py, :3210/:8125/demo-frozen-20261207 untouched.