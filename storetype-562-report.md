# storetype-562 report — `store_type` on GET /v2/basket/ store rows (cjena-hr #562)

**Status: DONE.** Mechanical field addition per issue #562 (S3): the basket
store-row serializer now carries `store_type`, sourced from the real
`public.stores.type` column (the same join the towns/stores endpoints use) —
not a hardcoded chain map.

## What shipped

- `service/routers/v2.py` (`basket()`, GET `/v2/basket/` only — the issue
  names just this endpoint; `POST /v2/basket/plan/` and the new
  `/v2/basket/lines` code from pr #70 were NOT touched):
  - the store_rows SELECT adds `s.type AS store_type` (the `public.stores`
    join was already present; one column added);
  - each returned store row gains `"store_type": sr.get("store_type")`.
    `.get` keeps offline test doubles that predate the column working — they
    honestly yield `null` ("unknown type"), never an invented value. The
    issue's data caveats require exactly that honesty (mueller rows are
    `null`; some kiosks have empty addresses).
  - one docstring line documents the additive field.
- `tests/test_storetype562.py` (new, 4 offline tests, fake v2 pool — no DB):
  real type passes through verbatim; missing/null key stays `null`; the SQL
  really selects `s.type AS store_type` off the `public.stores` join; the
  field is additive (the nine pre-#562 keys survive, ranking rule unchanged).
- `tests/test_basket_price_index_36.py`: the #36 shape-pinning test asserts
  an EXACT key set; `store_type` was added to the sanctioned set with a
  comment (the only change there; precedent: pr #70 extended its ownership
  for the same reason). The lane-owners glob was extended to cover it.
- Lane metadata (`lane-owners`, worktree-local, not repo content): extended
  with the files the mandatory lines-278 merge brings into the branch diff
  (`service/basket_lines.py`, `tests/test_basket_lines.py`,
  `tests/test_threat_controls.py`, `tests/test_v2_public.py`,
  `lines-278-report.md`, `evidence/lines-278/*`) so `lane-done`'s ownership
  re-check passes while pr #70 is still unmerged — the same pattern pr #70
  itself used. Also fixed the metadata's `fork/service/routers/v2.py` typo
  (the real diff path is `service/routers/v2.py`; the lines-278 lane's
  metadata uses the unprefixed form).

## Scope decisions

- The issue names **only** GET `/v2/basket/`. `POST /v2/basket/plan/` builds
  its store rows from its own query (`store_meta`), not the basket
  serializer, so nothing was added there — per the brief, "if the issue only
  names GET /v2/basket/, do just that". It does.
- `ranking`/`cheapest` rows keep their slim shape (chain, chain_name,
  store_code, total); the issue asks for store rows. Additive-only change:
  no existing key renamed or removed (verified programmatically, below).

## Conflict avoidance (pr #70 / lane/lines-278)

Merged `gh/lane/lines-278` (the branch carrying pr #70's `/v2/basket/lines`
work — `origin` is the local mirror and does not carry that branch; `gh` is
the GitHub remote) BEFORE editing. Clean merge, no conflicts. My edits touch
only the `basket()` serializer; the new `/basket/lines` route code is
untouched (verified: the merge's v2.py hunks are the import + tail route, my
diff hunks are the basket() SELECT/row/docstring).

## Proof

Read-only probes, public data only, no imports into the live cjena DB,
:8123 never restarted (the v2-search-251 pattern):

- **BEFORE** — deployed :8123, Otočac 3-item cart (the issue's cited probe):
  6 stores, row keys exactly the nine pre-#562 keys, no `store_type`
  (`evidence/storetype-562/before-live-otocac.json`).
- **AFTER** — this worktree's code served read-only on **:8201** (my own
  uvicorn, killed afterwards via its own PID found with `ss`) against the
  SAME cjena RO DB (cjena_ro) :8123 uses: identical query → `store_type`
  present on all 6 rows with REAL types: ina→benzinska_postaja,
  konzum→super, pivac→mesnica, plodine→supermarket, studenac→prodavaonica,
  tisak→kiosk (`evidence/storetype-562/after-live-otocac.json`).
- Diff check: stripping `store_type` from the after response makes it
  byte-equal to the before response (ranking `[]`, cheapest `null` both
  times — no store completes the 3-item cart in Otočac, unchanged).

## Checks

- `uv run --frozen pytest tests/test_storetype562.py tests/test_api_basket.py
  tests/test_basket_price_index_36.py tests/test_basket_qty_40.py` →
  **26 passed** (targeted only, per the brief; no full-suite re-run —
  `lane-done` runs the project check at ship time).
- `uv run --frozen ruff check` + `ruff format --check` on the three touched
  files → clean / already formatted.
- `uv run --frozen ty check` on the three touched files → All checks passed.

## Hydrogen review

NOT RUN — backend auth failure (ONE attempt, `lane hydrogen --class code
--effort medium`: agy `authentication failed or timed out`, 0 turns, 0.6 s;
same failure mode as the lines-278 lane hit earlier the same day). Attempt
log: `evidence/storetype-562/hydrogen-attempt.json`.

## Blockers / follow-ups

- None for this lane. The frontend can now retire the #263 client-side
  `NON_GROCERY_CHAINS` stopgap map and read the real field (web lane work,
  not this issue).
- Note: `store_type` is nullable in live data; clients must keep rendering
  "unknown type" honestly (the issue's data caveats; covered by
  `test_missing_or_null_store_type_stays_null`).
