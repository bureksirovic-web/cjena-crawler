# Issue #129 — `/v2/freshness/` returned `latest_price_date: null` for 33 of 36 chains

**Repo:** bureksirovic-web/cjena-hr (fork) · **Lane:** `freshness-129` · **Branch:** `lane/freshness-129`
**Severity:** S2 (one feature broken — the UI could not show "podaci od DD.MM." for most chains)
**Date measured:** 2026-12-07

---

## 1. Measured before-state

`GET /v2/freshness/` (live demo, `http://127.0.0.1:8123`, captured 2026-12-07 —
`evidence/freshness-129/endpoint-before.json`):

| metric | value |
|---|---|
| chains reported | 36 |
| `latest_price_date` dated | **3** (boso, konzum, ntl) |
| `latest_price_date` null | **33** |
| top-level `latest_price_date` | 2026-12-06 |
| `gate_verified` true / false / null | 3 / 0 / 33 |

Read-only DB measurements (cjena_ro):

- `cjena.fold_runs` held **6 rows**: boso/konzum/ntl `folded` with `gate_reason` NULL
  (the real ETL publication gate ran), and lidl/tommy/studenac `blocked` with a real
  `gate_reason` prose (`import_row_count_mismatch` / `import_price_sum_mismatch`).
- All 36 chains **do** have price rows in `public.prices` (45,677,879 rows total);
  every chain has a `max(price_date)`. The data was present and served from
  `/v2/prices/` — only the freshness *trust marker* was missing.

**Root cause.** The coverage/f11 overnight loads run `service.db.import` (via
`ops/run-import.sh`). That module writes only `public.*` tables + stats; it never
wrote a `cjena.fold_runs` row. `/v2/freshness/` (service/routers/v2.py, Demand 6)
answers exclusively from the latest `cjena.fold_runs` row with `verdict='folded'`,
so a chain whose import never wrote one reports `latest_price_date: null`. Only the
3 chains the ETL had folded (boso/konzum/ntl) and the 3 the gate blocked (lidl/tommy/
studenac) had any row — 6 of 36; the other 30 had none, and the 3 blocked ones are a
*different* problem (issue #65), not a freshness gap.

---

## 2. What changed

### `service/db/import.py` — every chain load now writes its freshness row

- New `record_freshness(chain_id, price_date, n_prices, n_stores)`: after a chain's
  prices commit, it upserts a `cjena.fold_runs` row for that `(chain, price_date)`.
  - `verdict='folded'` iff `n_prices > 0`, else `'no_data'`.
  - `gate_reason` = the documented **ungated** label
    `FRESHNESS_GATE_LABEL` = *"checks unavailable: import path does not run the
    publication gate (A1 NOT enforced)"*. The token `A1 NOT enforced` is the same one
    `cjena_etl/fold.py` uses for `allow_missing_checks`, so `gate_verified` is honestly
    **false** for these rows (service/routers/v2.py reports `gate_verified = NOT
    (gate_reason LIKE '%A1 NOT enforced%')`). The date is real; the *trust* claim is
    withheld until the ETL folds the day with the real gate, whose own upsert replaces
    this row.
  - **Best-effort**: any failure (no `_atomic`, DB error) is logged and swallowed —
    a freshness row never fails a chain import.
  - **Never clobbers a gate row**: the upsert `WHERE` clause only replaces rows whose
    `gate_reason` contains the ungated token; gated `folded`, `blocked`, and
    `aborted_close_ratio` rows stand. An ungated `folded` is never downgraded to
    `no_data`. A SQL-level race guard pins this independently of the Python check.
- `process_prices` now returns a `PriceImportSummary(inserted, declared, stores)`;
  `process_chain` passes the **declared** row count and distinct store count into
  `record_freshness` (stable across re-imports — `add_many_prices` is ON CONFLICT DO
  NOTHING, so an inserted-count would drift to 0 on a re-run).

### `scripts/backfill_freshness.py` — heals the rows already missed (new)

- Requires a DSN via `CJENA_BACKFILL_DSN` (refuses to run without it). A dry run
  accepts the SELECT-only `cjena_ro` DSN; `--apply` requires the read-write `cjena_rw`
  DSN and verifies `INSERT`/`UPDATE` privileges before writing.
- **Dry-run is the default**; `--apply` writes in a single transaction (all-or-nothing).
- Plans from two indexed queries (a per-chain `LATERAL` version timed out against the
  45.7M-row `prices` table): step 1 finds each chain's newest price date (or `--date`),
  step 2 counts `prices_in`/`n_stores` for exactly those pairs.
- Same replaceability rules as the importer: gated rows are skipped, ungated rows are
  refreshed, an ungated `no_data` is upgraded to `folded`. Writes the same
  `FRESHNESS_GATE_LABEL` (imported from `service.db.import`, one source of truth).
- Exit 1 on misconfiguration (missing DSN, `cjena_ro` + `--apply`, missing `cjena`
  schema, insufficient privileges, bad `--date`).

**How to run the backfill** (the rig credential pattern, password never stored):

```bash
# dry run (read-only, prints the plan, writes nothing) — cjena_ro is fine here:
sudo systemd-creds decrypt /etc/cjena/ro-db-password.cred   # -> $PW
CJENA_BACKFILL_DSN="postgresql://cjena_ro:${PW}@127.0.0.1:5432/cjena" \
  uv run python scripts/backfill_freshness.py

# apply (writes) — needs the rw role:
sudo systemd-creds decrypt /etc/cjena/importer-db-password.cred   # -> $PW
CJENA_BACKFILL_DSN="postgresql://cjena_rw:${PW}@127.0.0.1:5432/cjena" \
  uv run python scripts/backfill_freshness.py --apply
# optional: --date 2026-12-06 to restrict to chains with prices on that date
```

---

## 3. Test proof (offline — fixtures, never the live DB)

- `tests/test_freshness_import.py` — 21 tests. Includes the regression
  `test_every_loaded_chain_has_a_freshness_date` (4 chains through the real
  `process_chain`; fails on the pre-fix code because `fold_runs` stays empty), the
  ungated-token contract, the SQL race guard, the replaceability table, and
  best-effort degradation.
- `tests/test_freshness_backfill.py` — 17 tests. The script's `asyncpg.connect` is
  monkeypatched with a fake; covers the misconfiguration exits, the dry-run-writes-
  nothing guarantee, and that `--apply` writes only replaceable rows in one
  transaction with real counts and the ungated label.

These tests **fail if a chain row lacks a date** (the regression test) and pin the
`A1 NOT enforced` token contract so the importer, the backfill, and v2.py's `NOT LIKE`
match cannot drift apart.

Full project checks (all green):

```
uv run ruff format --check .   -> 106 files already formatted
uv run ruff check .            -> All checks passed!
uv run ty check                -> All checks passed!
uv run pytest -x -q            -> 527 passed, 1 skipped
```

---

## 4. Backfill applied + endpoint shape after (measured)

The dry run (`evidence/freshness-129/backfill-dry-run.txt`) planned **30 INSERT + 6
SKIP = 36 chains**; the 6 skips are exactly the existing gate rows (boso/konzum/ntl
gated `folded`, lidl/tommy/studenac `blocked`). `--apply` then wrote those 30 rows
(`evidence/freshness-129/backfill-apply.txt`), and the live endpoint was re-captured
(`evidence/freshness-129/endpoint-after.json`):

| metric | before | after |
|---|---|---|
| chains reported | 36 | 36 |
| `latest_price_date` dated | **3** | **33** |
| `latest_price_date` null | **33** | **3** |
| top-level `latest_price_date` | 2026-12-06 | 2026-12-06 |
| `gate_verified` true / false / null | 3 / 0 / 33 | 3 / **30** / 3 |

The response **shape is unchanged** (same top-level keys `generated_at`,
`latest_price_date`, `chains`; same per-chain keys `chain`, `chain_name`,
`latest_price_date`, `stale_days`, `gate_verified`) — only the values changed. The 3
chains still null after the backfill are **lidl, studenac, tommy** — exactly the issue
#65 blocked folds the backfill correctly skipped (their only `fold_runs` row is
`blocked`, and `/v2/freshness/` trusts `folded` only). Their dates are real in
`public.prices` and served from `/v2/prices/`; the freshness null is honest until #65
resolves the import mismatch.

Post-backfill `cjena.fold_runs` (read-only): `folded` 33 (3 gated + 30 ungated),
`blocked` 3 (untouched). The 30 ungated rows carry `gate_verified: false` — the date is
real, the trust marker is withheld until the ETL folds those days with the real
publication gate, which replaces the row on its next run.

---

## 5. Findings / follow-ups

- **No new issue filed.** The 3 remaining null chains (lidl, studenac, tommy) are
  already covered by open issue **#65** (import row-count/sum mismatch → `blocked`
  folds). Filing a freshness issue for them would duplicate #65.
- The 30 backfilled rows are intentionally `gate_verified: false`. They become
  `gate_verified: true` automatically once `cjena_etl` folds those chain-days with the
  real gate (the ETL upsert replaces the ungated row). No action needed; this is the
  documented, honest end-state until the ETL runs.