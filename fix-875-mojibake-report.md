# fix-875-report — boso cp1252-misread stored-row repair: local prep (cjena-hr#875, S3, data/debt)

Lane: `fix-875-mojibake` (DSH subagent of lead) · Date: 2026-12-08 · Repo: bureksirovic-web/cjena-hr#875
CI HOLD honoured: no push, no PR, no merge. All work in a scratch clone under /tmp; committed to a local branch only.

## Verdict

**Repair approach: one-time, reversible, dry-run-first data repair — script written, proven offline on a faithful scratch-DB copy, dry-run proven read-only against the LIVE DB. The apply is an ops step that needs operator go (live-writer window). Nothing has been written to the live DB.**

- DB reachable from this lane: **yes, read-only**. `cjena_ro` role (SELECT-only, credential via `systemd-creds decrypt /etc/cjena/ro-db-password.cred`) connects to the live demo DB `cjena` and ran the dry-run. The write role `cjena_rw` exists with UPDATE on `chain_products`; the `postgres` superuser is needed only to CREATE the backup table (schema `cjena` grants CREATE to postgres only).
- Repair mapping: `crawler.store.boso.repair_cp1252_misread` (merged crawler PR #157 / issue #814) — 6-char translate Æ→Ć, æ→ć, È→Č, è→č, Ð→Đ, ð→đ. The script imports this function as the single source of truth; the SQL `translate()` pairs are derived from the same `CP1252_MISREAD` map (cross-checked on all 145 rows: 0 mismatches).

## Measured state of the live DB (read-only SELECTs, 2026-12-08)

- **145** boso `chain_products` rows carry the mojibake in `name` — more than the ~58 in the issue (the issue counted Æ-only rows at report time; DB grew since). Breakdown: Æ=60 occurrences, È=95, Ð=7 (some rows carry several). All 145 created **2026-12-06** — one bad crawl day. boso total rows: 12,695 (unchanged by repair).
- Issue's example row confirmed still broken on live: id 5716, code 379506, `ŠEÆER KRIST 1 kg VIRO` (EAN 3859888112049). Live API `:3210/api/v2/products/3859888112049` still serves `ŠEÆER` (probed read-only).
- `products` table: **0** affected rows. `brand`/`category`/`unit` on boso: **0** affected. Repair is name-column-only, chain-scoped.
- Out-of-scope finding (filed **#883**, moved to triage **#99** per board hygiene — S3 → triage comment, #844 precedent): 84 rows in OTHER chains (mueller 77, tommy 3, konzum 2, djelo_vodice 1, dm 1) carry unambiguous Æ/æ/Ð/ð mojibake; plus 28 ambiguous È/è rows in other chains that are mostly legitimate French/Italian (CAFFÈ, Patè, caractère) and must NOT get a blanket rewrite. #875's proven scope is boso only.

## What was built (in the scratch clone, committed locally)

- `ops/repair_boso_mojibake.py` — dry-run by default (read-only SELECT + in-memory repair + before/after sample); `--apply` only on explicit flag; refuses apply when backup table `cjena.chain_products_name_pre875` is missing, unreadable (missing `GRANT SELECT`), or holds fewer rows than will be affected — including 0 rows (needs `--allow-existing-backup` after verifying coverage); one transactional UPDATE, chain-scoped (`chains.code='boso'`, `--chain` restricted to boso), column-scoped (`name`), predicate-guarded (`name ~ '[ÆÈÐæèð]'`) → idempotent; post-checks inside the same connection; prints the exact rollback statement. DSN required (`--dsn` / `CJENA_REPAIR_875_DSN`), no silent default — same rule as `ops/backfill_provenance.py`.
- `evidence/repair-boso-mojibake-875/` — live-dry-run.txt, scratch-cycle.txt, crosscheck-and-tests.txt (actual outputs).
- Report + CHANGELOG entry under Unreleased.

## Proof (actual outputs, all recorded in evidence/)

1. **Live dry-run (read-only, cjena_ro role):** 145 affected rows, 145 would change; sample before→after correct (`PIÆE FANTA`→`PIĆE FANTA`, `ÈOKOL`→`ČOKOL`, `KOKOŠJA DOMAÆA`→`DOMAĆA`, …). rc=0.
2. **Live apply-guard:** `--apply` without backup table refuses with instructions, rc=1. No write attempted.
3. **Scratch full cycle** on `cjena_fix875_scratch` (created this lane: schema+data faithful copy of live `chains`/`products`/`chain_products`, 36/615,693/977,199 rows): apply changed 145 rows; example row repaired to `ŠEĆER KRIST 1 kg VIRO`; 0 affected remain; boso row count unchanged (12,695); re-run = 0 rows changed (idempotent); rollback from backup restored exact pre-state (145 mojibake rows back, `ŠEÆER` again).
4. **Cross-check:** SQL `translate(name, 'ÆÈÐæèð', 'ĆČĐćčđ')` == Python `repair_cp1252_misread` on all 145 affected rows: 0 mismatches.
5. **Repo tests (offline):** `tests/test_boso_mojibake_814.py` + `tests/test_boso_repair_875.py` (prior lane's 45 tests): **71 passed**. ruff check + format: clean.

## Live-window runbook (ops step — NEEDS OPERATOR GO)

Run as postgres superuser / with the write DSN, in this order:

```bash
# 1. Backup BEFORE the write (script refuses apply without it).
sudo -u postgres psql -d cjena -c \
  "CREATE TABLE cjena.chain_products_name_pre875 AS
   SELECT id, name FROM public.chain_products
   WHERE chain_id = (SELECT id FROM public.chains WHERE code='boso')
     AND name ~ '[ÆÈÐæèð]';"
# expect 145 rows. Grant the apply role read access:
sudo -u postgres psql -d cjena -c \
  "GRANT SELECT ON cjena.chain_products_name_pre875 TO cjena_rw;"

# 2. Dry-run first (read-only), confirm 145 affected / 145 would change.
CJENA_REPAIR_875_DSN="postgresql://cjena_rw:${PW}@127.0.0.1:5432/cjena" \
  uv run python ops/repair_boso_mojibake.py

# 3. Apply (explicit flag). Idempotent; post-checks verify 0 remaining.
CJENA_REPAIR_875_DSN="postgresql://cjena_rw:${PW}@127.0.0.1:5432/cjena" \
  uv run python ops/repair_boso_mojibake.py --apply

# 4. Verify (read-only): GET :3210/api/v2/products/3859888112049
#    must return name 'ŠEĆER KRIST 1 kg VIRO'.
```

Rollback (exact pre-repair state; only names changed):

```bash
sudo -u postgres psql -d cjena -c \
  "UPDATE public.chain_products cp SET name = b.name
   FROM cjena.chain_products_name_pre875 b WHERE b.id = cp.id;"
```

Ordering per #761/#703 (mapping-apply ordering, same rule as #850): this repair does not touch mappings, but if a mapping run is scheduled in the same window, the backup + dry-run above must complete first and the mapping run must not precede this repair's verification.

## Local branch + commit

- Scratch clone: `/tmp/lane-875/cjena-crawler` (branch `lane/mojibake-875`, based on prior lane's `ebb1cbe` = `lane/boso-repair-875` text-level verification).
- Commits on `lane/mojibake-875`: `6127793` (ops script, drift-guard tests, evidence, CHANGELOG, report), `7ae677a` (report SHA/triage disposition), plus this sync commit. Branch HEAD: `git rev-parse lane/mojibake-875`.
- NOT pushed. Push + PR only when operator posts "CI open".

## Follow-ups filed

- **#883** (S3, data, debt; closed → moved to triage **#99** per board hygiene): 84 non-boso rows with unambiguous mojibake + 28 ambiguous È/è rows needing per-row triage. Out of #875's proven scope. Triage comment: https://github.com/bureksirovic-web/cjena-hr/issues/99#issuecomment-7527842168