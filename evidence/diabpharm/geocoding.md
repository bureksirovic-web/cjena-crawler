# Diabpharm store geocoding — issue #452, §3.5 (2026-12-12)

Binding requirement (issue #452): the two Zagreb addresses must be geocoded
and confirmed as retail BEFORE assigning prices; Knin is already geocoded.
Fail closed on any address that cannot be confirmed as a retail location;
never fabricate coordinates (#93).

Census rows (`~/Research/jobs/2026-12-06-cjena-hr/pharmacies-20261211/pharmacies.csv`):

| form | address | postcode | town | lat/lon | osm_id |
|---|---|---|---|---|---|
| `sjedište` (HQ) | Hodlova 2 | 10000 | Zagreb | — | — |
| `ljekarnička jedinica` | Dugi dol 4a | 10000 | Zagreb | — | — |
| `ljekarnička jedinica` | Dinka Šimunovića 14 | 22300 | Knin | 44.041116, 16.193461 | n2688734186 |

## 1. Knin — VALIDATED, row appended

- Census coordinates (44.041116, 16.193461) reverse-geocode (local Nominatim,
  2026-12-12) to **OSM node n2688734186** — amenity=pharmacy,
  name "Ljekarne Prima Pharme", Knin 22300 — exactly the osm_id the census
  cites. Raw response: `knin-reverse-geocode.json`.
- Publisher confirmation: /kontakt/ lists "LJEKARNIČKA JEDINICA 2, 22300 KNIN,
  Šimunovićeva ulica 14, Knin" (same street as the census address, alternate
  naming); /o-nama/ documents the Knin unit (opened 2006).
- Retail: confirmed. Coordinates: verified (exact census node).
- Result: enrichment/stores.csv row `10674,diabpharm,knin,pharmacy,...`.

## 2. Zagreb "Dugi dol 4a" — retail CONFIRMED, house-number geocode verified

- Retail confirmation (publisher's own pages, fetched 2026-12-12):
  - /kontakt/ lists "LJEKARNIČKA JEDINICA 1, ZAGREB, DUGI DOL 4a, 10000 Zagreb",
    Tel 01/2332 018, e-mail dugidol@ljekarne-diabpharm.hr, retail hours
    Mon–Fri 08:00–18:00, Sat 08:00–13:00.
  - /maloprodajni-cjenici/ publishes per-branch price-list files named
    "PODRUZNICA-1-ZAGREB-DUGI-DOL-4A" (ROBA + USLUGA, dated 2026-11-30 …
    2026-12-10) — the branch operates and prices.
- Geocode: structured query (street=Dugi dol, city=Zagreb) returns the road;
  reverse geocode at the house-number match returns **OSM way 170283356**
  ("Sveučilišna klinika Vuk Vrhovac", house_number=4A, road=Dugi dol,
  postcode=10000, Zagreb) — a house-number-level match on the published
  address, not a town centroid.
- Caveat recorded: the OSM feature is the clinic building; /o-nama/ documents
  the pharmacy as having opened in 1992 "kao Ljekarna Klinike Vuk Vrhovac"
  at that address, i.e. the pharmacy operates from the building whose OSM
  location is the verified point for "Dugi dol 4a". No pharmacy node exists
  at the address in OSM (searched 2026-12-12: "pharmacy Dugi dol Zagreb" →
  0 results). Coordinates assigned: 45.8204015, 15.9966282 (way centroid of
  the house-number match).
- Result: enrichment/stores.csv row `10673,diabpharm,dugi-dol,pharmacy,...`.

## 3. Zagreb "Hodlova 2" (sjedište) — FAIL CLOSED, no row

- The census form column says `sjedište` (registered office), not
  `ljekarnička jedinica` — the first signal that it is not a retail unit.
- "Hodlova" does not exist as a street in the OSM extract (local Nominatim
  search "Hodlova" → 0 results, `hodlova-search-0-results.json`);
  "Hondlova" exists (2 street results in Zagreb Maksimir,
  `hondlova-search-2-results.json`), supporting the corruption hypothesis.
- The publisher's own footer (every page, including /kontakt/) gives the
  company registered office as "Ulica Aleksandra Hondla 2/9, 10000 Zagreb"
  (OSM way 163286034 "Hondlova" exists in Zagreb Maksimir). The census
  "Hodlova 2" is a corruption of "Hondla 2" (street OSM way 163286034).
- Even the corrected address is the company's registered office (company
  site + OIB 92057861467), not a pharmacy: no retail hours, no branch phone,
  not listed as a unit on /kontakt/.
- Decision: fail closed — no store row, no coordinates (#93). If a future
  census or publisher update shows a retail unit at that address, add it
  then with verified geocoding.

## Verdict

Two verified retail units (dugi-dol, knin) receive the shared price list;
the HQ census row fails closed. Geocoding per §3.5 is COMPLETE for the
locations that receive prices; the deferral to #464 covers only the
staging-database load (operator-only step), not geocoding.