# photo-chains-310 report — chain product-photo crawl (issue #310)

Lane: `lane/photo-chains-310`, base `6b85d38` (= gh/main). Worktree:
`/home/tomi/worktrees/necesrazbojnice-crawler/photo-chains-310`.

## What changed

1. **`crawler/store/locator.py`** — `LocatorHttp` gains an **opt-in**
   `strict_403=False` parameter and run-level blocked-host tracking
   (`blocked_hosts` property, `_mark_host_blocked`). Strict mode:
   - robots.txt 403 fails closed (disallow all) instead of allow-all;
   - robots 403 AND content 403 mark the host blocked; every later
     `get()` to that host is refused from run-level memory without a
     network request.
   Default behaviour is byte-for-byte the old semantics: robots 403
   allows all, content 403 raises `LocatorBlocked` per request without
   host memory. `tests/test_locator.py` (incl. the line-405
   `test_robots_403_allows_all` compatibility test) passes unmodified.

2. **`scripts/photo_store_chains.py`** (new) — `load_sku_map` (chain-scoped
   SQL join `chain_products`→`chains`→`products`; string keys/values, so
   leading zeros survive; null product links drop via INNER JOIN; invalid
   EANs filtered), `iter_product_urls` (robots-checked sitemap fetch with
   one level of sitemap-index expansion, deduped), `parse_zoocity_product`
   (JSON-LD `Product` `sku`/`image`; never raises on malformed metadata;
   relative images resolved against the page URL), `run_zoocity` (counts
   `stored`/`cached`/`unmatched`/`blocked`/`failed`; skips missing SKU,
   null link, invalid EAN, missing image), `write_staging_rows` reuse from
   `photo_store_dryrun`, and `main` (shared strict `LocatorHttp` with
   `PhotoStore.fetch` per the binding decision; `--sku-map-file`,
   `--dry-db`, `--root` guard via `validate_photo_root`, `--allow-tmp-root`
   test-only opt-in; unsupported chains exit 2 with a message).

3. **`tests/test_photo_store_chains.py`** (new, test-first) — the guide's
   exact failing test plus the reviewer edge cases: leading zeros,
   chain-scoped lookup, null link / invalid EAN skips, robots-403 and
   content-403 host blocking (strict), default-mode compatibility,
   redirect-to-disallowed-path block, CDN independent robots check,
   repeat-run cached counting, missing image / malformed JSON-LD skips,
   `main()` wiring (dry-db, root guard, unknown chain).

## Test-run counts (mocked end-to-end run, guide fixture)

`test_zoocity_stores_matched_sku_and_never_requests_disallowed_path`:
**stored=1, cached=0, unmatched=0, blocked=1, failed=0**; zero
`/private/b` requests; original + thumbnail present; one staging record
with EAN `3858881320017`, `source='zoocity'`,
`licence='proprietary (chain website; display only)'`.

Proving command (this worktree):
`uv run --frozen pytest -q tests/test_photo_store_chains.py tests/test_locator.py tests/test_photo_store.py`
→ **114 passed, 1 skipped** (the skip is the pre-existing
`test_photo_store.py:428` "no local postgres reachable" gate, identical to
the baseline before this lane). `uv run --frozen ruff check` → All checks
passed. Wider suite `tests/test_photo_store*.py tests/test_locator*.py`
→ 125 passed, 1 skipped.

## Commits

- `8e0fb59` test(#310): failing spec for chain photo crawl (16 failed for
  the right reasons first: missing module + missing `strict_403` kwarg)
- `377b755` feat(#310): chain photo crawl runner + strict LocatorHttp 403 mode
- `style(#310): ruff format + trailing newline (CI)` — CI build failed
  on `uv run ruff format --check --diff` (crawler ci.yml:123); the lane ran
  `ruff check` but not `ruff format`. Formatting-only change to the three
  owned files (line joins + trailing newline in
  tests/test_photo_store_chains.py); no logic touched. After the fix:
  pytest 114 passed, 1 skipped; `ruff check` clean; `ruff format --check`
  clean (429 files already formatted).
- `fix(#310): count sitemap block; reject non-positive limit (Luna)` —
  Luna BLOCK verdict on PR #473 (head 4c5038b), two findings, both fixed
  in scripts/photo_store_chains.py only (locator.py untouched):
  (1) a robots-blocked sitemap host is now counted `blocked` and the run
  ends cleanly (block printed on stderr), instead of propagating as rc=1
  "failed" with blocked=0; (2) a non-positive `limit` returns an empty
  result WITHOUT any network request. New tests:
  test_strict_sitemap_host_robots_403_counts_blocked,
  test_main_sitemap_host_robots_403_exits_cleanly,
  test_zero_limit_skips_sitemap_fetch. After the fix: pytest 117 passed,
  1 skipped; `ruff check` clean; `ruff format --check` clean.

Not pushed (per brief).

## CHANGELOG entry the merge will need

This lane's pre-commit hook REFUSED `CHANGELOG.md` (outside the lane's
owned globs — reported, not bypassed); the entry text is recorded here
for the lane that owns CHANGELOG.md (the original feature entry above
plus the live-inline fix of the addendum below, as one entry):

```
- feat(#310): chain product-photo runner for zoocity (PR #473) — robots-checked sitemap crawl + strict LocatorHttp; stores matched photos keyed by the chain's own EAN via the shared PhotoStore (original + 320 px thumbnail, resumable, staging rows); read-only chain-scoped SKU→EAN map (string keys, leading zeros survive). parse_zoocity_product extracts sku+image from JSON-LD Product blocks and — after a live probe on 2026-12-12 showed real zoocity.hr product pages publish NO application/ld+json block (Luna finding, PR #473) — also from the live inline shape (x-magento-init/dataLayer item_id/sku JSON, og:image meta; malformed inline JSON skipped fail-soft), so the runner is no longer a no-op against live. Red-first proven on 66d3c935: 2 new tests failed 'assert None == FTN980' before the fix, 22 passed after; ruff/ty clean. sku+image are paired only within the SAME JSON-LD Product object (Luna finding 2, PR #473), so a split-object page can never store a foreign photo under a matched EAN. SSRF guard (Luna FIX, PR #473): sitemap entries, product URLs and image URLs must be https on globally-routable hosts and every redirect hop is validated before it is fetched (rejected URLs are skipped + logged, never requested). Inline fallback (Luna FIX round 4, PR #473): the inline shape pairs only when the page carries exactly one product identity AND exactly one page-level image, verified against the JSON-LD identity when present; ambiguous pages are skipped (counted, nothing stored) instead of risking a wrong-product photo. SSRF guard round 5 (Luna VERDICT FIX, PR #473): plain hostnames are resolved (socket.getaddrinfo) and rejected when ALL resolved addresses are non-global — a DNS failure rejects fail-closed; malformed sitemap locs (urlsplit ValueError) are skipped + logged + counted (ChainRunResult.malformed) instead of crashing the run. Residual gap: DNS rebinding between guard and connect (documented).
```

## Deviations / surprises

- **Live markup differs from the guide's JSON-LD fixture.** Live probe
  2026-12-12 (robots.txt 200, sitemap.xml is an index over
  sitemap-1-1/1-2.xml, product pages 200): real zoocity product pages
  carry **no** `<script type="application/ld+json">` Product block. The
  sku appears as inline page JSON (`"sku":"FTN1586"`) and images live
  under `/media/catalog/product/cache/.../*.webp`. The runner parses
  JSON-LD exactly as the guide's binding fixture specifies (that is the
  contract the tests pin); extending extraction to the live inline-JSON
  shape is a follow-up, recorded in `/mnt/e/cjena/photos/SOURCES.md`.
  Not a blocker: the mocked contract is green and the etiquette layer is
  live-verified.
- `ChainRunResult` is a mutable dataclass (counters incremented during a
  run), unlike the frozen records in photo_store.
- `main()` exposes `--allow-tmp-root` (test-only opt-in mirroring
  `PhotoStore.allow_tmp_root`) so the suite can exercise the CLI under
  `tmp_path`; production callers keep the default (outside repo, outside
  /tmp).
- The guide's proving command used `python -B -m pytest`; this repo has no
  system pytest, so the brief's `uv run --frozen pytest` form was used.
- **S3 nit (a), now FIXED by the Luna fix commit above:** a sitemap-host
  robots-403 used to surface as rc=1 "sitemap fetch failed" rather than a
  counted `blocked` (honest fail-closed, but the count landed in
  `failed`); run_zoocity now counts it as `blocked` and exits cleanly.
- **S3 nit (b), recorded, no code change:** the shared LocatorHttp logs to
  `evidence/photo-chains-310/fetch-log.txt`, consistent with locator's own
  default (`evidence/locator-177`).

## Exclusions recorded (binding decision 2)

- **dm**: probe-only through robots-permitted public access; no
  undocumented endpoints. Inventory: 12849 product urls but sample page
  has no image and no EAN → no deterministic match today.
- **Spar / Kaufland**: skipped — no deterministic SKU matching (inventory:
  EAN on page "no" for both).
- Remaining ticket chains (konzum #307, tommy #308, lidl, studenac, boso,
  pevex) are out of #310 scope; statuses recorded in SOURCES.md.
- `/mnt/e/cjena/photos/SOURCES.md` written (path exists; outside git).

## Blockers

None.
---

# Fix-lane addendum (2026-12-12): live inline extraction (Luna finding, PR #473)

Lane: `fix-473-live-extract`, base `66d3c935` (= gh/lane/photo-chains-310,
clean, main-synced). Scope: `scripts/photo_store_chains.py` only (plus the
test, evidence, this report and CHANGELOG). `load_sku_map`, the robots/
etiquette layer, `PhotoStore.fetch` and the counters are UNCHANGED.

## The bug (VERIFIED REAL by this lane's own live probe)

`parse_zoocity_product` extracted `sku` + `image` ONLY from
`<script type="application/ld+json">` Product blocks. A fresh polite
capture of a real zoocity.hr product page (2026-12-12, UA
`cjena-research/1.0`, robots.txt honored, >=2 s between requests)
confirms: `grep -c 'application/ld+json'` = **0**. Product images are
real URLs under `/media/catalog/product/cache/<hash>/...` (`.webp`/`.jpg`/
`.png`); the sku appears ONLY as inline page JSON:

- `"sku":"FTN980"` inside two `<script type="text/x-magento-init">`
  store-availability objects (flat objects);
- `"item_id":"FTN980"` inside the dataLayer `view_item` event (ItemList
  style: `item_id`, `item_name`, `price`, `currency`, `item_brand`) —
  that script block carries NO type attribute (plain JS, not JSON);
- the product image in `<meta property="og:image" content="...">`
  (absolute URL, main product photo `ftn980.webp`).

So the runner skipped every live product → `unmatched` for all → zero
photos stored: the feature was a no-op against live.

## Capture + fixture (requirement 1)

Capture log: `evidence/photo-chains-310/live-capture-log.txt` (5 polite
fetches: robots.txt → sitemap.xml → sitemap-1-1.xml → a category page →
the product page; all HTTP 200).

- Capture URL:
  `https://www.zoocity.hr/select-gold-sensitive-senior-xs-patka-i-krumpir-1-kg.html`
  (HTTP 200, 218078 bytes, 2026-12-12).
- Trimmed fixture (test input):
  `evidence/photo-chains-310/zoocity-product-FTN980-live.html` — 3911
  bytes, verbatim regions only: the og:image meta tag + the 2
  x-magento-init sku blocks + the dataLayer script block.
- The pre-existing untracked `evidence/photo-chains-310/live-product-page.html`
  (225 KB, Royal Canin page from an earlier probe) was left untouched and
  NOT committed (untrimmed, superseded by this lane's fixture).

## The fix

`parse_zoocity_product` now extracts in this order:

1. JSON-LD `Product` blocks — unchanged, still first (the guide's binding
   fixture is the contract; existing tests pin it).
2. Inline sku (`_inline_sku`): structured scan of
   `text/x-magento-init` blocks (json.loads, fail-soft on ValueError)
   looking for `item_id`/`sku` keys at any nesting depth
   (`_iter_field_values`), then a regex fallback over ALL script blocks
   for `"item_id"` / `"sku"` string fields — needed because the dataLayer
   block is JavaScript, not pure JSON.
3. Inline image (`_inline_image`): `og:image` meta content first, then a
   `<img alt="main product photo">` src fallback.

Relative image URLs resolve against `base_url` with the same final
`urljoin` as the JSON-LD path. Malformed inline JSON never raises (skip
and keep scanning, same fail-soft style). No new Croatian strings.

## Red-first proof (requirement 2)

- RED on base 66d3c935 (unfixed code):
  `uv run pytest tests/test_photo_store_chains.py -q -k "live_fixture or malformed_inline"`
  → **2 failed** — `AssertionError: assert None == 'FTN980'` for BOTH the
  live-fixture test and the malformed-inline test (sku/image came back
  None). Evidence: `evidence/photo-chains-310/red-first.txt`.
- GREEN after the fix:
  `uv run pytest tests/test_photo_store_chains.py -q` → **22 passed**
  (20 existing + 2 new). Evidence:
  `evidence/photo-chains-310/green-after-fix.txt`.

New tests: `test_live_fixture_extracts_sku_and_image` (feeds the captured
live fixture; asserts sku == `FTN980` and the resolved og:image URL) and
`test_malformed_inline_json_skips_and_keeps_scanning` (fail-soft pin: a
broken x-magento-init block is skipped, a valid later block still yields
the sku).

## Checks (requirements 3–4)

- `uv run pytest tests/test_photo_store_chains.py -q` → 22 passed.
- Related suites (no regressions): `uv run pytest tests/test_locator.py
  tests/test_photo_store.py -q` → 97 passed, 1 skipped (the pre-existing
  "no local postgres reachable" gate).
- `uv run ruff check scripts/photo_store_chains.py tests/test_photo_store_chains.py`
  → All checks passed.
- `uv run ruff format --check` → both files formatted (one join applied
  by `ruff format` before committing).
- `uv run ty check scripts/photo_store_chains.py` → All checks passed.

## CHANGELOG refusal (reported, not bypassed)

The pre-commit hook refused `CHANGELOG.md` on the first commit attempt:
it is outside this lane's owned globs (`lane-owners`:
`crawler/store/locator.py`, `scripts/photo_store_chains.py`,
`tests/test_photo_store_chains.py`, `photo-chains-310-report.md`,
`evidence/photo-chains-310/*`). Per the brief the file was unstaged and
reverted; the entry text is recorded in the "CHANGELOG entry the merge
will need" section above for a lane that owns CHANGELOG.md.

## Blockers

None.

---

# Gitleaks history-leak fix (2026-12-12, PR #473 CI gitleaks RED)

## The leak (verified by CI-exact reproduction)

CI gitleaks (full-history scan, `fetch-depth: 0`) was RED on head
`21693e4`. Root cause: commit `584e9c9` added
`evidence/photo-chains-310/zoocity-product-FTN980-live.html` containing
the site's **public** Google Maps `mapApiKey` verbatim (a client-side key
that ships in every visitor's browser — not a rotation-grade credential,
but a real key-shaped string). Commit `21693e4` redacted it at HEAD, but
the CI scan walks the FULL git history, so the old commit still tripped:

```
584e9c9bc169a0b7c2d65ae692083e89aee64d7b:evidence/photo-chains-310/zoocity-product-FTN980-live.html:gcp-api-key:10
584e9c9bc169a0b7c2d65ae692083e89aee64d7b:evidence/photo-chains-310/zoocity-product-FTN980-live.html:gcp-api-key:16
```

Reproduced locally on the old head with the CI-pinned gitleaks 8.30.1
(`/tmp/gitleaks-8301`), CI prune, and the repo ignore file: **rc=1,
exactly the 2 findings above** (602 commits scanned).

## The fix (squash-redact: the key never enters history)

Rather than pinning the finding in `.github/workflows/gitleaksignore` (the
fixture only needs to pin the parser contract — sku/image extraction — not
the key), the branch history was rewritten so the key appears in NO commit:

- The branch had exactly 2 commits on top of merge commit `66d3c93`
  (`21693e44`, `584e9c9b`). `git reset --soft 66d3c93` (the HEAD tree
  already carried the redacted fixture), then a single `git commit`:
  `fix(#310): extract sku/image from live inline shape (Luna); redact
  public mapApiKey in live fixture`. The resulting ONE commit's diff adds
  the already-redacted fixture (`REDACTED-public-google-maps-key`); the
  key never enters any commit on the branch.
- The old commits `584e9c9`/`21693e4` are now unreachable from the branch
  (force-push updated PR #473 in place; no new PR). Local byproduct refs
  pointing at the old head (`refs/heads/ci-gitleaks-scan`, stale
  `refs/remotes/gh/lane/photo-chains-310`) were removed/updated so no ref
  in the fork holds the leaky commit.
- The untracked `evidence/photo-chains-310/live-product-page.html` (225 KB
  Royal Canin capture, pre-existing) contained 2 key-shaped strings
  (lines 1437, 1529); redacted in place to `REDACTED-public-google-maps-key`
  (valid HTML/JSON kept). It stays UNTRACKED — `evidence/` is always
  allowed; this report references it as pre-existing untracked evidence.

## Verification (CI-exact, 0 findings)

Replicated the ci.yml gitleaks job exactly (CI-pinned `/tmp/gitleaks-8301`
= 8.30.1, NOT `/usr/bin/gitleaks`): clone the repo, check out the
rewritten head, apply the CI prune (`git update-ref
refs/heads/ci-gitleaks-scan HEAD`; delete every ref under
`refs/heads refs/remotes refs/tags` that is not an ancestor of HEAD), then
`gitleaks git . --no-banner --redact -i .github/workflows/gitleaksignore
--report-format json` → **rc=0, "no leaks found", 0 findings** (601
commits scanned). Re-verified after the force-push against the branch as
pushed on GitHub (fetch `lane/photo-chains-310`, checkout FETCH_HEAD,
same prune + scan) → again 0 findings. The report prose above names only
fingerprints, never the key value, so it adds no finding of its own.

## Checks after the rewrite

- `uv run --frozen pytest -q tests/test_photo_store_chains.py tests/test_photo_store.py tests/test_locator.py` → **119 passed, 1 skipped** (the pre-existing "no local postgres reachable" gate, identical to baseline).
- `uv run --frozen ruff check` → All checks passed.
- `uv run --frozen ruff format --check scripts/photo_store_chains.py tests/test_photo_store_chains.py` → 2 files already formatted.

## Blockers

None.

---

# Fix round 2 (2026-12-12, PR #473): Luna VERDICT FIX — JSON-LD cross-object pairing

## The finding

`scripts/photo_store_chains.py` (`parse_zoocity_product`, JSON-LD loop):
the loop accumulated `sku` and `image` INDEPENDENTLY across `Product`
objects — a sku taken from object A could be paired with an image from
object B when either object was missing a field. That can store the wrong
product's photo under a matched EAN.

## The fix

The loop now extracts the sku and the image from the SAME `Product`
object and accepts the pair only when that one object carries BOTH a
usable sku and a usable image; objects missing either field are skipped
and the scan continues. If no object carries both, the live inline
fallback applies uniformly (unchanged). The guide's binding contract is
intact: gtin/EAN matching via the chain-scoped SKU map, `source='zoocity'`,
licence `proprietary (chain website; display only)` — untouched.

## Regression tests (red-first proven)

- `test_jsonld_split_objects_never_pair`: object A has sku but no image,
  object B has image but no sku (`@graph` with two Product objects). The
  runner must NOT pair them: stored=0, unmatched=1, failed=0, the foreign
  image URL is never requested. RED against the unfixed code (old loop
  paired across objects and stored), GREEN after.
- `test_jsonld_single_object_pairs_and_stores`: one Product object with
  both fields pairs and stores normally (stored=1) — contract unchanged.

## Checks

- `uv run --frozen pytest -q tests/test_photo_store_chains.py` → **24
  passed** (22 existing + 2 new).
- `uv run --frozen pytest -q tests/test_photo_store.py tests/test_locator.py`
  → 97 passed, 1 skipped (pre-existing postgres gate; no regressions).
- `uv run --frozen ruff check` → All checks passed.
- `uv run --frozen ruff format --check scripts/photo_store_chains.py tests/test_photo_store_chains.py`
  → 2 files already formatted.

## Blockers

None.

---

# Fix round 3 (2026-12-12, PR #473): Luna VERDICT FIX — SSRF path from remote URLs

## The finding

`scripts/photo_store_chains.py` (sitemap + image fetch path): sitemap
`<loc>` entries and product-page image URLs come from REMOTE content and
can point at localhost, private-network, link-local/cloud-metadata or
other unintended hosts; LocatorHttp would request them blindly — an SSRF
path from the crawler.

## The fix

Two layers, both fail-closed, both applied BEFORE any request:

1. **`is_fetchable_public_url(url)`** (commit `e7085f09`): rejects
   non-`https` schemes, empty hosts, `localhost`/`*.localhost`, IP
   literals that are not globally routable (loopback, RFC1918,
   169.254/16 incl. 169.254.169.254 cloud metadata, fc00::/7, CGNAT,
   benchmarking, documentation, reserved, unspecified, IPv4-mapped), and
   numeric-only hostnames that are not valid IP literals (resolver
   shortcuts like `127.1`). Applied to the sitemap URL itself
   (`UnapprovedHostError`), every `<loc>` / sub-sitemap entry, every
   product URL and every image URL (new `ChainRunResult.rejected`
   counter, reported on stderr + summary). Plain hostnames stay allowed:
   they are resolved by the OS inside LocatorHttp, whose per-hop robots
   check still applies. Red-first evidence:
   `evidence/photo-chains-310/ssrf-guard-red-first.txt` (the unfixed
   crawler really fetched `http://127.0.0.1:9/x` and stored
   169.254.169.254 bytes); green: `ssrf-guard-green.txt`.
2. **Redirect-hop guard** (this round): `LocatorHttp` gains an optional
   `url_validator` hook (owned file, additive, default `None` = previous
   behaviour byte-for-byte). When set, EVERY URL about to be requested —
   the initial one AND every redirect hop — is validated before its
   robots.txt fetch and before any network request (`get()` pre-check +
   `_fetch` backstop; `_fetch` is the single chokepoint for content,
   robots.txt and robots-redirect hops alike). A rejected hop raises
   `LocatorBlocked` and the internal host is never requested at all.
   `main()` wires `url_validator=is_fetchable_public_url` into the shared
   LocatorHttp, so sitemap, product pages, image downloads (PhotoStore
   uses the injected client) and all redirect hops are covered.
3. **https-only** (this round, the lead's minimum bar): the guard now
   requires `https` (cleartext `http` rejected). Every URL in the live
   capture evidence is https; nothing on this chain's path is lost.

## Regression tests

- `test_unapproved_urls_are_rejected` / `test_approved_public_urls_are_allowed`:
  predicate unit coverage (33 rejection forms incl. IPv4-mapped loopback,
  numeric shortcuts, RFC1918 edges; approvals incl. public IP literals and
  just-outside-private boundary cases, now https-only).
- `test_sitemap_private_locs_are_never_fetched`,
  `test_subsitemap_on_private_host_is_never_fetched`,
  `test_image_url_on_private_host_is_never_fetched`,
  `test_sitemap_url_on_private_host_is_rejected`,
  `test_run_zoocity_rejects_private_product_url`: localhost / 127.0.0.1 /
  192.168-style / 169.254.169.254 entries are skipped and NEVER fetched;
  the valid public https entry is still fetched and stored.
- `test_redirect_to_private_host_is_never_fetched`: a public page that
  302s to `http://127.0.0.1:9/x` — the hop is refused before its robots
  fetch; the internal host never appears in the request log; counted
  blocked.
- `test_redirect_to_public_https_host_is_followed`: the positive side —
  a 302 to another public https host passes the guard and is followed
  normally (no over-blocking).

## Checks

- `uv run --frozen pytest -q tests/test_photo_store_chains.py` → **33
  passed** (24 from round 2 + 7 SSRF tests from `e7085f09` + 2 new
  redirect tests).
- `uv run --frozen pytest -q tests/test_locator.py tests/test_photo_store.py`
  → 97 passed, 1 skipped (pre-existing postgres gate; no regressions from
  the LocatorHttp hook).
- `uv run --frozen ruff check` → All checks passed.
- `uv run --frozen ruff format --check` on the three touched files →
  already formatted.
- `uv run --frozen ty check` on the three touched files → All checks passed.

## Blockers

None.

---

# Fix round 4 (2026-12-12, PR #473): Luna VERDICT FIX — inline fallback must prove same-product pairing

## The finding

`scripts/photo_store_chains.py` `parse_zoocity_product`: when a page has
JSON-LD products but NONE with both sku and image, the inline fallback
independently picked the FIRST inline sku/item_id and the page-level
`og:image`. On a page carrying several product identities (or a
page-level image belonging to a different product), that pairs one
product's SKU with ANOTHER product's photo — the wrong product image is
stored under a matched EAN.

Red evidence (old code, pre-fix): JSON-LD `{"@type":"Product","sku":"AAA"}`
+ dataLayer `item_id:'BBB'` + `og:image` bbb.jpg → old parse returned
`('AAA', 'https://www.zoocity.hr/bbb.jpg')` — AAA's EAN would be stored
with another product's photo. Recorded in
`evidence/photo-chains-310/ambiguous-fallback-red-first.txt` (4 new tests
fail on the old code) and `ambiguous-fallback-green.txt`.

## The fix (scripts/photo_store_chains.py only, owned glob)

`parse_zoocity_product` now returns `(sku, image, ambiguous)`. The inline
fallback collects ALL distinct inline sku/item_id identities
(`_inline_sku_identities`) and ALL distinct page-level image candidates
(`_inline_image_candidates`: every `og:image` meta, else every gallery
"main product photo" img) and accepts the pair ONLY when:

* exactly one sku identity AND exactly one image candidate exist, AND
* when the page also publishes JSON-LD Products, the single inline
  identity MATCHES one of their skus — the verification that the
  page-level image belongs to the SKU's product.

Otherwise `ambiguous=True` and `run_zoocity` SKIPS the page: counted in
the new `ChainRunResult.ambiguous` counter, reported on stderr, nothing
stored. A single identity with no image at all stays `unmatched` (no
wrong-photo risk: there is no image). The guide's binding contract is
unchanged: gtin13/EAN matching, source tag, licence, JSON-LD-first order.

Inline-identity scanning was also widened to the shapes the live pages
actually publish: the dataLayer `view_item` event is JavaScript with
UNQUOTED keys (`{item_id:'BBB'}`) — the old regexes required double
quotes on both sides and missed it; the field regexes now accept quoted
or unquoted keys (word-bounded so `product_sku`-style fields stay out).

## Regression tests (4 new; all existing tests stay green)

* `test_ambiguous_inline_fallback_skips` (a): JSON-LD products all lack
  one field AND the inline fallback would mismatch (JSON-LD identity AAA
  vs dataLayer identity BBB, og:image = BBB's photo) → page skipped,
  `ambiguous == 1`, nothing stored, the foreign image never requested
  (pinned via the recording transport's seen-list).
* `test_inline_fallback_single_identity_stores` (b): live-shape page, no
  JSON-LD, a single inline identity → stored normally (1, 0, 0).
* `test_inline_identity_conflicts_with_jsonld_identity`: parse-level pin
  — single inline identity conflicting with the JSON-LD identity →
  ambiguous, no pair.
* `test_inline_identity_verified_against_jsonld_identity`: the
  verification path — inline identity matches the JSON-LD sku → pair
  accepted, not ambiguous.

## Checks

- `uv run --frozen pytest -q tests/test_photo_store_chains.py` → **37
  passed** (33 previous + 4 new).
- `uv run --frozen pytest -q tests/test_locator.py tests/test_photo_store.py`
  → 97 passed, 1 skipped (pre-existing postgres gate; unchanged).
- `uv run --frozen ruff check` → All checks passed.
- `uv run --frozen ruff format --check` on the touched files → formatted.
- `uv run --frozen ty check` on the touched files → All checks passed.

## Blockers

None.

---

# Fix round 5 (2026-12-12, PR #473): Luna VERDICT FIX — DNS-resolved SSRF guard + malformed sitemap loc

## The findings

1. **Hostname resolving to a private IP bypassed the guard.** The SSRF
   guard approved any nonnumeric hostname by name alone. A sitemap URL
   like `https://attacker.example/` can RESOLVE to `127.0.0.1` / an RFC1918
   address and reach an internal target through LocatorHttp. Red evidence:
   the old guard returned `True` for `https://loop.example/x` (which
   resolves to 127.0.0.1) — recorded in
   `evidence/photo-chains-310/dns-malformed-red-first.txt`.
2. **A malformed sitemap `<loc>` crashed the run.** `urlsplit("https://[bad/")`
   raises `ValueError: Invalid IPv6 URL`; `_locs_of` let it escape the
   LocatorError handling and crash the whole run.

## The fix (scripts/photo_store_chains.py, owned glob)

**Finding 1 — resolve-and-reject.** `is_fetchable_public_url` now resolves
plain hostnames with `socket.getaddrinfo` (new `_resolve_hostnames`) and
approves them only when AT LEAST ONE resolved address is globally routable
(new `_is_global_addr`, which strips IPv6 scope suffixes). If ALL resolved
addresses are non-global — or DNS fails (resolved `[]`, logged) — the URL
is REJECTED (fail-closed), never fetched. The `resolver` is injectable
(`resolver=` kwarg, `None` = real DNS) so tests stay deterministic; an
autouse test fixture stubs the resolver to a public IP for every test. The
guard runs before every request AND every redirect hop (via the existing
`url_validator` hook), so sitemap entries, product URLs, image URLs and
redirect targets are all covered. IP literals / localhost / numeric
shortcuts short-circuit before any DNS lookup.

**Finding 2 — skip malformed locs.** `_locs_of` wraps `urlsplit` per entry;
on `ValueError` the entry is skipped + logged (`_report_malformed_loc`) and
counted. `iter_product_urls` now returns `(product_urls, malformed_count)`;
`run_zoocity` records it in the new `ChainRunResult.malformed` counter, and
the run summary reports it. The run completes instead of crashing.

**Residual gap (documented, per the lead's note):** DNS rebinding / TOCTOU —
the resolved addresses are validated BEFORE the request, but the connection
itself re-resolves the hostname, so a hostile resolver could return a public
address at guard time and an internal one at connect time. Full mitigation
would pin the validated IP at the connection layer (resolve once, connect to
the IP with a Host header); out of scope for this bounded fix. The guard is
fail-closed for everything else: DNS failure rejects, non-global rejects.

## Regression tests (4 new; all existing tests stay green)

* `test_hostname_resolving_to_private_ip_is_rejected` (a): a mocked resolver
  maps `loop.example` -> 127.0.0.1 and `priv.example` -> 192.168.1.5; both
  sitemap entries are rejected and NEVER fetched, the approved public sitemap
  is still fetched.
* `test_hostname_resolving_to_public_ip_is_fetched` (b): a hostname resolving
  to a public IP is approved and fetched (no over-blocking).
* `test_dns_failure_rejects_and_resolver_injection`: DNS failure -> `[]` ->
  rejected (fail-closed, not a crash); all-non-global -> rejected; at least
  one global -> approved; mixed -> approved.
* `test_malformed_sitemap_loc_is_skipped` (c): `https://[bad/` is skipped +
  logged (`result.malformed == 1`, log line asserted) and the run COMPLETES;
  the valid entry in the same sitemap is still processed and stored.

## Checks

- `uv run --frozen pytest -q tests/test_photo_store_chains.py` → **41
  passed** (37 previous + 4 new).
- `uv run --frozen pytest -q tests/test_locator.py tests/test_photo_store.py`
  → 97 passed, 1 skipped (pre-existing postgres gate; unchanged).
- `uv run --frozen ruff check` → All checks passed.
- `uv run --frozen ruff format --check` on the touched files → formatted.
- `uv run --frozen ty check` on the touched files → All checks passed.

## Blockers

None.

# Fix round 6 (2026-12-12, PR #473): CI gitleaks RED — main-sync merge (not a code finding)

## The finding (CI, not this lane's code)

After round 5 (head `4fbb756`) was pushed, the CI `gitleaks` job went RED:
"leaks found: 4", 618 commits scanned. The 4 findings are `generic-api-key`
hits in `evidence/salus-436/index-live.html` (lines 845, 1092) and
`evidence/salus-436/index-dated.html` (lines 997, 1244) — Google reCAPTCHA v2
sitekeys captured verbatim in saved snapshots of the target site's public
price-list pages (Ljekarna Salus lane, PR #499 / commit `4844099`). This lane
never touched those files.

Root cause: main pins those false positives in
`.github/workflows/gitleaksignore` (commit `4752ea2`, PR #499 follow-up), but
this branch's last main-sync (`66d3c93`) predates that pin, so the branch's
copy of the ignore file was missing it. CI scans the PR merge ref
(head + main); the stale ignore file let the salus-436 findings through.
(Reproduced locally: a working-tree dir scan with the stale ignore file finds
exactly 4 `generic-api-key` findings in salus-436 + the older ljekarna/
adapter/drain-trip files that main's newer ignore file pins.)

## The fix (main-sync merge; no hand-editing of workflow files)

`git merge gh/main` (14 commits, incl. the salus-436 adapter and its
gitleaksignore pins) — clean merge, zero conflicts (zero file overlap between
main's 179 changed files and this lane's 16). The merge brings the branch's
`.github/workflows/gitleaksignore` into exact parity with main, so it drops
out of the PR diff (no workflow-file change in this lane's diff). The ignore
file was NOT hand-edited; main's version was taken as-is by the merge.

Merge commit: `9f95581` — "chore(#310): sync with main (gitleaksignore
salus-436 pins)".

## Verification (CI-exact, 0 findings)

Replicated the CI gitleaks job conditions in a clean clone of the post-merge
head (checkout `9f95581`, prune every ref that is not an ancestor of HEAD,
keep only `refs/heads/ci-gitleaks-scan`):

- `/tmp/gitleaks-8301 git . --no-banner --redact -i .github/workflows/gitleaksignore`
  → **rc=0, "no leaks found", 620 commits scanned, 0 findings**.
- `git diff gh/main HEAD -- .github/workflows/gitleaksignore` → empty (exact
  parity with main; the file leaves the PR diff).

## Checks

- Chain suite: `uv run --frozen pytest -q tests/test_photo_store_chains.py`
  → **41 passed** (unchanged by the merge; no product-file overlap).
- `uv run --frozen ruff check` → All checks passed.
- `uv run --frozen ruff format --check` → 465 files already formatted.
- No product files (`scripts/`, `crawler/`, `tests/`) were changed by this
  lane in round 6 — the merge only brings main's own commits in.

## Blockers

None.

## Round 7 — DNS-rebinding fix (Luna VERDICT FIX on head 176b3aa9, PR cr#473 / #310)

### The finding (verified real by the orchestrator)

`is_fetchable_public_url` approved a hostname if ANY resolved address was
globally routable (`any(...)`), but the HTTP client connects after the
guard and may pick ANY address from the same DNS response — a hostile
resolver could return a public address at guard time and an internal one
at connect time (DNS-rebinding TOCTOU). The guard gates 5 fetch call
sites (sitemap URL, sitemap entries, sub-sitemap entries, product URLs,
image URLs), so a mixed public+private DNS response passed the guard and
the fetch could hit an internal host.

### The fix (scripts/photo_store_chains.py)

1. **Reject on any non-global answer:** `any(...)` -> `all(...)`; a
   hostname is approved only when ALL resolved addresses are globally
   routable (empty DNS result already rejected). The docstring's
   "Residual gap" paragraph now documents the new behavior.
2. **Pin the validated address:** on approval the first validated global
   address is recorded in `_VALIDATED_ADDRESSES`; the new
   `PinnedIPTransport` (httpx.BaseTransport wrapping httpx.HTTPTransport)
   rewrites such requests to connect to the validated IP directly, keeping
   the original `Host` header and TLS SNI (`sni_hostname` extension, which
   httpcore uses for both SNI and certificate verification) on the
   original hostname. IPv6 literals are bracketed; ports and userinfo are
   preserved; unvalidated hosts (incl. IP literals) pass through unchanged.
   `main()` wires it as the LocatorHttp transport, so every request in the
   run — content, robots.txt, redirect hops, images — is pinned.
3. The injectable `resolver` test seam is unchanged; no new Croatian prose
   strings; `service/basket_opt.py` and `.github/workflows/` untouched.

### Red-first TDD evidence

- RED: `evidence/photo-chains-310/dns-rebind-red.txt` — 5 failed on
  pre-fix head 176b3aa9 (mixed-response rejection x2, fetch-never-attempted,
  cache recording, pinned transport; plus the pre-existing mixed-resolver
  assertion flipped from approved to rejected — the one existing test the
  stricter rule legitimately changes).
- GREEN: `evidence/photo-chains-310/dns-rebind-green.txt` — 5 passed after
  the fix.

New tests (tests/test_photo_store_chains.py):
`test_mixed_public_private_dns_response_is_rejected`,
`test_mixed_dns_response_never_fetched`,
`test_guard_records_validated_address_for_pinning`,
`test_pinned_transport_connects_to_validated_ip`; the round-5
`test_dns_failure_rejects_and_resolver_injection` mixed assertion updated
True -> False (documented in its docstring). All other SSRF-guard tests
unchanged and passing.

### Checks (all green)

- `uv run --frozen pytest tests/test_photo_store_chains.py -q` -> 45 passed.
- `uv run --frozen pytest -q` (full suite) -> **3736 passed, 471 skipped,
  0 failed** (279 s).
- `uv run --frozen ruff check scripts/photo_store_chains.py
  tests/test_photo_store_chains.py` -> All checks passed.
- `uv run --frozen ruff format --check` (owned files) -> already formatted.
- `uv run --frozen ty check scripts/photo_store_chains.py
  tests/test_photo_store_chains.py` -> All checks passed.

### Blockers

None.

## Luna fix round 7 (coder-310-r3 hardening on head 1b5ae94d)

### Binding finding (round 7, PR #473 / #310)

`scripts/photo_store_chains.py` — the DNS guard approved a hostname if ANY
resolved address was public, but the HTTP client may connect to a PRIVATE
address in the same DNS response (SSRF via mixed A-record set; DNS-rebinding
TOCTOU). Required: reject if ANY answer is non-global (fail-closed) AND pin
the validated address for the connection so DNS cannot change between
validation and fetch.

### State at lane start

The worktree was clean at 176b3aa at handoff, but a parallel flush landed
during this lane's session: commit `1b5ae94d` (fix + report Round 7 section +
`evidence/photo-chains-310/dns-rebind-{red,green}.txt`) already contained
parts (a) and (b): the `any()` -> `all()` inversion with empty-list rejection,
the `_VALIDATED_ADDRESSES` pin cache, and `PinnedIPTransport` (rewrites the
request to the validated IP; keeps Host + TLS SNI on the original hostname
via httpcore's `sni_hostname` extension — verified in httpcore 1.0.9 that
`server_hostname` drives BOTH the SNI value and cert verification, so no cert
check is skipped). This lane reviewed that diff and hardened it.

### This lane's fix (three gaps found in review of 1b5ae94d)

1. **IDN hostname pinning silently missed.** The guard records the hostname
   from the URL string (unicode form, e.g. `čevapi.hr`), but
   `str(httpx.URL)` is punycode-encoded (`xn--evapi-gya.hr`): an IDN host
   approved by the guard was never found by the transport at connect time and
   silently fell back to re-resolving — the exact TOCTOU the fix closes.
   Fixed with `_pin_cache_key()` (IDNA ASCII form; idempotent for ASCII and
   already-punycode hosts; `UnicodeError` falls back to the raw form, so an
   unencodable host degrades to pass-through, never to a wrong pin). Both
   guard and transport now use the same canonical key.
2. **Out-of-range port crashed the transport.** httpx accepts ports that
   `urlsplit` rejects (`:99999999` -> `ValueError: Port out of range`);
   `parts.port` is now guarded and the request passes through unchanged.
3. **Connection-pool fd leak.** `PinnedIPTransport` did not delegate
   `close()` to its inner `httpx.HTTPTransport`; `Client.close()` calls
   `transport.close()` (BaseTransport default is a no-op), so the inner pool
   leaked sockets/file descriptors. Added `close()` delegation.

### Tests (tests/test_photo_store_chains.py)

New this lane:
- `test_idn_hostname_approved_and_pinned_under_canonical_key` — guard records
  the punycode key for an IDN host; transport finds it and rewrites to the
  validated IP with Host/SNI on the ASCII hostname.
- `test_pinned_transport_out_of_range_port_passes_through` — out-of-range
  port does not crash; request passes through.

Already in 1b5ae94d (kept green): `test_mixed_public_private_dns_response_is_rejected`
(mixed A-record set rejected, both orders; all-public still approved),
`test_mixed_dns_response_never_fetched` (mixed-hostname sitemap entry never
requested), `test_guard_records_validated_address_for_pinning`,
`test_pinned_transport_connects_to_validated_ip` (pinning proven: connection
uses the validated IP, Host + SNI preserved, unvalidated hosts untouched),
and the round-5 `test_dns_failure_rejects_and_resolver_injection` (DNS
failure -> fail-closed reject with log; mixed assertion flipped True -> False).

### Checks (all green, 2026-12-12)

- `uv run --frozen pytest -q tests/test_photo_store_chains.py` -> **47 passed**
  (41 baseline + 6 round-7 tests).
- `uv run --frozen pytest -q tests/` (full suite) -> **3724 passed, 471
  skipped, 0 failed** (253 s).
- `uv run --frozen ruff check` -> All checks passed.
- `uv run --frozen ruff format --check` (owned files) -> already formatted.
- `uv run --frozen ty check` (owned files) -> All checks passed.
- RED evidence: `evidence/photo-chains-310/dns-rebind-r3-red.txt` — the two
  new tests fail against pre-hardening head 1b5ae94d (IDN pin miss; port
  ValueError). GREEN: `evidence/photo-chains-310/dns-rebind-r3-green.txt`.

### Residual gaps (documented)

- The pin cache records the FIRST validated address per hostname and reuses
  it for later requests in the same run. That is the anti-rebinding guarantee
  (the connect target is always an address validated as public at guard
  time), but if a cloud host reassigns a validated public IP to an internal
  target mid-run, the run keeps connecting to the old (public-validated) IP
  until restart. Single-run script; negligible; no action.
- `is_fetchable_public_url` re-resolves on each call (guard is called up to
  three times per URL: sitemap filter, run recheck, LocatorHttp validator);
  each approval refreshes the pin entry. Correct-but-slightly-wasteful; not
  worth a cache layer in a one-shot runner.
- Pinning is wired only into the production `LocatorHttp` in `main()`
  (`transport=PinnedIPTransport()`); test transports are MockTransport and
  pinning is exercised by the dedicated transport test above.

### Blockers

None.

## Luna fix round 9 (coder-310-r4 on head 60e0163)

### Binding finding (round 9, PR #473 / #310)

`crawler/store/locator.py:258` — the strict-403 block keyed entries by
`netloc`, so the same hostname with a different port (`host:8443` vs
`host`) or different casing (`Refusing.Example` vs `refusing.example`)
could still be requested after a refusal. The block is about a HOSTNAME
that refused; every port and casing variant of it must inherit the
refusal.

### State at lane start

Worktree clean and synced at 60e0163; `.venv` present.

### This lane's fix (crawler/store/locator.py)

Normalise the hostname at BOTH the block-write and the block-check site
so they agree, using `urlsplit(url).hostname` (lowercased, port stripped)
instead of `.netloc`:

- `_mark_host_blocked` (write site): keys `self._blocked_hosts` by
  `urlsplit(url).hostname`.
- `get()` redirect loop (check site): tests
  `urlsplit(current).hostname in self._blocked_hosts`.
- Docstrings updated to state the normalisation.

No other behaviour changed: robots caching, throttling and the SSRF guard
remain keyed as before; default (non-strict) mode is untouched.

### Tests (tests/test_photo_store_chains.py)

Locator unit tests live in tests/test_locator.py (not an owned glob), so
the regression tests were added to the owned tests/test_photo_store_chains.py
per the brief:

- `test_strict_403_blocks_same_host_on_different_port` — after a strict-403
  refusal for the host on 443, a request to the SAME host on :8443 is
  blocked from memory (no robots fetch, no request).
- `test_strict_403_blocks_lowercase_variant_of_uppercase_host` — a refusal
  for `Refusing.Example` blocks `refusing.example`.
- `test_strict_403_does_not_over_block_other_hosts` — a different hostname
  is still fetchable after one host's refusal.

Coverage map in the module docstring updated accordingly.

### Checks (all green, 2026-12-12)

- `uv run --frozen pytest -q tests/test_photo_store_chains.py` → 50 passed
  (47 existing + 3 new).
- `uv run --frozen pytest -q` (full suite) → 3741 passed, 471 skipped
  (3738 + 3 new).
- `uv run --frozen ruff check` → All checks passed.
- `uv run --frozen ruff format --check crawler/store/locator.py
  tests/test_photo_store_chains.py` → 2 files already formatted.

Evidence: evidence/photo-chains-310/luna-r9-hostname-normalization.txt

### Blockers

None.

### Addendum — ty fix (same lane, head 0c4986f)

CI build was red on `ty`: `urlsplit(url).hostname` is `str | None` but
`_blocked_hosts` is `set[str]`. Fixed the write site to guard
`if host is not None` (a hostnameless URL is not a block); the check site
membership test is unaffected. `uv run --frozen ty check` → All checks
passed; chain suite 50 passed; ruff check/format green. Committed as
"fix(#310): handle None hostname in strict-403 block set (ty)".

# STOP-rule ruling round (2026-12-12, PR #473): consolidated fetch guard
# + same-product SKU/photo pairing

Two parent rulings implemented together so the PR closes in one round:
RULING 1 (consolidated fetch guard) and RULING 2 (same-product SKU/photo
pairing). RULING 2's implementation and tests were already in the branch
head (fix rounds 2-4); this round consolidated RULING 1 and proved both.

## RULING 1 — consolidated fetch guard

ONE shared pinned-transport helper; ALL crawl fetch paths route through
it. No per-crawler ad-hoc URL checks.

- The guard now lives in exactly ONE place: `crawler/store/locator.py`
  (`is_fetchable_public_url`, `normalize_host`, `resolve_addresses`,
  `PinnedIPTransport`, `_VALIDATED_ADDRESSES`, `_log_rejection_once`).
- `scripts/photo_store_chains.py` re-exports them from locator and keeps
  only reporting helpers (`_report_rejected`, `_report_malformed_loc`);
  its ~215 lines of duplicated guard code were removed. The script's
  fetch paths (sitemap, product pages, image URLs) all call the shared
  `is_fetchable_public_url`, and `run_zoocity` builds its LocatorHttp
  with the shared validator + `PinnedIPTransport`.
- `LocatorHttp(strict_403=True)` now defaults `url_validator` to
  `is_fetchable_public_url` and `transport` to `PinnedIPTransport()`
  (unless a caller injects its own); every request — initial and every
  redirect hop — is checked BEFORE any socket opens.
- Contract, all enforced in the guard before any socket opens:
  1. resolve ALL A/AAAA records; reject if ANY non-global (private,
     loopback, link-local, CGNAT 100.64/16 via `ipaddress.is_global`);
     fail-closed on ambiguity (mixed public+private rejected).
  2. pin the validated IP (`_VALIDATED_ADDRESSES`, keyed by normalized
     host) and connect to it (`PinnedIPTransport`), Host/SNI preserved
     on the original hostname — closes DNS-rebinding TOCTOU.
  3. port must parse as integer 1..65535 in the guard; nonnumeric /
     out-of-range ports rejected there, `parts.port` never raises at
     connect time (redirect-hop backstop in transport preserved).
  4. `normalize_host`: lowercase, IDN/punycode, trailing dot stripped,
     `None`/`""` pass through, IP literals round-trip; the strict-403
     blocked-host set (`_mark_host_blocked` + `get()` check) keys on it.
  5. checks 1-3 re-run on EVERY redirect hop (existing loop + guard).
  Ambiguous DNS: reject fail-closed, distinct token logged ONCE
  (`_logged_rejection_tokens`), never retry-with-fallback.

## RULING 2 — same-product SKU/photo pairing

`parse_zoocity_product`: when JSON-LD has products but none with both
sku+image, the inline fallback requires SAME-PRODUCT pairing (SKU and
image from the same JSON-LD node / identity block); ambiguous pages are
skipped rather than cross-paired ("a wrong image is worse than no
image"). Implementation and its regression tests were already green at
branch head; this round re-proved them (see below).

## Test matrix (red-first proven)

`tests/test_photo_store_chains.py` extended to 61 tests. The new
contract matrix references APIs that did not exist at branch head
(`locator.is_fetchable_public_url`, `normalize_host`, `_VALIDATED_ADDRESSES`,
CGNAT/port cases), so red was confirmed first: 8 failed, 53 passed.
Evidence: evidence/photo-chains-310/stop-rule-red-first.txt.

Red-first failure modes observed (meaningful, not incidental):
ImportError on `crawler.store.locator.is_fetchable_public_url`;
AssertionError on CGNAT literals (100.64.0.1, 100.127.255.255), bad ports
(`:0`, `:99999999`, `:abc`, `:65536`), ambiguous-DNS log-once, pinned-IP
connection, normalize_host canonical form, blocked-host set using the
normalized (punycode) form, redirect-to-CGNAT.

One test-table fix during red confirmation: `2001:db8::1` is a
documentation range (`is_global` False); the approved-URL table now uses
`2001:4860:4860::8888`.

## Checks (all green, 2026-12-12)

- Proving command: `uv run --frozen ruff check && uv run --frozen pytest
  -q -o addopts= tests/test_photo_store_chains.py` → All checks passed;
  61 passed (50 existing + 11 new contract/ruling tests).
- Full suite: `uv run --frozen pytest -q -o addopts=` → 3752 passed,
  471 skipped (no failures).
- `uv run --frozen ruff format --check` → 3 files already formatted.
- `uv run --frozen ty check` → All checks passed.

Evidence: evidence/photo-chains-310/stop-rule-red-first.txt,
stop-rule-green-ruff.txt, stop-rule-green-pytest.txt

### Blockers

None.

### Addendum — Luna FIX round 1 (2026-12-12, cr#522): canonical IDNA form

Luna reviewed cr#522 (head 3642fb2) and returned VERDICT: FIX (round 1 of
2). Finding: `normalize_host` used Python's builtin IDNA codec
(`str.encode("idna")`, IDNA 2003) while httpx encodes the same Unicode
hostname with the `idna` package (IDNA 2008). On a host like `faß.de` the
builtin maps to `fass.de` but httpx puts `xn--fa-hia.de` on the wire — so
the guard cached one key and the transport looked up another, missed the
pin, and re-resolved the hostname at connect time, silently reopening the
DNS-rebinding window contract 2 exists to close.

Fix: `normalize_host` now encodes with the `idna` package — the exact
canonical implementation httpx uses (`httpx/_urlparse.py`:
`idna.encode(host.lower())`) — for URL validation, cache keys AND transport
lookup. ONE implementation, no divergence.

Red-first: new regression test `test_contract2_idna_host_pin_key_matches_transport`
asserts `normalize_host("faß.de") == "xn--fa-hia.de"`, that the guard's
cached key equals the transport's wire-form lookup key, and that the fetch
leaves pointed at the pinned IP. Red confirmed first (1 failed, 61 passed),
then implemented to green.

Checks (all green, 2026-12-12):
- `uv run --frozen ruff check` → All checks passed.
- `uv run --frozen pytest -q -o addopts= tests/test_photo_store_chains.py`
  → 62 passed (61 + 1 new regression test).
- `uv run --frozen ruff format --check` → 3 files already formatted.
- `uv run --frozen ty check` → All checks passed.
- Full suite: `uv run --frozen pytest -q -o addopts=` → 3962 passed,
  473 skipped (+1 new regression test over the 3961 baseline).

Evidence: evidence/photo-chains-310/luna-r1-idna-red-first.txt,
luna-r1-idna-green.txt

Blockers: none.
