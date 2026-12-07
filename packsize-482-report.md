# packsize-482 — canonical pack normalisation in the API (cjena-hr #482)

Lane: `lane/packsize-482` (API half only; web half owned by lane B).
Fixes bureksirovic-web/cjena-hr#482 — "Wrong pack size and unit-price label
(330 kg, €/kom for grams) — normalise packs in API".

## Verdict

DONE. The API now publishes one canonical pack per product (dimension +
size in kg / l / pieces), parsed name-first with the chain quantity as
corroboration; on disagreement the name wins and the disagreement is
logged. Unit price = price / size in base units, so the label is always
€/kg, €/l or €/kom. When the size cannot be trusted, `unit_price` is
`null` and no label is shown — never a wrong one.

## The bug (measured live, read-only)

Owner on a phone in Đakovo, search "čokolino":

    COKOLINO TOFFEE 330 G LINO · 330 kg · 5,49 € · 16,64 €/kom · Kaufland

The label said €/kom while the value was per kilogram, and `base_quantity`
said "330 kg" for a 330 g pack. Root cause: `_aggregate_chains` published
the crawled sales unit ("kom") and the crawled quantity as-is; the unit
label followed whichever column the crawler happened to fill, never the
product's own name. (Detail probe `/v2/products/3856020290245/` on the old
code: 11 chains, all names contain "330"; vrutak even showed
`base_quantity 7.0` from a "-7/1-" fragment in the name.)

## The fix

- `service/pack_size.py`: new `canonicalise_pack(name, quantity, unit)` →
  `CanonicalPack(family, size, trusted, source, disagreement)`.
  - Name first: the first "<number> <unit>" token whose size is plausible
    ("330 G", "1KG", "0,5 L", "10 kom"; Croatian decimal comma accepted).
    Fallback: the crawl's "N/1" pack convention (2..99 pieces; "SVJETLO
    230/1" is a model number, not a pack).
  - Chain quantity second: embedded suffix → unit field → name annotation
    ("(1 unit)"); plausibility-gated per family.
  - Name wins on disagreement; the disagreement is logged on the
    `pack_size` logger with the chain code as context.
  - The quantity string / unit field alone is NEVER trusted evidence —
    only the name (or the name's own annotation) makes a pack trusted.
    New aliases: "gr", "komada". Unknown tokens ("PZ", "bez", category
    text) are never guessed.
- `service/routers/v2.py` (`_aggregate_chains`, the single wiring point
  for search/list and detail):
  - trusted canonical pack → `unit` = family base ("kg"/"L"/"kom"),
    `base_quantity` = size, `unit_price_min` = min price / size (the
    issue's formula — the crawled `unit_price` is deliberately not
    trusted here: the crawler's per-piece fallback mislabels, e.g.
    "JAJA M 10/1" stored 0.18 € = the whole pack price).
  - untrusted → previous behaviour: the #45 unit_price evidence gate
    relabels only when proven; otherwise `unit_price: null`.
  - `raw_unit` always keeps the untouched crawled column.

## Proof

### The issue case, before → after (Đakovo, kaufland, live captures)

| | unit | base_quantity | unit_price_min | label |
|---|---|---|---|---|
| BEFORE | kom | (missing/None) | 16.64 | 16,64 €/kom ✗ |
| AFTER | kg | 0.33 | 16.636… | 16,64 €/kg ✓ |

boso "HRANA LINO 330 g ČOK.TOFFEE" (quantity "330 G"): BEFORE base_quantity
330.0 (i.e. "330 kg"); AFTER 0.33 kg, 18.45 €/kg.

### Staple set, Đakovo + Zagreb (GOAL F3 set + extras)

`evidence/packsize-482/staple_table_before_after.md` — 13 queries
(mlijeko, kruh, jaja, ulje, šećer, brašno, kava, toaletni papir,
deterdžent, pelene + čokolino, Cedevita, Coca-Cola) × 2 towns, BEFORE
(:8123, old code) vs AFTER (:8127, new code), identical parameters
(date=2026-12-07, limit default 20). Highlights:

- mlijeko: "Abc Trajno mlijeko 1L" BEFORE unit=kom → AFTER L, 1.02 €/l.
- brašno: "Mlinoprom … 1kg" BEFORE unit=kom → AFTER kg, 0.75 €/kg.
- jaja 10 kom: "JAJA M 10/1" BEFORE 0.18 €/kom (pack price mislabelled)
  → AFTER 0.018 €/kom; "JAJA SET 6 kom" BEFORE bq=1.0 → AFTER bq=6.0,
  0.71 €/kom.
- toaletni papir 10 rol: "TOAL. PERFE 10/1" → kom, bq=10.0, 0.29 €/kom;
  "BIBO 60KOM" → kom, bq=60.0, 0.03 €/kom.
- Coca-Cola 2 l: all single 2L rows AFTER unit=L, bq=2.0, up=min/2
  (e.g. kaufland 1.245 €/l); multi-packs ("2x2 l", quantity 4.16 l)
  keep the crawl's total volume, name wins, logged.
- cedevita: "CEDEVITA … 340 ml" BEFORE unit=kom / bq=None → AFTER L,
  bq=0.34, €/l.

### Zero contradictions (the required count)

`evidence/packsize-482/before_after_contradiction_count.txt`, produced by
`evidence/packsize-482/compare.py` over all 26 captures (1067 chain rows
each side; a row "contradicts its name" when the canonical pack from the
row's own name is trusted and the published unit / base_quantity /
unit_price label disagrees with it):

    BEFORE: 1067 chain rows, 943 with a trusted name pack, 703 contradicting their name
    AFTER:  1067 chain rows, 943 with a trusted name pack,   0 contradicting their name

### Disagreement logging (live, from the new server's log)

    WARNING:pack_size:cjena-hr #482 pack size disagreement (plodine):
      name='PSENICNO BIJELO BRASNO OSTRO TIP 400 1 KG MLINOPROM'
      quantity='0,100 KG' unit='kg' — name says mass 1, quantity says
      mass 0.100; using the name

## Checks

- `ruff check service/ tests/` — pass; `ruff format --check` — pass.
- `ty check service/` — pass.
- `pytest tests/ -q` — 825 passed, 6 skipped (full suite; includes the
  15 new #482 tests in `tests/test_pack_size_482.py`: the čokolino
  case, name-vs-quantity disagreement + caplog warning, null-when-
  untrusted, count products, #45 milk regression, router-level
  FakeDB tests for the issue case).
- Hydrogen: NOT RUN — backend launch failure. `git diff origin/main...HEAD |
  lane hydrogen --class code` died before review with
  `OSError: [Errno 7] Argument list too long: '/home/tomi/.local/bin/agy'`
  (the branch is 50 commits ahead of origin/main, so the piped diff exceeds
  the spawn limit). One attempt, per the check plan.

## Known limits (fail-closed by design, logged not guessed)

- "N/1" names with trailing brand words are handled ("JAJA M RAZRED
  10/1 KOKA TOMCRO" → 10 kom); a name ending in "/1 <non-unit words>"
  is never stripped as an annotation.
- "100/1" family-pack names (vrutak "-10/1-" fragment) can pick the
  fragment count; the disagreement is logged. Heuristic bound, same as
  #222's (2..99).
- Crawl overfills (lidl "Coca Cola, 2l" quantity 2.07) — name wins per
  the issue; logged.
- The web-side Croatian text fix ("Đakovo: 5 trgovina") is lane B's
  (web/lib/format.ts, ProductCard, product page) — not touched here.

## Rollback

Revert the two service files (`git revert` the commit); no schema or
data changes; the API response shape is unchanged (same fields, corrected
values).