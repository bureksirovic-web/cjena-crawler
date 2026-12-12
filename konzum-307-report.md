# Lane report — konzum-307 (Konzum product photos from the existing facts cache)

Issue: bureksirovic-web/necesrazbojnice-crawler#307 (epic #306, source ticket #307).
Branch: `lane/konzum-307`, based on gh/main 5248c8f.
Owned files: `scripts/konzum_photos.py`, `tests/test_konzum_photos.py`, this report,
`evidence/konzum-307/*`. CHANGELOG.md untouched (excluded — contested); the merge entry
is recorded below.

## What was built

`scripts/konzum_photos.py` (new) implements the guide's five functions:

- `iter_cached_pages(cache_dir)` — yields `(url, html)` for every cached page with
  `status=200`, located via `konzum_facts.cache_paths()`. READS ONLY the on-disk facts
  cache; never fetches a product page or the sitemap.
- `collect_candidates(cache_dir, sku_map, staging_image_urls)` — one candidate per
  distinct valid EAN. Image-URL priority (binding decision): staging
  `product_info.image_url` → JSON-LD `image` → HTML `og:image`. EAN resolution reuses
  `konzum_facts.match_ean()` unchanged (valid page EAN wins over a conflicting sku;
  invalid GS1 checksums rejected via `ean_check_digit_ok()`); sku fallback uses the
  same chain_products query shape as `konzum_facts.load_sku_map()`. Duplicate EAN
  candidates collapse to one (highest image priority wins) → one stored original.
- `fetch_photos(store, candidates, force=False)` — ONE sequential `PhotoStore`,
  `force=False` default (binding decision). Robots refusal (`LocatorBlocked`) skips the
  host; corrupt images / fetch failures are reported, never counted.
- `measure_coverage(eligible_eans, stored_eans)` — denominator: distinct valid EANs
  with `chain_prices` rows across ≥2 distinct chains (schema per service/db/psql.sql
  products/chain_products/chain_prices); numerator: those with a STORED Konzum photo.
  Empty denominator → `(None, None)` → `"N/A"`.
- `main()` / `run()` — argparse CLI; writes photos under `/mnt/e/cjena/photos` (never
  the repo, never /tmp), staging upserts via the reused
  `scripts.photo_store_dryrun.write_staging_rows()` + `PHOTO_UPSERT_SQL`
  (`source="konzum"`), reuses `crawler/store/photo_store.py` PhotoStore/fetch and
  `PhotoRecord.cached` semantics. Staging DB only; never prod.

Degradation paths (warnings, not crashes): live DB unreachable → sku map falls back to
the fresh `sku_map_konzum.json` snapshot in the facts cache (same freshness rule as
`load_sku_map`); no snapshot → only page EANs can match; coverage denominator
unavailable → N/A.

## Test-first proof

`tests/test_konzum_photos.py::test_cached_konzum_photos_coverage_and_rerun` written
first and observed RED for the right reason:
`FileNotFoundError: .../scripts/konzum_photos.py` (module did not exist), then GREEN
after implementation. The fixture follows the guide's table exactly: four cached
HTML/meta pairs via `cache_paths()`, rows A/B/C/D (A: valid gtin13 4006381333931 +
JSON-LD image; B: no gtin13, sku "B" → 5012345678900 via SKU map, og:image only;
C: gtin13 4006381333932 — INVALID check digit — + JSON-LD image; D: valid 5901234123457,
no image), SKU map `{"B":"5012345678900"}`, mocked HTTP (httpx.MockTransport) with
runtime-generated JPEG bytes, eligible EANs = the three valid codes.

Asserted (all pass): `pages=4`, `with_image_url=3`, `downloaded=2`, `keyed=2`,
`coverage="2/3 (66.67%)"`; exactly two image GETs (`a.jpg`, `b.jpg`; `c.jpg` never
fetched — row C's EAN fails the check digit; row D has no image); two indexed rows
with `source="konzum"`. Rerun against unchanged storage: `downloaded=0`, zero
additional GETs (image AND total request counts unchanged), unchanged coverage,
idempotent staging upserts.

Note on row C: 4006381333932 is the guide's deliberately invalid-checksum EAN (the
valid sibling is ...931). Rejecting it is what makes downloaded=2 out of
with_image_url=3 pages — the fixture is self-consistent with the guide's expected
numbers.

Edge-case tests (all pass):
- `test_image_url_priority_staging_then_jsonld_then_og` — staging pointer wins, then
  JSON-LD, then og:image.
- `test_page_ean_wins_over_conflicting_sku_and_invalid_checksum_rejected` — valid page
  EAN beats conflicting sku; invalid checksums rejected (sku fallback only).
- `test_duplicate_ean_candidates_store_one_original` — two pages, same EAN → one
  candidate, one stored original, one GET.
- `test_robots_refusal_skips_host` — LocatorBlocked host: only robots.txt fetched, no
  image GET; other host still works.
- `test_corrupt_image_never_counts` — non-image bytes → no record, no file, reported.
- `test_empty_denominator_reports_na` — coverage "N/A", never a fabricated 0/0.
- `test_missing_staging_pointer_still_extracts_from_cached_html` — no staging row →
  cached HTML still yields the candidate.

Tests are fully offline/mocked: httpx.MockTransport, monkeypatched `asyncpg.connect`
(fake connection recording execute() calls), tmp_path cache and photo root
(`allow_tmp_root=True` opt-in for tests only). No photographs committed.

## Proving commands (all green in this worktree)

```
uv run --frozen pytest -q tests/test_konzum_photos.py tests/test_konzum_facts_178.py tests/test_photo_store.py
  -> 85 passed, 1 skipped, 1 warning in ~39s   (the 1 skip is a pre-existing DB-provision test)
uv run --frozen ruff check            -> All checks passed!
uv run --frozen ruff format --check scripts/konzum_photos.py tests/test_konzum_photos.py
  -> 2 files already formatted
```

Also green beyond the lane check: `uv run --frozen ty check scripts/konzum_photos.py
tests/test_konzum_photos.py` → All checks passed (CI runs ty).

## Live run (best effort)

First live attempt (2026-12-12): the read-only live DB was unreachable
(`sudo -n systemd-creds decrypt /etc/cjena/ro-db-password.cred` fails non-interactively
on this rig), so the run degraded by design: sku map empty → 0 candidates, coverage
N/A, exit 0. After adding the snapshot fallback (fresh `sku_map_konzum.json`, 3.29 days
old < 7-day window, 50326 entries), the cached facts inventory is: 924 cached pages,
922 with an image URL, 905 candidates (all matched via chain_sku — the cached pages
carry no page-level EAN), all image URLs on one host
(`d17zv3ray5yxvp.cloudfront.net`).

Second live run: COMPLETED successfully (exit 0). Results (evidence at
`evidence/konzum-307/live-run.log`):

```
cached pages: 924; with image_url: 922; candidates: 905
downloaded: 905; cached: 0; keyed: 905; failed: 0
coverage: N/A (live DB unreachable -> denominator unknown)
```

Verified on disk: 905 originals under `/mnt/e/cjena/photos/konzum/` and 905
`product_photo` rows with `source='konzum'` in the staging DB `cjena_facts_konzum`
(the pre-existing `off`=50 and `tommy`=153 rows are from other lanes and untouched).
Zero fetch failures; every candidate yielded a valid image. Coverage stays N/A because
the read-only live DB is unreachable (see Blockers); the mocked tests are the contract.

## Coverage measurement

Mocked contract: 2/3 (66.67%) — numerator 2 (stored Konzum photos for the eligible
EANs), denominator 3 (eligible EANs in the fixture). The fixture shortfall below 70%
is explained by row D: a valid eligible EAN whose cached page carries no image at all
(no JSON-LD image, no og:image) — no photo URL exists to fetch.

Live measurement: blocked on the read-only live DB (coverage denominator needs
`chain_prices` across ≥2 chains). The sku-map snapshot fallback lets the run store
photos and staging rows; the coverage fraction stays N/A until the live DB is
reachable. Shortfall explanation logic is implemented per EAN
(`no_image_on_page` / `fetch_failed` / `not_in_cache_or_unmatched`) and printed in the
run summary.

## CHANGELOG entry for the merge (one line; CHANGELOG.md is contested, so the merge
must add it under Unreleased)

```
- Konzum product photos from the existing facts cache (bureksirovic-web/necesrazbojnice-crawler#307, epic #306): new `scripts/konzum_photos.py` downloads chain product photos for tracked products using ONLY the product pages already cached by `scripts/konzum_facts.py` (never fetches a product page or the sitemap), resolving EANs with the facts crawler's own match rules (valid page EAN wins, invalid checksums rejected, sku fallback via chain_products) and storing via the shared `PhotoStore` helper (source `konzum`, robots-gated, ≤1 req/s, `force=False`, one original per EAN); image-URL priority staging `product_info.image_url` → JSON-LD → `og:image`; writes staging rows only (`write_staging_rows` + `PHOTO_UPSERT_SQL`, never prod); coverage = distinct valid Konzum EANs with `chain_prices` across ≥2 chains vs. stored Konzum photos, N/A on an empty denominator. Tests `tests/test_konzum_photos.py` (12, incl. 4 malformed-URL regression tests from the Luna FIX round) run fully offline/mocked. (Fixes bureksirovic-web/necesrazbojnice-crawler#307.)
```

## Deviations from the guide

1. The guide's proving command used `uv run --offline --frozen python -B -m pytest -q
   -p no:cacheprovider ...`; the lane brief's command (`uv run --frozen pytest -q ...`)
   was used instead (equivalent coverage; `-p no:cacheprovider` is a cache-dir detail).
2. Guide line numbers cite old commit 54d121d; all functions were located BY NAME on
   current main (5248c8f) as instructed. All cited symbols exist and were reused, not
   rewritten.
3. Added `load_sku_map_snapshot()` (snapshot-only read of the facts cache's
   `sku_map_konzum.json`, same freshness rule) so the live run degrades gracefully when
   the read-only live DB is unreachable. Not in the guide; no existing behavior changed.

## Blockers

- Read-only live DB unreachable from this rig (credential decrypt needs interactive
  sudo): coverage denominator cannot be measured live → N/A; sku map comes from the
  fresh cache snapshot. Recorded above; not a blocker for the mocked contract.

## Fix round (Luna VERDICT: FIX on head 0356624, PR #483)

Finding 1 (scripts/konzum_photos.py, `extract_og_image`): the old check
`value.startswith("http")` accepted malformed strings like `"httpx://nope"` or a
bare `"http"`, which became failed candidates instead of falling through to a
usable source.

Fix: new `is_valid_image_url()` parses with `urlsplit()` and accepts only scheme
`http`/`https` WITH a hostname. Applied at every image-URL entry point:
- `extract_og_image()` — validates each `og:image` candidate;
- `collect_candidates()` — a malformed JSON-LD `image` falls through to `og:image`;
  a malformed staging `product_info.image_url` falls through to the page image;
  `with_image_url` now counts pages with a USABLE page image;
- `fetch_photos()` — a directly-constructed malformed candidate is reported as
  `invalid_image_url` and never requested (no GET).

Regression tests added (4): `test_is_valid_image_url_rejects_malformed`,
`test_malformed_jsonld_image_falls_back_to_og_image`,
`test_malformed_staging_pointer_falls_back_to_page_image`,
`test_fetch_photos_skips_invalid_url_without_get`. Suite: 89 passed, 1 skipped
(pre-existing DB-provision skip); `ruff check`, `ruff format --check`, `ty check`
clean on the touched files.

## Red-first evidence + direct extract_og_image regression test (lane fix-483-og-scheme, 2026-12-12)

The urlsplit fix above was already committed at HEAD `c3489752` when this lane
started; what was missing was a direct regression test of `extract_og_image()`
for Luna's exact scenario and red-first evidence. Added:

- `tests/test_konzum_photos.py::test_extract_og_image_skips_malformed_and_returns_valid`
  — HTML whose FIRST `og:image` is `httpx://broken/x.jpg` and whose second is
  `https://ok/y.jpg`; asserts `extract_og_image` returns `https://ok/y.jpg`
  (plus bare-`http`/`ftp://` skip and all-malformed → None). No caller logic,
  `IMAGE_SOURCE_PRIORITY`, or other function changed; no new Croatian strings.

RED proof: with `scripts/konzum_photos.py` temporarily restored to its pre-fix
version (`git checkout HEAD~1 -- scripts/konzum_photos.py`, commit `03566243`,
`startswith("http")`), the new test FAILS with exactly the Luna symptom:
`AssertionError: assert 'httpx://broken/x.jpg' == 'https://ok/y.jpg'`
(`evidence/konzum-307/pr483-red-first.log`).

GREEN proof: fix restored; full offline suite `tests/test_konzum_photos.py`:
**13 passed** (8 original + 4 previous Luna regression tests + the new test;
`evidence/konzum-307/pr483-green-suite.log`). `ruff check` and
`ruff format --check` clean on both touched files.

Hook note: the pre-commit lane-owner hook refused a standalone report file
(`fix-483-og-scheme-report.md`, outside owned globs); per instruction it was
NOT bypassed — this section lives in the owned `konzum-307-report.md` instead.

## Staging-only image fix (lane fix-483-staging-img, 2026-12-12)

Luna finding on PR #483 at head `df21cffe` (verified real by code-path
evidence): in `collect_candidates()`, the staging `product_info.image_url`
lookup happened AFTER the `if not ean or not page_image or source is None:
continue` skip, so a cached page with a valid EAN but no JSON-LD image and
no `og:image` was dropped even when staging held a valid image for that
EAN — contradicting the docstring's binding priority "staging wins".

Fix (minimal diff in `scripts/konzum_photos.py`): the staging pointer is
now resolved BEFORE the page-image skip. New loop tail:

```python
if not ean:
    continue
staged = staging_image_urls.get(ean)
if staged and is_valid_image_url(str(staged)):
    image_url, image_source = staged, "staging"
elif page_image and source is not None:
    image_url, image_source = page_image, source
else:
    continue
```

Preserved exactly: staging > jsonld > og:image priority (staging still wins
when both exist); `with_image_url` still counts only pages with a USABLE
PAGE image URL (a staging-only page does NOT increment it — the increment
stays tied to `page_image`); EAN resolution (`match_ean`), duplicate-EAN
collapse (highest priority wins, ties keep first page in sorted order) and
all other behavior unchanged; no new Croatian strings.

Regression test added:
`tests/test_konzum_photos.py::test_staging_only_image_yields_candidate_without_page_image`
— a cached page (row D fixture: valid gtin13 EAN, no JSON-LD image, no
og:image) with `staging_image_urls={EAN_D: "https://staging.example/d-only.jpg"}`;
asserts one candidate with `image_source == "staging"`, the staging URL,
`match_method == "page_ean"`, and `with_image_url == 0`.

RED-first proof (test run against unfixed code at `df21cffe`): FAILED with
exactly Luna's symptom — zero candidates:
`AssertionError: assert [] == ['5901234123457']`
(`evidence/konzum-307/pr483-staging-only-red-first.log`).

GREEN proof (after the fix): full offline suite
`tests/test_konzum_photos.py`: **14 passed** (13 pre-existing + 1 new;
`evidence/konzum-307/pr483-staging-only-green-suite.log`).
`uv run ruff check` and `uv run ruff format --check` clean on both touched
files. Offline only: no DB, no network, no prod config touched.

## Fix round 2 (separate-lane review, S2 blocking, PR #483)

S2: `is_valid_image_url` accepted invalid-port URLs like
`http://host:notaport/x.jpg` — `urlsplit` parses the port LAZILY, so the
scheme+hostname check passed. `httpx.InvalidURL` is NOT a subclass of
`httpx.HTTPError`, so it escaped `LocatorHttp._fetch`'s except clause and
`fetch_photos`' `except (PhotoStoreError, LocatorError)`: one such cached URL
killed the entire run (exit 2) with zero staging rows, and every rerun
crashed deterministically on the same URL.

Fix (one line, as verified by the reviewer): `is_valid_image_url` now also
probes `parts.port` inside a `try/except ValueError` and returns False on
failure. The invalid-port URL is rejected by the validator, so the candidate
falls through to the next usable source (JSON-LD -> og:image, staging ->
page image) or is skipped cleanly; `fetch_photos` reports it as
`invalid_image_url` and never requests it.

Regression tests added:
- `test_is_valid_image_url_rejects_malformed` extended with
  `http://host:notaport/x.jpg` (rejected) and `http://host:8080/x.jpg`
  (accepted).
- `test_invalid_port_url_falls_through_and_is_never_fetched`: a cached page
  whose JSON-LD image has an invalid port falls through to og:image; a page
  whose only image source is invalid-port yields no candidate (no crash); a
  directly-constructed invalid-port candidate is reported
  `invalid_image_url` with zero image GETs (run survives).

GREEN proof: `tests/test_konzum_photos.py`: **15 passed**; full offline suite
`tests/test_konzum_photos.py tests/test_konzum_facts_178.py
tests/test_photo_store.py`: **92 passed, 1 skipped** (pre-existing
DB-provision skip). `uv run --frozen ruff check` and
`uv run --frozen ruff format --check` clean on both touched files. Offline
only: no DB, no network, no prod config touched.
