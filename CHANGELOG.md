# Changelog

## [Unreleased]

- CI now collects and runs the crawl-completeness unit tests: the test file was renamed from `ops/crawl-completeness.test.py` (never collected: `testpaths` covered only `tests/` and the hyphenated name matched no `python_files` pattern) to `ops/test_crawl_completeness.py`, and `ops` was added to pytest `testpaths` (#148). The module under test, `ops/crawl-completeness.py`, is unchanged.
- Basket-line comparison supports a town radius, searches each retailer's bounded candidate set, and prices comparable canonical packs with per-line alternatives and missing-line details.
