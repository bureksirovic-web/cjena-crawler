# Report — jaja-parse-222

Fixes bureksirovic-web/cjena-hr#222 (S2, DEMO-PATH) — and also
Fixes bureksirovic-web/cjena-hr#170 (unit vocabulary unnormalised).

Lane: `jaja-parse-222` · worktree `/home/tomi/worktrees/cjena-crawler/jaja-parse-222` ·
branch `lane/jaja-parse-222` · base `521b32e`, ff-merged to `gh/main` `df0cb8b`
before committing (per lead instruction; no conflicts — main's v2.py hunks
touch lines 126/553+, my diff touches only the parse region and the two
approved wiring lines).

## 1. What was broken (#222)

`JAJA M 10/1` (ean 3859890611158, chain pivac) was published with
`base_quantity: 0.01`, `unit: kom`. Root cause: pivac's crawler stores
`NETO_KOLIČINA` verbatim (`crawler/store/pivac.py` FIELD_MAP:
`quantity ← NETO_KOLIČINA`), and for pack-notation names pivac publishes the
*per-piece fraction* — "JAJA M 20 komada" → 0,02, "JAJA M 10/1" → 0,01.
The API then published 0.01 as a base quantity for a countable good.

Measured plausibility cross-check (live cjena DB):

| product | notation | price | implied €/piece |
|---|---|---|---|
| pivac JAJA M 20 komada*PIVAC | 20/1 | 2.64 € | 0.132 |
| pivac JAJA M 30 komada*PIVAC | 30/1 | 3.43 € | 0.114 |
| boso JAJA KONZ. 10/1 M NTL | 10 KOM | 2.33–3.55 € | 0.23–0.36 |
| bipa BOJA ZA JAJA 5/1 | 5/1 | 0.90 € | 0.18 (unit_price 0.90/5 confirms N/1 = N items) |

So 0.18 €/piece × 10 = 1.80 € for a 10-pack is plausible; the published
`base_quantity 0.01` was the bug, the price was not.

## 2. What was broken (#170)

Chains spell the same unit many ways — measured in the live DB: `kg/KG/KILOGRAM`,
`ko/KOM/KOMAD`, `l/L/ml/LT/GR`, plus `1 kg`/`1 L` prefixes and category text
(`g (1kg)`, `bez (1 kom.)`). 11.3 % of unit tokens did not fold onto a base
unit, so €/kg comparisons across chains were wrong or missing.

## 3. The fix (service/routers/v2.py, parse region only)

All changes are in the parse functions and helpers; strictly additive:

- `_UNIT_ALIASES` extended (#170): kg/kilogram(s)→kg, g/gr→g, l/lt/litar(a)/ml→L,
  kom/kom./ko/komad(a)/jed/prs/bez/pcs/par→kom, m→m.
- `_UNIT_ONE_PREFIX_RE` + `_unit_token_from_name`: a `1 kg`/`1 L` prefix or a
  paren form in the *name* recovers the unit when the stored unit is
  unparseable (measured: 17,270 rows gain a base_unit; 0 rows lose one).
- `parse_base_unit(raw, name=None)` / `parse_base_quantity(raw, unit=None, name=None)`:
  same 3-tuple / float contracts as before; the new kwargs are optional and
  default to None (= today's behaviour for everything except the quarantine,
  below).
- Quantity sanity gate (#222), scoped to countable goods exactly as the issue
  asks ("eggs/dairy with quantity < 1 kom → flag or quarantine"):
  - published zeros (measured: 76,392 rows, e.g. the VRČ family) → None;
  - a kom quantity below 1 is a per-piece fraction → recover the pack size
    from the name (`10/1`, `10 komada`, `10 KOM`), range-guarded to 2..99 so
    `230/1`-style noise quarantines instead of publishing;
  - weight/volume rows keep their published value: measured 24,485 kg and
    17,957 L rows are below 0.05 (spice sales of 0.005–0.045 kg are real),
    so a blanket numeric floor would over-quarantine — the gate is kom-only.
- Leading-number extraction: `1.00 ko`, `10 kom`, `0,75 L` parse to the number
  (chains append the unit to the value); comma decimals handled.

### v2.py call-site wiring

Exactly the two approved lines in `_aggregate_chains` (lead condition 1 — no
other change inside `_aggregate_chains`):

```python
base_unit, _, raw_unit = parse_base_unit(head["unit"], name=head["name"])
...
"base_quantity": parse_base_quantity(
    head["quantity"], unit=base_unit, name=head["name"]
),
```

## 4. Acceptance criteria — each with its proving command

**(1) Plausible base_quantity for the issue product.**
```
curl -s http://127.0.0.1:8124/v2/products/3859890611158/ | python3 -c \
  "import json,sys; d=json.load(sys.stdin); print(d['base_quantity'], d['unit'])"
```
→ `10.0 kom` (was `0.01 kom` on deployed :8123). Evidence:
`evidence/jaja-parse-222/before-product-3859890611158.json`,
`after-product-3859890611158.json`, `after-eggs.txt`.

**(2) Cart price plausible.** API-level proof: basket totals use `eff_price`
(`_EFF`) and never read `base_quantity` (v2.py lines 956–957 only copy it for
display), so cart math is unaffected by this change. The 0.18 € row is pivac's
per-egg price and is plausible per the cross-check table in §1 (0.18 × 10 =
1.80 € for a 10-pack vs pivac's own 20-pack at 2.64 €). The underlying
`NETO_KOLIČINA` correction is ETL-side and out of repo scope — reported here,
not fixed (pivac FIELD_MAP stores upstream values faithfully; changing it
would rewrite history for all pivac rows).

**(3) VRČ fixed.** The VRČ family publishes `0.00` quantities (measured:
`VRČ CHILA 1.5L PROZIRNI`, `VRČ 1L`, …), which the old code published as
`base_quantity: 0.0`; the zero gate quarantines them to None:
```
curl -s http://127.0.0.1:8124/v2/products/3560237543888/ | python3 -c \
  "import json,sys; print(json.load(sys.stdin)['base_quantity'])"
```
→ `None` (was `0.0` on :8123). Evidence: `after-vrc-zero.txt`,
`after-vrc.txt` (SUVENIR VRČ MINI KERAM also None).

**(4) Regression test for '10/1'-style notation.**
```
uv run --frozen pytest -q -o addopts= tests/test_jaja_parse_222.py
```
→ `19 passed` — covers the issue's exact case, komada-notation recovery,
missing-quantity recovery, valid-quantity not overridden, zero quarantine,
pack-range guard (230/1), kom-only gating, #170 alias folding, `1 kg` prefix,
paren-form contract, cross-chain comparability.

**(5) Full checks green.**
```
uv run --frozen ruff check            → All checks passed!
uv run --frozen ruff format --check   → 2 files already formatted
uv run --frozen ty check              → All checks passed!
uv run --frozen pytest -q -o addopts= → 703 passed, 5 skipped (0 failures)
```
Full-suite run is on the ff-merged `gh/main` (`df0cb8b`); zero new failures
vs main's own state. (My test file imports v2 lazily inside a module-scoped
fixture — a module-level import would freeze the rate limiter at the default
120/min budget before conftest's `client` fixture patches settings, causing
429 pollution in alphabetically-later DB tests; measured and eliminated.)

## 5. DB impact measurement (old vs new logic, all 977,199 chain_products rows)

`evidence/jaja-parse-222/db-impact.txt`:
- base_quantity changed: 373,581 rows — 114,622 published→None (quarantine:
  zeros + sub-1 kom rows without recoverable pack size), 4,744 value changed
  (pack-size recovery, e.g. `Vileda spužvasta krpa 10kom` 0.3→10.0).
- base_unit changed: 17,270 rows — all None→unit recoveries via name
  (`LT`→L, `GR`→g, `KILOGRAM`→kg, `1 kg`→kg, …); no row loses a unit.

## 6. Evidence files

`evidence/jaja-parse-222/`: before/after product JSONs for the issue EAN,
`after-eggs.txt`, `after-vrc.txt`, `after-vrc-zero.txt`, `after-boso.txt`
(boso `JAJA KONZ. 10/1` stays 10.0 — valid quantity not overridden),
`db-impact.txt`, `server-8124.log`.

## 7. Notes / blockers

- No cart-rendering code exists in this repo; criterion 2 is API-level proof
  plus the plausibility cross-check (§1). ETL-side NETO_KOLIČINA correction
  is reported, not fixed (out of repo scope).
- :8123 (deployed, unfixed) untouched and healthy throughout; the fixed code
  was verified on a scratch server at 127.0.0.1:8124 (read-only DB user,
  `SKIP_CREATE_TABLES=true`), killed after evidence capture.
- #193 (cjena_rw auth race) not encountered in this lane; not touched.
- Rollback: `git revert` the single commit; the change is additive parse
  logic + two call-site kwargs — no schema, no state.