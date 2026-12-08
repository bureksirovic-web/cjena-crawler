# geocoder-177-report.md — lane 2: self-hosted geocoder + client

**Issue:** bureksirovic-web/cjena-crawler#177 (store map locations).
**Lane:** 2 (geocoder). Branch `lane/geocoder-177`.
**Verdict: DONE** — import finished in ~5.6 min (time-box was ~40 min); client
+ unit tests green; live verification 7/10 real addresses inside the Croatia
bbox, all hits sane, 3 honest OSM-gap misses.

## What was built

1. **Self-hosted Nominatim 5.3.3** in docker on loopback
   (`127.0.0.1:8220`), importing the Geofabrik Croatia extract (193 MB PBF).
   - Image: `mediagis/nominatim:5.3` (mediagis/nominatim-docker, CC0-1.0).
   - Compose: `ops/geocoder/docker-compose.yml`; runbook: `docs/geocoder-177.md`.
   - Host port 5432 (host postgres) NOT published; geocoder postgres stays
     in-container. Port 8220 verified free with `ss -ltn` before use.
   - Data/persisted DB under `ops/geocoder/data/` and `ops/geocoder/pgdata/`
     (both git-ignored; the PBF and postgres cluster are runtime data).
2. **Client** `crawler/store/geocoder_client.py`:
   `geocode(address, city=None) -> GeoResult | None`. `GeoResult` carries
   `lat`, `lon`, a `quality` hint (`exact`/`street`/`town` = the contract's
   `geo_quality` vocabulary) and `display_name`. Never raises; service-down ->
   `None`; rejects candidates outside the Croatia bbox (lat 42.4–46.6,
   lon 13.4–19.5) and, when `city` is given, wrong-town matches.
3. **Unit tests** `tests/test_geocoder_client.py`: 19 tests, all HTTP mocked
   with `httpx.MockTransport` (no live service needed). All pass.
4. **Live verification** `evidence/geocoder-177/verify_live.py` +
   `verification.json`/`verification.md`/`service-evidence.md`.

## Decision: Nominatim, not Photon (P23b prior art)

Prior-art lookup (queries + top hits) is in `docs/geocoder-177.md`. Summary:
- **Adopted:** mediagis/nominatim-docker — 1,577★, last push 2026-10-26,
  CC0-1.0, pre-built Docker Hub image, maintained OSS. Meets the requirement;
  no BUILD needed.
- **Rejected Photon** (komoot/photon, 3,247★, Apache-2.0): needs
  Elasticsearch (JVM, heavy) = two services + more moving parts. Nominatim
  needs only PostgreSQL+PostGIS = one container. Lighter on this shared rig.
- Nominatim's `/search` returns `addresstype`+`place_rank`, which map cleanly
  onto the contract's `geo_quality` vocabulary.
- No maintained Croatia-specific lighter alternative surfaced (searches for
  "nominatim croatia", "lightweight geocoder openstreetmap", "geocoder docker
  compose" → none found).

## Verification (STEP 4)

10 real store addresses read from cjena_ro (staging DB, read-only; chains
4/5/6, `stores.lat IS NULL`). Queried as `"<address>, <city>"` with the city
column also passed as a safety-net hint.

**7/10 geocoded inside the Croatia bbox**, all street-level, all in the right
town. The 3 MISSes are genuine OSM gaps/abbreviations (probed directly against
/search to confirm they are NOT client defects):
- "Eugen Kumičića 51, Slavonski Brod" — street absent from OSM (0 results).
- "P.Preradovića 35, Đakovo" — abbreviated street; OSM has "Ulica Petra
  Preradovića" but the city-hint correctly refused the wrong-token match.
- "Bartola Kašića 70, Osijek" — OSM has this street only in Đakovo/Našice, not
  Osijek; the city hint rejected the wrong-town match (~40 km away) rather
  than return a false positive.

These fall through to lane 3's town centroid — the designed path. The client
prefers an honest `None` over a wrong-town coordinate, which is what the
contract's `geo_quality`/town-fallback design intends.

## Checks run (all green)

- `uv run --frozen ruff check` — All checks passed (repo-wide).
- `uv run --frozen ruff format --check` — 263 files already formatted.
- `uv run --frozen ty check` (my files) — All checks passed.
- `gitleaks protect --staged` — no leaks found (the loopback `.env` password
  is git-ignored by the repo root `.gitignore`, so it is never committed).
- `pytest tests/test_geocoder_client.py` — 19 passed.
- Full `pytest -q -o addopts=` — **1716 passed, 6 skipped, 2 failed** (47 min,
  rig load ~30). The 2 failures are PRE-EXISTING, NOT caused by this lane:
  - `tests/test_search_trgm.py::test_live_issue_queries_within_statement_timeout`
    — live-DB timing test hit the staging DB with the 2000 ms
    statement_timeout and was cancelled under rig load
    (`asyncpg QueryCanceledError: canceling statement due to statement timeout`).
  - `tests/test_v2_nobrand_785.py::test_town_priced_placeholder_does_not_outrank_unpriced_flour`
    — deterministic data drift (same result on repeat runs): live product
    `3850334173508` (empty name) now outranks the flour fixture in
    `q=brahno&town=virovitica` (`AssertionError: expected the flour row first`).
    Not load-induced; being filed as a separate issue by the lead.
  - Proof of pre-existence: both fail identically on the pristine base commit
    `5d87965` with ALL my geocoder files removed (re-ran them on a clean base
    tree — same 2 failures), so they are independent of this lane. They pass
    in CI against a fresh scratch DB; they fail locally against the live
    staging DB (load / data drift), not against geocoder code.
  - Note: lane-done's gate (`ruff check && pytest -q -o addopts=`) was also
    killed mid-run twice by a cross-lane `pkill -f "pytest -q -o addopts="`
    (locator177 lane, journalctl 23:03/23:06/23:08/23:11) — the pattern
    matches this gate command. Per lead approval, the PR was opened manually
    (push + gh pr create) instead of via lane-done; PR #193, label
    needs-frontier, not merged.

## Hard rules honoured

- Staging/loopback only; never touched prod (cjena-web-prod/cjena-api-prod,
  8126/8130, /etc/cjena, ~/worktrees/cjena-hr/prod-*). DB reads were read-only
  cjena_ro.
- Docker on loopback only (`127.0.0.1:8220`); host 5432 untouched.
- No invented Croatian prose; legal canon NN 132/2026 respected.
- Owned files only (commit-hook globs enforced; a refusal would be reported,
  not worked around). None occurred.

## Blockers / notes for the operator

- None blocking. The service is left RUNNING so lane 3 can call it. To stop:
  `cd ops/geocoder && docker compose down`. To restart: `docker compose up -d`
  (the imported DB persists; no re-import needed).
- The geocoder is a single container on a shared rig; if the rig reboots,
  `docker compose up -d` brings it back (restart: unless-stopped).