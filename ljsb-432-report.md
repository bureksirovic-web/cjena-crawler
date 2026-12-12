# ljsb-432 report — Ljekarna Sl. Brod adapter (issue #432)

## What was built

- `crawler/store/ljekarna_sb.py` — `LjekarnaSbCrawler(BaseCrawler)`,
  `CHAIN = "ljekarna_sb"`. One shared XML catalogue
  (`https://www.ljekarna-sb.hr/cjenici/308-artikli.xml`, a flat `<Cjenik>`
  of `<Artikl>` entries) is downloaded once per run, validated in full, and
  distributed across the chain's ten physical outlets (store codes
  `01`–`10`, stable local identifiers in census-dedup order; the `308` in
  the file name identifies the shared resource, no branch identity).
- Census dedup: 11 census records → 10 distinct (address, city) pairs; the
  two Vukovarska 10, Sl. Brod records collapse to ONE store row (the
  sjedište record). Ten outlets, never eleven.
- Barcode: valid `EanBarkod` wins over in-store `Barkod`; non-GTIN values
  export `ljekarna_sb:<SifraArtikla>` (leading zeros preserved, base guard
  load-bearing); empty `SifraArtikla` rejects the row. `PosebanOblikProdaje`
  DA sets `special_price`; `SidrenaCijena`/`DatumSidreneCijene` read as the
  NN 101/2026 anchor price/date; `JedinicaMjere` read into `unit`; no
  quantity/category published.
- Robots: fetched once per run through the base fetch helpers, consulted
  before the XML request. A transient failure fails THIS run closed and
  leaves `_robots_loaded` unset so a later run retries (Vuković/Luna
  pattern, made strict); definitive 404 = no rules; 403 = refusal;
  published Crawl-delay respected; `REQUEST_DELAY = 1.0`.
- WAF: the host 403s httpx's default User-Agent on every endpoint and
  answers a browser UA with 200 (measured 2026-12-12), so the client sends
  a browser UA (BigBang/Farmacia pattern).
- Fails closed (Čakovec rule): robots refusal, download failure, malformed
  document, missing required tag or empty catalogue → `CrawlerBlocked`;
  one bad row beside good rows is skipped, not fatal.
- Registrations (additive): `crawler/crawl.py`, `service/chain_names.py`
  ("Ljekarna Sl. Brod"), `service/chain_categories.py` ("pharmacy"),
  `crawler/cli/daily.py` EXPECTED.
- `enrichment/stores.csv`: rows 10681–10690 (codes 01–10), renumbered
  above main's maximum 10680 after the #442 pharmad rows merged; revalidate after any rebase.
- `tests/test_ljekarna_sb.py` — 33 offline tests; HTTP mocked; fixture rows
  verbatim from the live capture plus the guide's synthetic optional-field
  variant; `tests/fixtures/ljekarna_sb/308-artikli-prefix.xml` is a
  byte-exact prefix of the live capture (first five rows).

## Live-measured EXPECTED (never invented)

`EXPECTED["ljekarna_sb"] = (10, 5_724, 57_240)` — measured 2026-12-12 via
the production writer `crawl_chain("ljekarna_sb", date, tmpdir)` against the
live site: the shared catalogue parsed to 5,724 rows (0 dropped, every row
a valid positive price), distributed across 10 outlets. Evidence:
`evidence/ljsb-432/scratch_counts_output.txt`,
`evidence/ljsb-432/scratch-stores.csv`. (The full 5,724-row product dump was a
scratch artifact; the counts file and the staging manifest below carry the same
measured figures, so it is not kept in-tree — it bloated the PR diff past the
reviewer's read budget.)

## Staging proof

`python -m crawler.cli.crawl /tmp/ljsb-432-staging --chain ljekarna_sb
--date 2026-12-12` → exit 0; the archive holds all ten branches, each with
5,724 priced rows; every store row geocoded. Evidence:
`evidence/ljsb-432/staging-stores.csv`,
`evidence/ljsb-432/staging-zip-manifest.txt`.

## Geocoding

Five census rows had no coordinates; resolved publisher-first (the chain's
own store-locator page embeds a Google Maps pin per outlet), cross-checked
by reverse geocoding on the self-hosted Nominatim. No coordinate invented.
Full query log: `evidence/ljsb-432/geocoding-provenance.txt`.

## Prove results

- RED (written first): `evidence/ljsb-432/pytest-red.txt` — collection
  `ModuleNotFoundError: No module named 'crawler.store.ljekarna_sb'` before
  the adapter existed.
- GREEN: `uv run pytest tests/test_ljekarna_sb.py -q` → 33 passed
  (`evidence/ljsb-432/pytest-green.txt`).
- Full suite: `uv run pytest -q` → 3671 passed, 471 skipped.
- `uv run ruff check` clean; `uv run ruff format --check` clean (461 files);
  `uv run ty check` clean.
- `git diff --check` clean.

## Luna FIX (PR #505 review, 2026-12-12)

`CijenaZaJedinicuMjere` is now mapped to `unit_price`: the published value is
a combined "price unit" string ("689.40 €/L"; 730 of 5,724 live rows, measured
2026-12-12), so `parse_price` keeps the numeric part and the unit stays read
from `JedinicaMjere` (the Marušić pattern). Rows without the tag keep the base
`unit_price` = price fallback. Tests: `test_unit_price_mapped_from_combined_string`,
`test_unit_price_absent_falls_back_to_price`, and the fixture test now pins the
captured second row's unit price.

Rule 5 of `docs/contracts/pack-unit-price.md` (conflicts visible, never
silently resolved) is honoured for the embedded unit: when the unit token
inside `CijenaZaJedinicuMjere` ("€/L") disagrees with the row's
`JedinicaMjere`, `parse_xml_product` logs a warning naming both published
tokens and the row's `SifraArtikla`; neither published value is replaced —
the number stays the chain's own per-unit figure and the unit stays as
published. Measured 2026-12-12 on the full live capture: all 730 rows
carrying the tag agree with `JedinicaMjere` (case-insensitive; the feed
publishes both "L" and "l"), so the check is dormant on the live file.
Red-first: `test_unit_price_embedded_unit_conflict_is_surfaced_not_resolved`
failed at c3803057 (`assert 'kg' in caplog.text` — no warning existed;
`evidence/ljsb-432/unit-price-conflict-red.txt`) and passes after the fix
(`evidence/ljsb-432/unit-price-conflict-green.txt`; the agreeing-row half of
the same test pins that no conflict warning is logged). The full live
capture re-validates offline: 5,724 rows parsed, all 730 tagged rows carry
the parsed `unit_price`, zero conflict warnings.

### Luna FIX round 2 (finding 1: field-blind "/"-strip)

Luna's finding 1 on PR #505: `parse_price` stripped everything after "/" from
EVERY price string, so an ordinary retail price written as a fraction ("1/2")
was silently truncated to 1. Latent on the live file (measured 2026-12-12:
0/5724 `MaloprodajnaCijena` and 0/5724 `SidrenaCijena` values contain "/";
only the 730 `CijenaZaJedinicuMjere` rows do), but the base calls `parse_price`
on ALL PRICE_MAP fields (base.py:906/973), making the field-blind strip a real
hazard.

Fix: dropped the `parse_price` override entirely, so `MaloprodajnaCijena` and
`SidrenaCijena` pass through to `BaseCrawler.parse_price` unchanged (the base
has no fraction handling, so "1/2" parses to None — never the truncated 1). The
embedded unit is stripped ONLY for `CijenaZaJedinicuMjere`, in
`parse_xml_product` where that field is already handled for the rule-5 conflict
log: the tag's text is rewritten to the numeric part before `super()` parses
it, so `unit_price` still yields 689.40 from "689.40 €/L". The conflict-logging
behaviour (embedded-unit vs `JedinicaMjere`) is unchanged. Finding 2 (shared
catalogue across 10 outlets) is a false positive per the parent ruling (issue
comment 7647548705, posted on the PR as 7650138488): one price list applied to
all 10 outlet rows is the decided design, so `iter_stores` is untouched.

Red-first: `test_slash_strip_applies_only_to_unit_price` failed at cc4f030a
(`assert Decimal('1.00') is None` — the override truncated "1/2" to 1;
`evidence/ljsb-432/slash-strip-red.txt`) and passes after the fix
(`evidence/ljsb-432/slash-strip-green.txt`). Target file: 34 passed (was 33).
Full suite: 3926 passed, 472 skipped. `ruff check`, `ruff format --check`,
`ty check`, `git diff --check` all clean.

### Luna BLOCK round 3 (defensive currency-strip hardening)

Luna's BLOCK on PR #505 at 07ff9b2c flagged the unit-price rewrite: splitting
`689.40 €/L` at "/" leaves `689.40 €`, which *may* not parse as a number. The
orchestrator verified this is a FALSE POSITIVE on parseability today — base.py
`parse_price` is currency-aware (`replace("€","").replace("EUR","")`) and all
730 live "/" rows carry the € symbol (0 lack it), so `689.40 €` parses to
689.40 correctly. But Luna's suggested fix — extract the numeric prefix before
the currency marker — is a valid defensive improvement, so the rewrite now
strips the currency markers (€ / EUR) itself: the rewritten `CijenaZaJedinicuMjere`
text is the number ALONE ("689.40"), no longer relying on the base's currency
handling. The embedded-unit extraction (`split("/",1)[1]`) and the conflict-logging
comparison are unchanged; `MaloprodajnaCijena`/`SidrenaCijena` passthrough and
`iter_stores` are untouched.

Red-first: `test_unit_price_rewrite_is_numeric_only` failed at 07ff9b2c
(`assert '689.40 €' == '689.40'` — the rewritten text still carried the currency
symbol; `evidence/ljsb-432/currency-strip-red.txt`, exit 1) and passes after the
fix (`evidence/ljsb-432/currency-strip-green.txt`, exit 0). Target file: 35
passed (was 34). Full suite: 3927 passed, 472 skipped. `ruff check`,
`ruff format --check`, `ty check`, `git diff --check` all clean.

## Deviations

- None from the guide. Two measured adaptations: the WAF browser-UA
  (documented above) and `JedinicaMjere` kept in OPTIONAL_COLUMNS because
  most goods rows carry no unit tag (the live file warns once per run).
- `store_type = "pharmacy"` set at chain level (Dubrovnik/Križevci
  precedent).
- No Croatian UI text authored; display name imported via
  `service/chain_names.py`.

## Admin-needs items

None. The staging proof ran with the production CLI crawl (no DB access
needed); the self-hosted geocoder was queried read-only on loopback.

## Notes for the orchestrator

- Store ids 10681–10690 in `enrichment/stores.csv` were renumbered above
  main's maximum 10680 after the #442 pharmad rows merged; revalidate after any rebase (rule 7).
- gitleaks fingerprints scope to the squashed commit SHA on main; the
  re-pin happens after merge (rule 8) — no `.github/workflows/gitleaksignore`
  edit needed (no secret-scan allowlist entry added).
- One commit on `lane/ljsb-432`; not pushed, no PR opened.