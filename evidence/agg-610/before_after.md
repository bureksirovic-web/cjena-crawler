# cjena-hr #610 — before/after scratch-DB repro

Repro script: `repro_agg610.py` (this dir). It provisions a PRIVATE scratch
database + private role (`tests/_db_provision.provision_scratch`, the #193
race-free pattern), seeds SYNTHETIC rows as the postgres superuser, grants
the role SELECT-only, and runs the REAL v2 router against the scratch DB
through a real `ReadOnlyDatabase` pool. The live `cjena` database is never
touched; the scratch DB and role are dropped at the end.

## BEFORE (fix stashed via `git stash push service/routers/v2.py`)

`before_run.txt` — OBSERVE mode, base code 78cd1e5:

```
BANANA                          canonical_trusted=False unit='kg'  unit_price_min=None   (crawled unit_price=1.89)
JABUKA                          canonical_trusted=False unit='kg'  unit_price_min=None   (crawled unit_price=2.49)
KRUH BIJELI                     canonical_trusted=False unit='kom' unit_price_min=None   (crawled unit_price=0.99)
MLIJEKO ZBREGOV 2.8% 1/5 VINDIJA canonical_trusted=False unit='L'  unit_price_min=2.25  (crawled unit_price=2.25)
```

BANANA/JABUKA: size-less names in the right family (per kg) — the valid
unit_price_min is WIPED to None. That is the bug.

## AFTER (fix applied, `--expect fixed` asserts the shape)

`after_run.txt`:

```
BANANA                          canonical_trusted=False unit='kg'  unit_price_min=1.89  (crawled unit_price=1.89)
JABUKA                          canonical_trusted=False unit='kg'  unit_price_min=2.49  (crawled unit_price=2.49)
KRUH BIJELI                     canonical_trusted=False unit='kom' unit_price_min=None  (crawled unit_price=0.99)
MLIJEKO ZBREGOV 2.8% 1/5 VINDIJA canonical_trusted=False unit='L'  unit_price_min=2.25 (crawled unit_price=2.25)
RESULT: all scenarios as expected
```

- BANANA/JABUKA: unit_price_min PRESERVED (1.89 / 2.49), unit unchanged.
- KRUH BIJELI: genuinely ambiguous (unit "kom" vs quantity "1 L",
  unit_price == price = per-piece fallback) — still fails closed (None).
- MLIJEKO: the #45 cross-family relabel (kom -> L, 2.25) unchanged.

`canonical_trusted=False` on every scenario confirms the #482 premise from
the issue: size-less names never reach the trusted-pack branch, so the fix
lives entirely in the untrusted fallback path.
