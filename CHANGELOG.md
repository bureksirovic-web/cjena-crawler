# Changelog

## [Unreleased]

- CI now collects and runs the crawl-completeness unit tests: the test file was renamed from `ops/crawl-completeness.test.py` (never collected: `testpaths` covered only `tests/` and the hyphenated name matched no `python_files` pattern) to `ops/test_crawl_completeness.py`, and `ops` was added to pytest `testpaths` (#148). The module under test, `ops/crawl-completeness.py`, is unchanged.
- Basket-line comparison supports a town radius, searches each retailer's bounded candidate set, and prices comparable canonical packs with per-line alternatives and missing-line details.
- Default to an empty CORS allowlist and require explicit origins for cross-origin access.
- Set `PUBLIC_MODE=1` on the public API to omit `/v0`, `/v1`, and their database pool. Legacy deployments can leave it unset. Bound the legacy authentication cache and limit registration to five attempts per IP per hour, with generic database failure responses.
- Rate limiting uses a valid `CF-Connecting-IP` with `TRUST_CF_IP=1`, then a valid `X-Cjena-Client-IP` from a loopback socket with `TRUST_CLIENT_IP_HEADER=1` (opt-in, default off), then the rightmost `X-Forwarded-For` IP with `TRUST_X_FORWARDED_FOR=1`, falling back to the socket peer. IPv6 clients are keyed by their /64 prefix (IPv4 stays exact), and the rate-limit key map is bounded by eviction: a full map drops the coldest key, never rejects a fresh one. Keep the API on loopback behind the server-side web proxy. The proxy must set `X-Cjena-Client-IP` from its trusted edge input and discard any browser-supplied value. Enable the trust flags only when the immediate proxy controls the corresponding header. Use `python -m service.main` or pass `--no-proxy-headers` to Uvicorn so the API receives the unmodified socket peer. The rate limits are per worker.
- Treat a missing effective price as an unavailable basket item and keep retailer pseudo-EANs when planning a basket.
