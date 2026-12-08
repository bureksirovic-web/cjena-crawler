# Issue #177 lane 2 — geocoder service evidence (2026-12-08)

## Chosen geocoder
Nominatim 5.3.3 via `mediagis/nominatim:5.3` (mediagis/nominatim-docker,
CC0-1.0). Decision rationale + prior-art table: `docs/geocoder-177.md`.

## Host facts (measured, not assumed)
- Docker: 29.9.2; Compose 5.6.1.
- Bind: `8080/tcp -> 127.0.0.1:8220` (loopback ONLY; `docker port` output).
- Host 5432 (host postgres) NOT published; geocoder postgres stays in-container.
- Port 8220 verified free with `ss -ltn` before use (21:4x, re-checked 22:0x).
- Nominatim version: `5.3.3-0` (`nominatim --version`).
- Data: Geofabrik `croatia-latest.osm.pbf`, 202,768,680 bytes (193 MB),
  under `ops/geocoder/data/` (git-ignored).

## Import timing (time-box was ~40 min)
- Import start: 2026-12-08 20:47:17 UTC.
- "Import completed successfully in 333.66 seconds" (~5.6 min).
- API ready (HTTP 200 on /status): 2026-12-08 20:53:33 UTC.
- **Verdict: import finished well inside the time-box. DONE, not partial.**
- `import-finished` marker present in the postgres data dir.

## Live verification (STEP 4)
- Script: `evidence/geocoder-177/verify_live.py` (real store addresses read
  from cjena_ro, staging DB, 2026-12-08; chains 4/5/6, stores with lat NULL).
- Results: `evidence/geocoder-177/verification.json` + `verification.md`.
- **7/10 addresses geocoded inside the Croatia bbox** (lat 42.4–46.6,
  lon 13.4–19.5); all 7 hits are street-level and in the right town.
- 3/10 honest MISSes — each confirmed a genuine OSM gap/abbreviation, NOT a
  client defect (probed directly against /search):
  - "Eugen Kumičića 51, Slavonski Brod" — street not in OSM (0 results).
  - "P.Preradovića 35, Đakovo" — abbreviated street name; OSM has
    "Ulica Petra Preradovića" but the client's city-hint correctly refused
    the wrong-token match rather than guess.
  - "Bartola Kašića 70, Osijek" — OSM has this street only in Đakovo/Našice,
    not Osijek; city hint rejected the wrong-town match (~40 km away).
  These fall through to lane 3's town centroid, which is the designed path.

## Client + tests
- `crawler/store/geocoder_client.py` — `geocode(address, city=None) ->
  GeoResult | None`; never raises; service-down -> None; rejects candidates
  outside the Croatia bbox and (with `city`) wrong-town matches.
- `tests/test_geocoder_client.py` — 19 unit tests, all HTTP mocked with
  `httpx.MockTransport`; no live service required. All pass.