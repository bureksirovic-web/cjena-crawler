# cjena-hr #278 — GOAL F3 proof (10-staple list)

List (issue #278, verbatim): mlijeko 2, kruh, jaja 10, ulje 1l, toaletni papir, kava, šećer 1kg, brašno, deterdžent, pelene — run against Đakovo, Virovitica, Zagreb on the local read-only API (worktree build, `POST /v2/basket/lines`).

## Đakovo (`djakovo`, as_of 2026-12-07)

- Stores returned: 32
- Latency (curl total, single request): 0.897528 s (budget 5 s)
- Ranking (complete stores, total asc): [] — no store completes all 10 lines
- Split (F8): None
- Ambiguous lines: 10
- Unknown EANs: []

### Single-store answer — best coverage: store 324 (Lidl Đakovo, lidl): 6/10 lines priced (total: none — incomplete)

| line | query | chosen at best store |
|---|---|---|
| 0 | mlijeko | ABC UHT Mlijeko 2,8% — 0,86 €/l × 2 = 1.73 € |
| 1 | kruh | BO Kruh bijeli — 1,38 €/kg × 1 = 1.38 € |
| 2 | jaja | — (missing) |
| 3 | ulje | Bučino ulje — 10,86 €/l × 1 = 10.86 € |
| 4 | toaletni papir | Toaletni papir Floralys 3sl. — 2,50 €/kom × 1 = 2.5 € |
| 5 | kava | — (missing) |
| 6 | šećer | 1KG AGRAGOLD BIJ KRIST ŠEĆER — 0,85 €/kg × 1 = 0.85 € |
| 7 | brašno | — (missing) |
| 8 | deterdžent | — (missing) |
| 9 | pelene | Dječje pelene XL — 4,58 €/kom × 1 = 4.58 € |

Note: no store in these towns prices all 10 staples (sparse local assortment — e.g. 12/701 Zagreb stores price toaletni papir), so `ranking` is empty and `split` is null (no pair covers every line; completion claims exempt, F8). Per-line coverage below shows which stores DO price each line — the data the paste UI would render.

## Virovitica (`virovitica`, as_of 2026-12-07)

- Stores returned: 31
- Latency (curl total, single request): 0.749579 s (budget 5 s)
- Ranking (complete stores, total asc): [] — no store completes all 10 lines
- Split (F8): None
- Ambiguous lines: 8
- Unknown EANs: []

### Single-store answer — best coverage: store 8190 (KTC Virovitica, ktc): 7/10 lines priced (total: none — incomplete)

| line | query | chosen at best store |
|---|---|---|
| 0 | mlijeko | 2L Z'BREGOV TR MLIJEKO 2,8% — 0,89 €/l × 2 = 1.78 € |
| 1 | kruh | FIT KRUH 420g — 4,88 €/kg × 1 = 4.88 € |
| 2 | jaja | — (missing) |
| 3 | ulje | 1L ZVIJEZDA ULJE OMEGOL — 1,89 €/l × 1 = 1.89 € |
| 4 | toaletni papir | — (missing) |
| 5 | kava | 400G GLORIA MLJEVENA KAVA — 14,98 €/kg × 1 = 14.98 € |
| 6 | šećer | — (missing) |
| 7 | brašno | BRAŠNO 5kg MLINOPROM — 0,72 €/kg × 1 = 0.72 € |
| 8 | deterdžent | 375ML OPAL KREM DETERDŽENT — 7,87 €/l × 1 = 7.87 € |
| 9 | pelene | PAMPERS PELENE PREMIUM MIDI S2 68KOM — 0,19 €/kom × 1 = 0.19 € |

Note: no store in these towns prices all 10 staples (sparse local assortment — e.g. 12/701 Zagreb stores price toaletni papir), so `ranking` is empty and `split` is null (no pair covers every line; completion claims exempt, F8). Per-line coverage below shows which stores DO price each line — the data the paste UI would render.

## Zagreb (`zagreb`, as_of 2026-12-07)

- Stores returned: 701
- Latency (curl total, single request): 0.841582 s (budget 5 s)
- Ranking (complete stores, total asc): [] — no store completes all 10 lines
- Split (F8): {'store_a': 307, 'store_b': 701, 'total': 52.29, 'saving': None}
- Ambiguous lines: 10
- Unknown EANs: []

### Single-store answer — best coverage: store 2628 (Spar Zagreb, spar): 8/10 lines priced (total: none — incomplete)

| line | query | chosen at best store |
|---|---|---|
| 0 | mlijeko | ABC UHT Mlijeko 2,8% — 1,02 €/l × 2 = 2.04 € |
| 1 | kruh | FIT KRUH 420g — 3,79 €/kg × 1 = 3.79 € |
| 2 | jaja | DEKOR. SET JAJA NATUR — 7,99 €/kom × 10 = 79.9 € |
| 3 | ulje | 1L ZVIJEZDA ULJE OMEGOL — 1,89 €/l × 1 = 1.89 € |
| 4 | toaletni papir | — (missing) |
| 5 | kava | Gloria Minas kava XXL — 13,49 €/kg × 1 = 13.49 € |
| 6 | šećer | — (missing) |
| 7 | brašno | BRASNO HELJDINO 1 KG PODRAVKA — 3,99 €/kg × 1 = 3.99 € |
| 8 | deterdžent | 375ML OPAL KREM DETERDŽENT — 7,87 €/l × 1 = 7.87 € |
| 9 | pelene | PAMPERS PELENE PREMIUM MIDI S2 68KOM — 0,27 €/kom × 1 = 0.27 € |

Note: no store in these towns prices all 10 staples (sparse local assortment — e.g. 12/701 Zagreb stores price toaletni papir), so `ranking` is empty and `split` is null (no pair covers every line; completion claims exempt, F8). Per-line coverage below shows which stores DO price each line — the data the paste UI would render.

## Per-line coverage (stores pricing each line)

| line | query | Đakovo | Virovitica | Zagreb |
|---|---|---|---|---|
| 0 | mlijeko | 8 | 13 | 198 |
| 1 | kruh | 4 | 4 | 98 |
| 2 | jaja | 1 | 3 | 57 |
| 3 | ulje | 2 | 1 | 66 |
| 4 | toaletni papir | 1 | 1 | 12 |
| 5 | kava | 7 | 15 | 126 |
| 6 | šećer | 1 | 2 | 25 |
| 7 | brašno | 2 | 3 | 68 |
| 8 | deterdžent | 3 | 8 | 33 |
| 9 | pelene | 2 | 3 | 38 |

Counts = number of stores in the town pricing that line.
