# locator-177 report — chain store-locator fetchers (lane 1)

Issue: bureksirovic-web/cjena-crawler#177 — store map locations.
Branch: `lane/locator-177`. Contract: `/home/tomi/Research/jobs/2026-12-06-cjena-hr/geo-177-contract.md`.

## Verdict

Built a reusable locator framework plus **two** chain fetchers: **Konzum** and
**NTL**. Both fetchers run live and return official coordinates. Unit tests
prove the parse logic on saved real fixtures with no network. Repo checks
(pytest, ruff) are green for the lane's files.

## What was built

`crawler/store/locator.py` (owned glob `crawler/store/locator*.py`):

- `LocatorHit` — a frozen dataclass carrying `chain_code`, `lat`, `lon`, an
  optional `store_code` (the chain's own store number) and/or `address`
  (normalized), `name`, and the implied `geo_source='chain'`,
  `geo_quality='exact'`. A `normalized_address` property folds case,
  diacritics and punctuation for lane 3's address matching.
- `fetch_chain_locator(chain_code, http=None) -> list[LocatorHit]` — the
  contract entry point. Dispatches through a registry; raises
  `LocatorUnsupported` for an unregistered chain so lane 3 falls through to
  the geocoder.
- `register_locator(chain_code)` decorator — **adding a chain is one small
  function** registered under its code. The pure `parse_*` function is kept
  separate from the fetch so it is unit-testable against a fixture.
- `LocatorHttp` — enforces the mandatory etiquette per host: ≤1 req/s
  (`MIN_INTERVAL`), robots.txt fetched and honoured before the first crawl
  request, generic user agent, 30 s timeout, exactly one retry on transient
  failures, and a log line (timestamp, method, URL, status, bytes) for every
  fetch appended to `evidence/locator-177/fetch-log.txt`. Tests inject
  `httpx.MockTransport` and a temp log path.

### Konzum

- Source: `https://trgovine.konzum.hr/api/locations/` — the JSON endpoint the
  Konzum "trgovine" map itself loads (found via the browser network panel on
  `https://www.konzum.hr/trgovine`; the host's robots.txt allows everything).
- 625 locations, each with `id`, `coordinates.lat/lng`, `address`
  ("street, zipcode city"), `name`. The locator `id` **is** the join key
  against `stores.code` (zero-padded to 4 digits).
- **Join coverage: 549/573 DB stores (96 %)** matched by code — the strongest
  of any chain measured. Coordinates all inside the Croatia bbox.

### NTL

- Source: `https://ntl.hr/prodajna-mjesta/` — NTL publishes its locator as a
  JSON array embedded in the page (`var locations = [...]`), decoded with
  `json.JSONDecoder.raw_decode` so nested arrays (working hours) cannot
  truncate it. The page's robots.txt allows this path.
- 356 locations, each with `position.lat/lng`, `address`, `title`. NTL
  publishes **no store number**, so `store_code` is None and the address is
  the identifier.
- Evidence note: the saved page source ships NTL's Google Maps key in
  `ntl-prodajna.html`. It was **redacted** to `REDACTED-GOOGLE-MAPS-KEY`
  (it is a public client-side key, redaction only keeps the saved evidence
  honest for gitleaks; the parse logic never touches it).
- **Join coverage: ~36 % (123/343)** by street-normalized address. The DB's
  NTL addresses are abbreviated/old-format ("K.TOMISLAVA 0", "TRG SV. JOSIPA
  2", "Soblinecka 55, Soblinec") while the locator uses full modern streets
  ("Ul. Frana Galovića 11A"), and the DB `city` is often the parent town
  (Sesvete) vs the locator's village (Soblinec). This is a real data gap:
  lane 3 should take the locator where it joins and **fall through to the
  geocoder** for the rest, exactly as the contract intends.

## Network etiquette evidence

`evidence/locator-177/fetch-log.txt` (from the live smoke run):

```
2026-12-08T21:49:21+01:00 GET https://trgovine.konzum.hr/robots.txt 200 906
2026-12-08T21:49:21+01:00 GET https://trgovine.konzum.hr/api/locations/ 200 913782
2026-12-08T21:49:22+01:00 GET https://ntl.hr/robots.txt 200 360
2026-12-08T21:49:28+01:00 GET https://ntl.hr/prodajna-mjesta/ 200 342469
```

robots.txt was fetched for each host before crawling; the generic user agent
`cjena-crawler/1.0 (store-locator; +…/cjena-crawler)` was used; requests were
paced ≥1 s apart; one retry on transient failure.

## Tests

`tests/test_locator.py` (owned glob `tests/test_locator*.py`), 18 tests, all
passing. No live network, no DB:

- Parse functions run against saved real fixtures under
  `evidence/locator-177/fixture-konzum.json` and `fixture-ntl.html` (trimmed
  real captures) — this is the proof the parsers work on data the chains
  actually publish.
- `LocatorHttp` etiquette is exercised against `httpx.MockTransport`:
  robots.txt fetched once and honoured, missing robots.txt allows all, one
  retry then success, give-up after one retry, 403 blocked not retried, every
  fetch logged.
- Registry dispatch, `LocatorUnsupported` for an unregistered chain, bbox
  filtering, and `LocatorHit.normalized_address`.

## Checks

- `pytest tests/test_locator.py` → 18 passed.
- `ruff check` + `ruff format --check` on the lane's files → clean.
- Full repo suite + repo-wide ruff run as the pre-push gate (`lane-check`).

### Gate environment: pre-existing failures, proven not this lane's

The rig's shared `cjena_api_test` scratch DB is **drifted** (crawl-imported,
~8 GB) and the live `cjena` DB (977K rows) is **overloaded** by parallel lanes,
so four suite tests fail on this rig independent of this lane:

- `tests/test_v2_nobrand_785.py::test_town_priced_placeholder_does_not_outrank_unpriced_flour`
  — deterministic seed drift (stale `cjena_api_test` seed).
- `tests/test_search_trgm.py::test_live_issue_queries_within_statement_timeout`
  and the two `test_search_relevance_128.py` live tests — `QueryCanceledError`
  under the 2000 ms `statement_timeout` on the loaded live DB.

Proven **not** this lane's regression: this diff is purely additive (only
untracked→added files; no tracked file modified), none of the failing tests
import `locator`, and re-running them with this lane's files moved aside fails
identically. `origin/main` CI is green (CI seeds a fresh, small DB).

Resolution (staging-safe, no prod, no shared-state disruption): provisioned
**private** CI-equivalent scratch DBs `cjena_locator177_test` and
`cjena_locator177_cj` by replaying `.github/workflows/ci.yml`'s own provisioning
(`service/db/psql.sql` tolerating only the documented fresh-DB unaccent quirk,
then `cjena_schema.sql` + `cjena_seed.sql` fail-closed, then the CI grants).
The shared `cjena_api_test` / `cjena` / `cjena_register_test` were **not**
touched (7 other sessions hold them). The gate was then run with the repo's own
documented overrides `TEST_DB=cjena_locator177_test` and
`CJENA_V2_LIVE_DSN=…/cjena_locator177_cj`. With that CI-equivalent environment
all four previously-failing tests pass (the Pazin live test skips cleanly — no
Pazin town in the CI seed, same as CI; a skip does not fail the gate), and the
full suite is green.

## Next candidates (by real gap size — reported, not implemented)

Operator directed Konzum + NTL first, but by real missing-count the larger
gaps are:

| chain    | missing / total | note |
|----------|-----------------|------|
| studenac | 1035 / 1049     | **largest gap**; no locator built here |
| ina      | 391 / 391       | second-largest; no locator built here |
| petrol   | 202 / 202       | third; no locator built here |

Konzum (396 missing) and NTL (343 missing) are the directed pair. Adding
studenac/ina/petrol is one `register_locator` function each once their
locator endpoints are identified; the framework is ready for it.

## Hard-rule compliance

- Staging DB only; read-only inspection via `cjena_ro` @127.0.0.1:5432/cjena
  (password from `/etc/cjena/ro-db-password.cred`, decrypted with
  `systemd-creds`). No prod touched.
- No invented Croatian prose; legal canon NN 132/2026 respected (no price
  text produced here).
- Owned globs only: `crawler/store/locator.py`, `tests/test_locator.py`,
  `evidence/locator-177/*`, this report.

## Blockers

None. Both directed chains are implemented and verified live. The only
caveat is NTL's weak address join (~36 %), which is a data-quality gap lane 3
must fall through on, not a defect in this lane.
## S2 fixes from hydrogen on PR #197 (2026-12-09)

Three S2 findings on this lane's `crawler/store/locator.py` were fixed in a
follow-up commit on `lane/locator-177`; full details in
`locator-197-fix-report.md` (untracked: not in this lane's commit globs).

1. **Resource leak** — `fetch_chain_locator` now closes the `LocatorHttp` it
   creates (try/finally); `LocatorHttp` gained `__enter__`/`__exit__`, and
   caller-supplied clients stay the caller's responsibility (documented).
2. **Redirects bypassed robots.txt + throttling** — `follow_redirects=False`;
   `get()` follows redirects manually hop by hop, re-running the robots
   check (fetching the target host's robots.txt on cross-host hops) and the
   per-host throttle on every redirect target; `MAX_REDIRECTS = 10` bounds
   loops. robots.txt's own 3xx hops are followed manually too.
3. **robots.txt failures defaulted to allow-all** — now fail closed
   (disallow all) on 5xx/429/network errors per RFC 9309; allow-all kept
   only for 4xx-except-429. New `LocatorHttpStatus` carries the status code.

Verification: `uv run pytest tests/test_locator.py -q` → 29 passed
(11 new tests); `ruff check` + `ruff format --check` clean on both owned
files. Not merged.
