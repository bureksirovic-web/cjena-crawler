# Issue #92 measurement: Cloudflare 403 on the Intersport API

Date: 2026-12-08 (during the adapter-intersport lane, cjena-hr#543)

- Rig IP: `POST https://www.intersport.hr/api/intersport/shared/Api/fetchPriceLists`
  with body `{}` -> HTTP 200.
- GitHub Actions runner IP (CI): same request -> HTTP 403, response header
  `server: cloudflare` (challenge page, not a rate-limit body).
- Minutes apart, same request, different client IPs, different outcomes:
  the 403 is an intermittent Cloudflare challenge, not a ban.

Fix applied (Pevex precedent, crawler/store/pevex.py):
- `BLOCKED_STATUS = frozenset()` — no status ends the chain as a ban.
- `RETRY_STATUS = frozenset({408, 425, 429, 403})` — a 403 is retried with
  ordinary backoff; a sustained 403 exhausts MAX_RETRIES and fails the chain
  with the last status.

Tests: tests/crawler/store/test_intersport.py — 3 new tests pin the
attributes and the retry path (challenge-403 retried then succeeds;
sustained 403 raises HTTPStatusError, not CrawlerBlocked).
