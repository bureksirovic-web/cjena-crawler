# vukovic-444 report

Implemented `crawler/store/vukovic.py` (VukovicCrawler, CHAIN="vukovic"): BOM-stripped header parsing, barcode preference valid ean_barkod_robe → barkod_robe → synthesized vukovic:<sifra>, keep_row rejects missing/malformed/nonpositive prices, robots gate, REQUEST_DELAY=1.0, fails closed per Čakovec rule. Registered in crawl.py, chain_names.py, chain_categories.py; two census-verified pharmacy rows appended to enrichment/stores.csv (ids 10671–10672); daily.py EXPECTED ("vukovic": (2, 5711, 7994)); CHANGELOG entry.

Red→green: tests/test_vukovic.py written first, confirmed red (ModuleNotFoundError, evidence/vukovic-444/pytest-red.txt), then green (19 tests). Proving command: 21 passed (evidence/vukovic-444/pytest-green.txt). Full suite: 3285 passed, 471 skipped. ruff, ruff format --check, ty: all green.

Measured staging counts: live crawl_chain 2026-12-12 — 2 stores, 5711 products, 7994 prices (evidence/vukovic-444/scratch_counts_output.txt).

Deviations: none; gitleaks clean (no ignore entry needed).

## Luna r1 fix (PR #477)

`_ensure_robots` set `_robots_loaded = True` before the fetch, so a failed
robots.txt fetch was cached as "unavailable" and later runs on the same
instance skipped the robots check. Fixed: the flag is set only after a
successful fetch, so a failed fetch stays retryable. New test
`test_robots_fetch_failure_is_retryable` (red against the old code —
DID NOT RAISE CrawlerBlocked — green after). Note: zadar.py and skupnjak.py
share the same latent bug (`_robots_loaded = True` before the try); noted
here, not fixed, per scope.