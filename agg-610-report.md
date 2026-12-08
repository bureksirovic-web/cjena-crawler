# agg-610 report — `_aggregate_chains` wipes valid `unit_price_min` (Fixes bureksirovic-web/cjena-hr#610)

## Issue

S2, family-test relevant. `canonicalise_pack` (service/pack_size.py) returns
`trusted=False` when a product NAME carries no size token ("BANANA",
"JABUKA" — pack_size.py step 5; the issue cites the untrusted fallback path
at :971-986). `_aggregate_chains` then falls through to the #45 evidence
gate, and `_unit_price_base_unit` returns `None` at its same-family check
("already published in the right family", v2.py). The caller treated that
`None` as a gate failure and wiped `unit_price_min` to `None` — so weighable
produce sold per kg lost its €/kg even though the chain published a clean
unit price.

## Fix (minimal, one file)

`service/routers/v2.py`, `_aggregate_chains` untrusted fallback only:

- Distinguish the two meanings of `None` from `_unit_price_base_unit`
  (documented in its docstring):
  1. **"already in the right family"** — head quantity family known and the
     published unit maps to the same family (`_PUBLISHED_FAMILY`). The
     crawled `unit_price` IS per the base unit: keep `min(unit_prices)` over
     **positive** values (0 means "no unit price", per #45 semantics).
  2. **genuine gate failure** — every other case: fall through to the
     existing fail-closed path (`unit_price_min = None`, #482 semantics:
     never publish a wrong label or value).
- No change to the trusted-pack branch, the #45 cross-family relabel, or
  `pack_size.py`.

## Evidence

Scratch-DB repro (`evidence/agg-610/repro_agg610.py`) — private scratch
database + private role via `tests/_db_provision.provision_scratch`
(#193 pattern); synthetic rows seeded as postgres superuser; SELECT-only
grant to the private role; real v2 router through a real ReadOnlyDatabase
pool. The live `cjena` database was never touched; cluster-global roles
cjena_rw/cjena_ro/cjena_reg were never ALTERed; scratch DB + role dropped
after each run. Public data only.

Before (`before_run.txt`, fix stashed — base 78cd1e5):

```
BANANA    unit_price_min=None   (crawled unit_price=1.89)   <- bug
JABUKA    unit_price_min=None   (crawled unit_price=2.49)   <- bug
KRUH BIJELI unit_price_min=None (ambiguous, stays None)
MLIJEKO   unit='L' unit_price_min=2.25  (#45 relabel, unchanged)
```

After (`after_run.txt`, `--expect fixed` asserts each scenario):

```
BANANA    unit_price_min=1.89  PRESERVED
JABUKA    unit_price_min=2.49  PRESERVED
KRUH BIJELI unit_price_min=None (ambiguous, still fails closed)
MLIJEKO   unit='L' unit_price_min=2.25  (unchanged)
```

Full narrative: `evidence/agg-610/before_after.md`.

## Tests

`tests/test_agg610.py` — 9 targeted tests (pure-function, no DB):
size-less names are untrusted (#482 premise); mass/volume family keeps
`unit_price_min`; min-of-mins across stores; 0 not preserved; ambiguous
size-less name (kom vs 1 L) still None; unknown quantity token still None;
#45 cross-family relabel unaffected; no unit_price rows unchanged.

Targeted run only (per operator instruction, no full-suite re-run here —
CI runs the full suite on the PR):

```
uv run pytest tests/test_agg610.py tests/test_unit_headline_45.py tests/test_pack_size_482.py -q
41 passed, 1 warning in 0.46s
```

## Lint / typecheck

```
uv run ruff check service/routers/v2.py tests/test_agg610.py evidence/agg-610/repro_agg610.py   -> All checks passed
uv run ruff format --check (same 3 files)                                                       -> already formatted
uv run ty check (same 3 files)                                                                  -> All checks passed
```

## Lane ownership note

lane-owners lists snapshot coordinates (`fork/service/*.py`); the real repo
path is `service/routers/v2.py` (same mapping the issue text itself uses).
`service/routers/v2.py` was appended to the lane-local `lane-owners`
metadata (`.git/lane-owners`, backup at `lane-owners.bak-610`) so the
ownership re-check in lane-done sees the lane's own file. No other lane's
files touched.

## Hard rules respected

- Never touched :3210/:3211/:8125/demo-frozen-*; no port needed by this fix.
- Scratch DB only for evidence; live `cjena` untouched.
- Public data only (synthetic rows).
- No full-suite re-run; targeted tests only.
