# Hydrogen second-opinion S2 fixes — PR #466 (issue #449)

Date: 2026-12-12. Source: `lane hydrogen --class code` second opinion on the
PR #466 diff (hydrogen runs agy plan mode, cross-family, never a gate alone).
Findings triaged per shipping ladder step 2b; the four reproducible S2s and
two one-line S3s were fixed here; the remaining S3 nits were filed as a
follow-up issue (see tracker). Every new guard is mutation-verified: the
mutant (guard reverted) fails the new pin, the restored code passes.

## Fixes

1. **S2-2 — case-sensitive price lookup in `keep_row`.** `parse_csv` calls
   `keep_row` on the raw DictReader row (before `parse_csv_row` lowercases),
   while `check_columns` compares case-folded; a header change in casing
   would silently drop 100% of rows. Fix: case-insensitive lookup of
   `maloprodajna_cijena`.
2. **S2-3 — no percent-decoding of the file name.** Servers commonly
   encode non-ASCII street/city characters (`Vara%C5%BEdin`); parsing the
   encoded form put literal percent-escapes into store metadata. Fix:
   `urllib.parse.unquote` before `_parse_file_name`.
3. **S2-4 — barcode fallback matched column presence, not value.** A blank
   `barkod` with a populated `ean_barkod` was never read (base stops at the
   first present column). Fix: `parse_csv_row` override — populated
   `ean_barkod` wins (Istarske/Skupnjak/Zadar pattern).
4. **S2-1 — dead 403 branch + stale contract text.** The base block rule
   converts robots.txt 403 to `CrawlerBlocked` before it can surface as an
   `HTTPStatusError`, so the explicit check is defence in depth. Behaviour
   unchanged (fail-closed either way); docstring and report text reconciled.
5. **S3-5 — `.CSV` extension.** `FILE_PATTERN` now uses `re.IGNORECASE`
   (the extension check lowercases before comparing; Skupnjak publishes
   `.CSV` feeds).
6. **S3-8 — negative prices.** `keep_row` now rejects `price <= 0`
   (Skupnjak pattern); `parse_price("-5.00")` returns `Decimal("-5.00")`,
   so the guard is load-bearing.

## Mutation results (each mutant fails its intended pin, no collateral)

| Mutant | Failing test |
|---|---|
| keep_row case-insensitive lookup reverted | `test_keep_row_price_lookup_survives_header_case_change` |
| `price <= 0` reverted to `== 0` | `test_keep_row_rejects_non_positive_prices` |
| `unquote` removed | `test_percent_encoded_file_names_are_decoded` |
| `re.IGNORECASE` removed | `test_uppercase_csv_extension_is_accepted` |
| `parse_csv_row` override removed | `test_populated_ean_barkod_wins_over_blank_barkod` |

## Checks at the committed bytes (76cea0d + report edit)

- `uv run pytest -q -o addopts=`: **3304 passed, 471 skipped, 0 failed** (189.73s)
- `uv run ruff check`: All checks passed
- `uv run ruff format --check`: 433 files already formatted
- `uv run ty check`: All checks passed

Note: commits e10dbce/76cea0d were made by the Luna FIX lane (port/userinfo
fix) and swept this working tree's concurrent edits in; the committed bytes
were verified byte-identical to the mutation-verified backup and re-ran the
full suite green (above).