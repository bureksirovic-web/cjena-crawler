# Geocoder for issue #177 (lane 2) — self-hosted Nominatim on loopback

Issue: bureksirovic-web/cjena-crawler#177 — store map locations. 3,010 of
5,975 stores have no lat/lon. This lane stands up a **self-hosted geocoder on
the rig** and exposes `crawler/store/geocoder_client.py::geocode(address) ->
GeoResult | None` for the lane-3 backfill to call.

## Decision: Nominatim (not Photon, not a lighter alt)

### Prior art (P23b — mandatory lookup before building)

The local stack-radar has NO geocoder entry (verified: `grep -i
nominatim|photon|geocod|osm ~/agent-wiki/stack-radar.md` → none found). Prior
art was therefore gathered live via `gh` (GitHub API) on 2026-12-08. Queries
and top hits:

| # | Query (tool) | Top hits (stars / last activity / licence) |
|---|--------------|---------------------------------------------|
| 1 | `gh search repos "nominatim docker"` | **mediagis/nominatim-docker** — 1,577★, pushed 2026-10-26, CC0-1.0; merlinnot/nominatim-docker — 52★, 2020-05, MIT; peter-evans/nominatim-docker — 29★, 2021-03, MIT |
| 2 | `gh search repos "photon elasticsearch geocoder"` | none found (0 results) |
| 3 | `gh repo view komoot/photon` | **komoot/photon** — 3,247★, Apache-2.0, latest release 1.3.0 (2026-08-07), pushed 2026-12-07 |
| 4 | `gh search repos "photon geocoding"` | mostly client libs (flutter-photon 5★, photon-geocoding-rs 1★); no maintained self-host deploy |
| 5 | `gh search repos "nominatim croatia"` | none found |
| 6 | `gh api search/code q="nominatim croatia"` | Mattemn97/linkedin-map-4chrome, day50-dev/saseo, roma8ok/getmapstack (photon import script) — hobby repos, no Croatia-specific maintained setup |
| 7 | `gh api search/code q="photon geofabrik"` | osm-search/Nominatim docs, VentusTW/TruckMaps — references, not turnkey Croatia deploys |

**Adopt-before-build verdict (P23b):** adopt **mediagis/nominatim-docker**
(pre-built Docker Hub image `mediagis/nominatim:5.3` = Nominatim 5.3.3). It is
the maintained OSS option: 1,577★, last push 2026-10-26 (≤6 months), CC0-1.0
(OSI-equivalent, permissive), runs on Linux, loopback-only, sends no data out
(the PBF is pulled locally from Geofabrik; no telemetry). BUILD is not needed —
a named requirement (self-hosted Croatian geocoder) is met by this candidate.

### Why Nominatim over Photon (rig feasibility)

- **Photon needs Elasticsearch** (JVM, ~1–2 GB heap, plus `osmctl` import
  tooling) = two heavy services and more moving parts. **Nominatim needs only
  PostgreSQL + PostGIS** — a single container in the mediagis image. Lighter on
  this rig (which shares RAM/CPU with other services).
- The mediagis image does the whole import for us from a mounted PBF
  (`PBF_PATH`), persists the DB across restarts, and is actively maintained.
- Nominatim's `/search` JSON returns `addresstype` + `place_rank`, which map
  cleanly onto the contract's `geo_quality` vocabulary (exact/street/town).
  Photon's response is flatter and gives less quality signal.
- Croatia is a mid-size Geofabrik extract (~193 MB pbf); Nominatim imports it
  comfortably with the mediagis image.

### Why not a "lighter" alternative

Searched `lightweight geocoder openstreetmap`, `geocoder docker compose`,
`osm geocoder croatia` → no maintained, Croatia-ready, lighter candidate
surfaced. Nominatim-via-mediagis is the lightest *maintained* option that meets
the requirement.

## Hosted service

- **Image:** `mediagis/nominatim:5.3` (Nominatim 5.3.3), pulled from Docker Hub.
- **Data:** Geofabrik Croatia extract
  `https://download.geofabrik.de/europe/croatia/croatia-latest.osm.pbf`
  (193 MB), stored under `ops/geocoder/data/` (git-ignored).
- **Network:** loopback ONLY — `127.0.0.1:8220 -> 8080`. Host port 5432 is the
  host postgres (taken); the geocoder's postgres stays inside the container and
  is never published. Port 8220 was verified free with `ss -ltn` before use.
- **Persistence:** postgres data under `ops/geocoder/pgdata/` (git-ignored),
  mounted at `/var/lib/postgresql/16` (the parent dir, so initdb sees a clean
  `main/` subdir — a dot-file in the mount point itself makes initdb refuse).
- **Config:** `ops/geocoder/docker-compose.yml`; local-only DB password in
  `ops/geocoder/.env` (generated, not a real secret; service is loopback-only).

## Runbook — start / stop / import status

All commands run from `ops/geocoder/`.

```sh
# Start (first start runs the one-time Croatia import; ~20-40 min on this rig)
cd ops/geocoder
docker compose up -d

# Watch the import (container logs show import-progress lines)
docker logs -f cjena-geocoder-177

# The API is only up once the import finishes. Check readiness:
curl -s "http://127.0.0.1:8220/status" | head   # 200 = ready
# A real query:
curl -s "http://127.0.0.1:8220/search?q=Ilica%208%2C%20Zagreb&format=jsonv2&limit=1"

# Stop
docker compose down

# Stop and REMOVE the imported DB (forces a fresh re-import next start)
docker compose down && sudo rm -rf pgdata/main && mkdir -p pgdata/main && sudo chmod 755 pgdata pgdata/main
```

### Resuming an interrupted import

The mediagis image writes an `import-finished` marker inside the postgres data
dir only after a **complete** import. If the import is interrupted (time-box
hit, machine restart):

1. `docker compose down`
2. `sudo rm -rf pgdata/main && mkdir -p pgdata/main && sudo chmod 755 pgdata pgdata/main`
   (wipe the partial DB — a half-imported DB is not resumable in-place with
   this image; a fresh import is the safe resume)
3. `docker compose up -d` and watch `docker logs -f cjena-geocoder-177`.

The PBF itself is kept under `ops/geocoder/data/` and is **not** deleted
(`PBF_PATH` mode), so a re-import does not re-download the 193 MB extract.

### Refreshing the data later (optional)

`REPLICATION_URL` is set to the Geofabrik Croatia updates feed but
`UPDATE_MODE: none`, so no automatic replication runs. To refresh on demand:

```sh
docker exec cjena-geocoder-177 sudo -u nominatim \
  nominatim replication --project-dir /nominatim --once
```

## Client

`crawler/store/geocoder_client.py` exposes the contract entry point
`geocode(address) -> GeoResult | None`. `GeoResult` carries `lat`, `lon`, a
`quality` hint (`exact`/`street`/`town`, the contract's `geo_quality`
vocabulary) and the `display_name`. Base URL defaults to
`http://127.0.0.1:8220`, overridable via `GEOCODER_BASE_URL`. Every failure
mode (service down, timeout, HTTP error, malformed body, empty, or a result
outside the Croatia bbox lat 42.4–46.6 / lon 13.4–19.5) returns `None` — the
client never raises, so lane 3 can fall through to the town centroid.

Unit tests: `tests/test_geocoder_client.py` — all HTTP mocked with
`httpx.MockTransport`; no live service required.

## Hard rules honoured

- Staging/loopback only; never touches prod (cjena-web-prod/cjena-api-prod,
  8126/8130, /etc/cjena, ~/worktrees/cjena-hr/prod-*).
- Docker on loopback only (`127.0.0.1:8220`); host 5432 untouched.
- No invented Croatian prose; legal canon NN 132/2026 respected (geocoding is
  infra, no client-facing text).
- Owned files only (commit-hook globs): `crawler/store/geocoder_client.py`,
  `ops/geocoder/*`, `docs/geocoder-177.md`, `tests/test_geocoder*.py`,
  `evidence/geocoder-177/*`, `geocoder-177-report.md`.