# pharmad-442 report — Ljekarne PharmAD adapter (issue #442)

Lane `pharmad-442`, branch `lane/pharmad-442`, 2026-12-12.

## What was added

- `crawler/store/pharmad.py` — `PharmadCrawler(BaseCrawler)`, `CHAIN = "pharmad"`.
  Crawls the chain's single flat webshop price list
  `https://www.ljekarne-pharmad.hr/cjenik/aktualni.xml` (NN 132/2026 shape,
  lowercase `<cjenik verzija="1.0">` / `<proizvodi>` / `<proizvod>` tags).
- Registration (additive, 4 shared files): `crawler/crawl.py`,
  `crawler/cli/daily.py` (EXPECTED), `service/chain_names.py`
  ("Ljekarne PharmAD"), `service/chain_categories.py` ("pharmacy").
- `enrichment/stores.csv` rows 10677–10680 — the four census-confirmed
  outlet stores (brdovec, senkovec, klanjec, zabok), ids above the
  maximum (revalidated after the rebase onto main: diabpharm #500 took
  10675–10676, so the lane rows moved from 10675–10678 to 10677–10680).
- `tests/test_pharmad.py` — 26 offline tests; fixture
  `tests/fixtures/pharmad/aktualni.xml` is the byte-exact captured
  envelope + complete first `<proizvod>` of the live file (2026-12-12);
  the sale-row test embeds the verbatim second captured row (Omron,
  posebni_oblik_prodaje "da"). HTTP fully mocked; no test touches the
  network.
- Evidence under `evidence/pharmad-442/`: `aktualni.xml` (full live
  capture, 317,451 bytes, HTTP 200), `robots.txt` (live, HTTP 200),
  `scratch_counts_output.txt` (live crawl_chain measurement).

## DECISION rulings honoured (not re-litigated)

- Coverage target = 4 distinct HZZO-confirmed outlets: Brdovec (Zagrebačka
  99), Šenkovec (Zagreba ulica 61), Klanjec (Kraljevec na Sutli 131),
  Zabok (Dubrava Zabočka 90B). OSM-only Donji Laduč (census line 1630)
  excluded. Census lines 1348 + 1349 (same Brdovec address) collapsed to
  ONE store row.
- One shared webshop price list applies to all 4 outlet store rows; the
  envelope `<adresa>` (Brdovec HQ) and object code WEB-01 are validated
  and logged, never used as a store identity. Store codes are town slugs
  (the Vuković pattern); metadata resolved via `enrichment/stores.csv`
  (`get_mapped_store`).
- daily.py EXPECTED reflects 4 stores, MEASURED LIVE via `crawl_chain`
  at implement time (below), measurement date recorded.
- Store IDs above the current max, revalidated after the rebase: main
  advanced with diabpharm (#500, ids 10675–10676) during the lane, so the
  lane rows were renumbered to 10677–10680 on rebase (the DECISION's
  revalidate-after-rebase rule).
- Robots-loaded flag set ONLY after a successful robots.txt fetch
  (vukovic/marusic pattern), with the retryable regression test
  `test_robots_fetch_failure_is_retryable` (guide sketch, incl. denied URL
  → zero XML requests via `test_robots_disallow_blocks_chain_with_zero_xml_requests`).
  Polite: `REQUEST_DELAY = 1.0`, robots respected (live robots.txt
  publishes no Disallow rules; 404 = "no rules"; any other failure fails
  closed and stays retryable).

## Live EXPECTED measurement (never guessed)

`EXPECTED["pharmad"] = (4, 684, 2_736)` — measured 2026-12-12 via
`crawl_chain("pharmad", date, tmpdir)` against the live site:
publication date 2026-12-12, publisher object WEB-01, broj pohrane 73.
699 raw `<proizvod>` rows minus 15 rows with an empty `<sku>` (the
publisher's own gap — the Tosama rows; the Marušić empty-SifraArtikla
pattern: sku is required because the barcode synthesis needs it) = 684
products, applied to the 4 outlet stores = 2,736 price rows, 0 blocked,
0 failed downloads. Evidence:
`evidence/pharmad-442/scratch_counts_output.txt`.

## Coordinates (independently verified, none invented — #93)

Verified through the repo's own geocoder client
(`crawler/store/geocoder_client.py`) against the self-hosted Nominatim
(127.0.0.1:8220) on 2026-12-12:

| store | address | coords | source |
|---|---|---|---|
| brdovec | Zagrebačka 99, 10291 | 45.8783548, 15.7344647 | Nominatim "Zagrebačka 99, 10291 Prigorje Brdovečko" → Zagrebačka ulica road match in Prigorje Brdovečko, 10291 (street-level; house 99 not in OSM) |
| senkovec | Zagreba ulica 61, 10292 | 45.887812, 15.694879 | census coordinates, independently confirmed: OSM pharmacy node n14206413705 reverse-geocodes to the same point |
| klanjec | Kraljevec na Sutli 131, 49290 | 45.9852505, 15.7283121 | OSM pharmacy building a2976926240 / way 1488463120 at "131, Kraljevec na Sutli" (house-number level) |
| zabok | Dubrava Zabočka 90B, 49210 | 46.0215225, 15.9501465 | Nominatim "Dubrava Zabočka 90B, Zabok" → Dubrava Zabočka village match in Grad Zabok (street-level; house 90B not in OSM) |

Brdovec and Zabok are the best matches the geocoder can give (street/
village level); the house numbers are not in OSM there. Census town/postcode
columns supply city/zipcode (Brdovec 10291, Šenkovec 10292, Klanjec 49290,
Zabok 49210); census addresses normalized to single spaces. The publisher
website lists only the Brdovec address (checked /kontakt and /cjenik on
2026-12-12), so census is the outlet authority (the DECISION ruling).

## Checks (all green before commit)

- `uv sync --frozen` OK.
- `uv run --frozen pytest -q tests/test_pharmad.py` → 26 passed.
- `uv run --frozen pytest -q` (full suite) → 3753 passed, 471 skipped,
  0 failed (280.79 s).
- `uv run --frozen ruff check` → All checks passed.
- `uv run --frozen ruff format --check` → 468 files already formatted.
- `uv run --frozen ty check` on the changed files → All checks passed.
- Enrichment CSV verification (issue script shape): 4 pharmad rows,
  unique ids, unique (chain_code, code) pairs, lat/lon in bbox — pinned
  by `test_enrichment_rows_unique_and_in_bbox`.

## Schema verification (live, 2026-12-12)

Fetched after the robots check (polite, ≥1 s apart): HTTP 200, 317,451
bytes. Envelope exactly as the DECISION states (`verzija="1.0"`,
`oblik_objekta=webshop`, `oznaka_objekta=WEB-01`, `broj_pohrane=73`,
offset-aware `generirano=2026-12-12T07:00:06+01:00`); 699 `<proizvod>`
rows; fields naziv, sku, marka, aktualna_cijena, posebni_oblik_prodaje
(ne 620 / da 79), naziv_posebnog_oblika_prodaje, sidrena_cijena,
referentni_datum (2026-09-10 on all rows), barkod, dostupnost (dostupno
on all 699). First row matches the DECISION's complete real first row
verbatim (Abela pharm bulardi kapsule 10 kom / C008938 / ABELA PHARM /
11.98 / ne / 11.98 / 2026-09-10 / 1255 / dostupno). No barkod on the
measured file is a valid EAN (internal codes; 40 rows carry none), so
USE_CHAIN_ID_FOR_INVALID_GTIN + `pharmad:<sku>` synthesis is load-bearing.
All 79 "da" rows have aktualna < sidrena (sale rows), confirming the
special_price mapping.

## Deviations and notes

- The guide's exact-expectation table was for an 11 December sample
  (broj_pohrane 72); the fixture uses the newer 2026-12-12 live capture
  (broj_pohrane 73), and the expectations were updated together per the
  guide's instruction.
- Geocoding IS implemented for the 4 rows (verified above); the
  "stores geocoded" pipeline refresh and staging load remain deferred to
  #464 (the lepes/talan/vukovic/marusic pattern).
- CHANGELOG.md entry included under Unreleased (owned glob).
- `store_type` set to "pharmacy" at chain level (the lepes/marusic
  precedent); the enrichment rows also carry type=pharmacy.
