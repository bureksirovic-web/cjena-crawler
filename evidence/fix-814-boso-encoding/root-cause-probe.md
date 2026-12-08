# Root-cause probe — cjena-hr#814 (2026-12-08, read-only)

## Live feed byte checks (boso.hr, sampled ~12 store files across 2026-12-06..08)

All sampled boso CSV files are **valid UTF-8**:
- `file` reports "Unicode text, UTF-8 text"; `bytes.decode('utf-8')` succeeds on
  every sampled file (Sikirevci 2, Opatovac, Kaniža, Bobota 3, Selna 1, Oriovac,
  Gornja Bebrina, Drenje, Breza Sapci, Vukovar VU-BORO, Disk.Genschera,
  Andrijevci 2).
- Raw `0xC6` byte count: **0** in every sampled file.
- UTF-8 Ć (`C4 86`) count: 506–2214 per file (correct spelling present).
- UTF-8 Æ (`C3 86`) count: 52 in the Andrijevci 2 file alone — the corruption
  is inside the UTF-8 text, not a transport-layer decode problem.

Verbatim corrupted row from the live 2026-12-08 Andrijevci 2 file:

    ŠEÆER KRIST 1 kg VIRO;379506;VIRO;1000 G;KOM;0.99;0;0.99;3859888112049;3859888112049;1.33

Same file's header (verbatim):

    naziv;šifra;marka;neto količina;jedinica mjere;MPC;posebni oblik prodaje;cijena za jedinicu mjere;barkod;ean barkod;bazna cijena

Other corrupted names in the same live file: `PIÆE FANTA 330 ml LIM.`,
`BOŽIÆ ZVIJEZDE 7,5 cm 6/1 ZLAT.2`, `SVIJEÆA ROÐENDAN 9`, `PRSA PIPO 1 kg SM.VREÆICA`.

## Mechanism proof

    'ŠEĆER'.encode('cp1250').decode('cp1252') == 'ŠEÆER'   # True
    'ŠEÆER'.encode('cp1252').decode('cp1250') == 'ŠEĆER'   # True
    'ŠEĆER'.encode('cp1252')                               # UnicodeEncodeError (Ć not in cp1252)

The last line is why the repair is safe: correct text cannot contain Æ/È/Ð.

## Corrupted-character census (crawl-root data 2026-12-06..08, boso/products.csv)

| date       | Æ (U+00C6) | Ć (U+0106) | rows |
|------------|-----------|-----------|------|
| 2026-12-06 | 60        | 2196      | 12696 |
| 2026-12-07 | 60        | 2200      | 12701 |
| 2026-12-08 | 56        | 2214      | 12714 |

2026-12-08 non-ASCII census (names/brands/categories): Č 3372, Š 2770, Ć 2214,
Ž 1519, Đ 214, **È 97**, **Æ 56**, € 26, **Ð 7**, ć 2, – 2, š 2, ď 1, Ä 1,
˛ 1, ” 1, × 1, đ 1. Only Æ/È/Ð are the cp1250↔cp1252 confusions (their cp1250
readings are Croatian letters); the rest pass through untouched.

Corrupted-word frequencies (all three days): BOŽIÆ 88, IGRAÈ 78, ÈOKOL 34,
PIÆE 17, DJEÈJI 12, UPALJAÈ 9, ÈARAP 9, ŠEÆER 9, PAPUÈ 9, … (all Croatian words).

## Demo DB state (read-only, cjena @ 127.0.0.1:5432, cjena_ro)

    chains.code='boso' -> id 4
    chain_products where chain_id=4: 12695 rows, all created 2026-12-06
    of those, rows containing Æ (chr(198)): 58
    example rows: ŠEÆER KRIST 1 kg VIRO (code 379506), PIÆE FANTA (011527),
                  BOŽIÆ ZVIJEZDE (124362), SVIJEÆA ROÐENDAN 9 (125607), ...
    chain_prices for chain 4: 0 rows (products only, no prices stored yet)

Other chains with mojibake-looking chars in the same DB: mueller 6, ribola 5,
studenac 22 (Å/Ã/Â patterns) — separate feeds, out of scope for #814.

## Crawl timing (for the re-crawl alternative)

2026-12-08 boso pass: 4055 s (~68 min), 281 stores, 12713 products, 985529
prices (crawl-root/logs/2026-12-08/boso.log).