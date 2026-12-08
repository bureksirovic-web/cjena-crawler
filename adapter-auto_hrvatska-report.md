# Auto Hrvatska adapter — cjena-hr#534 (NN 101/2026, auto sector)

## Verdict

DONE. Published price lists found; adapter `crawler/store/auto_hrvatska.py`
written, tested on 2 real files, scratch-DB import proof green.

## Source (published files only, never product pages)

- Index linked from https://www.autohrvatska.hr/cjenici.aspx:
  https://wc.autohrvatska.hr/CjeniciZaWeb/ (plain directory listing).
- Daily-updated folders (measured 2026-12-08, consecutive-day files):
  - `Cjenik rabljenih vozila/` — used vehicles, all sales locations,
    one file per day (files `..._ROBA_<seq>_<YYYYMMDD>_<HHMMSS>.csv`).
  - `Cjenik vozila i rezervnih dijelova Rijeka/` — two series per day for
    the Rijeka showroom (Bujanovo 6): ČAVLE_71 (new vehicles) and
    ČAVLE_74 (goods/parts).
- Not daily (out of scope, published irregularly): the 10 service-labor
  folders, `Cjenik nova vozila DFSK_EBRO_FORTHING/`, and the 3 one-off
  top-level files. A coverage note is not needed since daily lists exist;
  these folders are simply skipped by `DAILY_FOLDERS`.

## Format (measured, not guessed)

The daily files are **headerless**, UTF-8, CRLF, `;`-separated, no quotes,
11 columns — the NN 132/2026 shape in the order the chain's own headered
EBRO export and sibling chain Tokić document (same export system; identical
file-name pattern). Column order:

```
naziv robe; šifra robe; marka robe; neto količina; jedinica mjere;
maloprodajna cijena; poseban oblik prodaje; cijena za jedinicu mjere;
barkod; ean barkod; bazna cijena
```

Measurements on the 2 real fixtures (470 rows each) and the Rijeka files:

- `neto količina` always "1"; `jedinica mjere` "KOM" (vehicles) / "GAR" (goods).
- Sale flag always "NE" in the measured files; kept as `on_special` →
  `special_price` on DA rows (fake-sale check #507 reads the flag).
- `barkod` always empty; `ean barkod` carries valid EAN-13 on some rows
  (checksum verified); fallback is the chain-scoped product ID.
- The three price columns are equal on every priced row; anchor date is not
  published, so `ANCHOR_PRICE_DATE` stays None (never guessed).
- No availability column → `Product.available` stays None.
- 158 of 470 used-vehicle rows publish no price ("price on request");
  they are skipped with one summary log line, not per-row errors.

## Category

`auto_hrvatska` already has `"auto"` in `service/chain_categories.py`
(line 107) — no edit needed there (it is a do-not-touch file anyway).
`crawler/crawl.py` registration is also do-not-touch; the adapter module
stands alone with `CHAIN = "auto_hrvatska"`.

## Files owned

- `crawler/store/auto_hrvatska.py` (new)
- `tests/crawler/store/test_auto_hrvatska.py` (new, 14 tests)
- `tests/fixtures/auto_hrvatska/used_vehicles_20261127.csv` (real, complete)
- `tests/fixtures/auto_hrvatska/used_vehicles_20261207.csv` (real, complete)

## Checks

- `uv run ruff check` on both files: All checks passed.
- `uv run pytest tests/crawler/store/test_auto_hrvatska.py`: 14 passed,
  including the scratch-DB import proof (`tests/_db_provision.py`,
  per-run role/DB, real importer, row counts read back: 312 prices,
  1 store, 312 chain_products, 1 fold_run). Never the live cjena DB.

## Blockers

None.