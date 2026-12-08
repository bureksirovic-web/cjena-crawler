# boso-repair-875 — local verification + live-window prep (cjena-hr#875, S3)

> **SUPERSEDED** (2026-12-08, PR #163 review; kept for history): the ~58-row
> estimate and the raw psql commands below are outdated. The authoritative
> repair is `ops/repair_boso_mojibake.py` (dry-run-first, backup-guarded,
> idempotent); the measured live state (145 rows; Æ=60, È=95, Ð=7) and the
> current runbook are in `fix-875-mojibake-report.md`.

Lane: `bosorepair-875` · Date: 2026-12-08 · Repo: bureksirovic-web/cjena-crawler
Scope: text-level verification only. Live demo DB, :3210/:3211/:8123/:8125/:8131/:3260
and demo-frozen-* untouched. CI HOLD: local commit only — no push, no PR, no lane-done.

## Verdict

`crawler.store.boso.repair_cp1252_misread` (boso.py, from merged crawler PR #157 /
issue #814) is **CORRECT for every known pattern. No fix made.**

- Mapping verified pair-by-pair as real cp1250→cp1252 single-byte confusions
  (`Ć`.encode(cp1250) → 0xC6 → decoded cp1252 = `Æ`, etc.); the issue's exact
  example `'ŠEÆER KRIST 1 kg VIRO'` → `'ŠEĆER KRIST 1 kg VIRO'` (EAN 3859888112049).
- Idempotence verified: `repair(repair(x)) == repair(x)`; correct Croatian text
  (Ć/Č/Đ/š/ž) and foreign chars (Ä, Ø, €, Ñ) are no-ops — the #814 report's
  re-run-safe claim holds.
- New test `tests/test_boso_repair_875.py`: **45 passed** (pure text, no DB/network).
- Falsified: removing the `Ð→Đ` entry from `CP1252_MISREAD` → 3 tests fail;
  restore (git checkout) → 45 pass. Evidence: `evidence/boso-repair-875/`.
- ruff check + format clean.

## Live-window repair runbook (one-time, requires live-writer window)

The repair is the same pure function applied to stored rows; the SQL below is the
exact equivalent of `repair_cp1252_misread` (test
`test_mapping_covers_exactly_the_six_cp1250_cp1252_confusions` pins the SQL
translate pairs to the function's map). Fixtures/scope from the fix-814 lane's
read-only measurement: ~58 boso `chain_products` rows, chain_id 4, created
2026-12-06, e.g. `ŠEÆER KRIST 1 kg VIRO` (code 379506), `PIÆE FANTA`,
`BOŽIÆ …`, `SVIJEÆA ROÐENDAN`. 0 È/Ð-only rows were found, but the mapping
covers them if they appear.

All commands run as the postgres superuser, in this order, in the window:

```bash
# 0. Pre-state (read-only). Expect ~58 for names; record actual counts.
sudo -u postgres psql -d cjena -v ON_ERROR_STOP=1 -c "
SELECT count(*) FILTER (WHERE name ~ '[ÆÈÐæèð]')     AS names,
       count(*) FILTER (WHERE brand ~ '[ÆÈÐæèð]')    AS brands,
       count(*) FILTER (WHERE category ~ '[ÆÈÐæèð]') AS categories
FROM public.chain_products cp JOIN public.chains c ON c.id = cp.chain_id
WHERE c.code = 'boso';"
# Also check the shared products table (measure, do not assume):
sudo -u postgres psql -d cjena -v ON_ERROR_STOP=1 -c "
SELECT count(*) FROM public.products WHERE name ~ '[ÆÈÐæèð]';"

# 1. Backup BEFORE the write (rollback must exist before the live write).
sudo -u postgres psql -d cjena -v ON_ERROR_STOP=1 -c "
CREATE TABLE IF NOT EXISTS cjena.chain_products_name_pre875 AS
SELECT id, name FROM public.chain_products
WHERE chain_id = (SELECT id FROM public.chains WHERE code = 'boso');"

# 2. The repair — chain-scoped, column-scoped, idempotent (WHERE predicate
#    matches nothing after the first run; safe to re-run any time).
sudo -u postgres psql -d cjena -v ON_ERROR_STOP=1 -c "
UPDATE public.chain_products
SET name = translate(name, 'ÆÈÐæèð', 'ĆČĐćčđ')
WHERE chain_id = (SELECT id FROM public.chains WHERE code = 'boso')
  AND name ~ '[ÆÈÐæèð]';"

# 2b. Only if step 0 measured products rows > 0. products is SHARED (EAN-keyed,
#     no chain_id), so scope to products boso actually links to — via
#     chain_products.product_id or via code = ean — so legitimate Æ/È/Ð in other
#     chains' names are never touched. Preview first:
sudo -u postgres psql -d cjena -v ON_ERROR_STOP=1 -c "
SELECT p.id, p.name FROM public.products p
WHERE p.name ~ '[ÆÈÐæèð]'
  AND (EXISTS (SELECT 1 FROM public.chain_products cp
               JOIN public.chains c ON c.id = cp.chain_id
               WHERE cp.product_id = p.id AND c.code = 'boso')
       OR p.ean IN (SELECT cp.code FROM public.chain_products cp
                    JOIN public.chains c ON c.id = cp.chain_id
                    WHERE c.code = 'boso'))
LIMIT 20;"
# then the scoped update (idempotent, same translate map):
sudo -u postgres psql -d cjena -v ON_ERROR_STOP=1 -c "
UPDATE public.products p
SET name = translate(p.name, 'ÆÈÐæèð', 'ĆČĐćčđ')
WHERE p.name ~ '[ÆÈÐæèð]'
  AND (EXISTS (SELECT 1 FROM public.chain_products cp
               JOIN public.chains c ON c.id = cp.chain_id
               WHERE cp.product_id = p.id AND c.code = 'boso')
       OR p.ean IN (SELECT cp.code FROM public.chain_products cp
                    JOIN public.chains c ON c.id = cp.chain_id
                    WHERE c.code = 'boso'));"

# 3. Post-state (read-only). Expect 0; and the issue's example repaired:
sudo -u postgres psql -d cjena -v ON_ERROR_STOP=1 -c "
SELECT count(*) FROM public.chain_products cp
JOIN public.chains c ON c.id = cp.chain_id
WHERE c.code = 'boso' AND cp.name ~ '[ÆÈÐæèð]';"
sudo -u postgres psql -d cjena -v ON_ERROR_STOP=1 -c "
SELECT name FROM public.chain_products cp
JOIN public.chains c ON c.id = cp.chain_id
WHERE c.code = 'boso' AND cp.code = '379506';"   # expect 'ŠEĆER KRIST 1 kg VIRO'

# 4. UI probe (read-only): GET :3210/api/v2/products/3859888112049
#    must return name 'ŠEĆER KRIST 1 kg VIRO'.
```

Rollback (exact pre-repair state; only names changed, nothing else):

```bash
sudo -u postgres psql -d cjena -v ON_ERROR_STOP=1 -c "
UPDATE public.chain_products cp
SET name = b.name FROM cjena.chain_products_name_pre875 b WHERE b.id = cp.id;"
```

If step 2b ran, back up `public.products(id, name)` the same way before it.

## Mapping-apply ordering per #761/#703

#703 (stale enrichment store-key snapshot) and #761 (its refresh lane) establish
the ordering rule that caused the #850/lorenco gap: a consumer (mapping run)
must not run before its source (snapshot refresh) — diag-850 measured the
mapping run predating the 2026-12-08 10:31 snapshot refresh, so the mapping
missed stores present only in the new snapshot ("#703 ordering bug").

Applied to this repair:

1. **Disjoint tables, no row-level dependency.** This repair writes
   `public.chain_products.name` (product text); #761/#703 write enrichment
   store keys / `cjena.store_town` (store→town). Either may run first within
   the same authorised live-writer window; record the order in the window log.
2. **Never run `data/mapping/load_mapping.sql` as part of this repair**
   (DEPLOY-ORDER.md hazard 1/2): it is `TRUNCATE cjena.store_town` + INSERT —
   it would wipe the 281 boso `store_town` rows and every other chain's
   mapping. This repair is a targeted UPDATE only; no TRUNCATE, no full-table
   op (mapping-apply lane convention: chain-scoped writes only).
3. **No concurrent crawl writer.** The repair must not run while a boso
   crawl import (full-load / chain-weekly) is writing `chain_products` rows.
   With crawler PR #157 merged, any post-fix crawl writes corrected names, so
   repair and crawl converge to identical text even if interleaved — but a
   clean window avoids double-write confusion. The repair's idempotence makes
   a post-crawl re-run harmless.
4. Same live-writer-window constraint as #850's mapping apply: the window is
   authorised by the lead; this lane could not touch it (hence this prep).

## Files owned / committed

- `tests/test_boso_repair_875.py` (new, 45 tests)
- `boso-repair-875-report.md` (this file)
- `evidence/boso-repair-875/` (mechanism-verification.txt, test-run.txt,
  falsification.txt)
- `crawler/store/boso.py` — NOT modified (function correct; falsification
  edit was reverted before commit)

CI HOLD (operator 19:2x): committed locally only. No push, no PR, no
lane-done; orchestrator opens the PR when the operator posts "CI open".