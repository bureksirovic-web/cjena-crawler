"""Per-IP sliding-window rate limiter for the public v2 API (Cjena.hr addition).

Why: every v2 endpoint is unauthenticated and several can return large result
sets (product list, history, search). plan-v2 §11 lists "rate limits" as a
required control for public endpoints; this is the in-process implementation —
no new dependency (the rig rule: `uv run --frozen`, lockfile untouched).

Design notes / limits of this implementation (threat sketch §"abuse paths"):
- Sliding window over a per-key deque of monotonic timestamps. Exact within
  the window, O(hits) per check, memory bounded by `max_keys` (oldest keys are
  evicted) and by the window itself (stale deques are pruned).
- Single-process only. The MVP serves one uvicorn process on one host; if the
  API is ever scaled to N workers, the effective limit becomes N×this value or
  the limiter must move to Redis/the edge (Caddy `rate_limit` plugin).
- Client identity is `request.client.host`. Behind Caddy/CDN the real client
  IP arrives in X-Forwarded-For; honouring it is opt-in via
  TRUST_X_FORWARDED_FOR=1 (default off, so a direct binder cannot spoof the
  header to shard their budget). The edge proxy must be configured to SET
  X-Forwarded-For and reject client-supplied values on direct binds.
"""

from __future__ import annotations

import logging
import time
from collections import deque

# Issue #60 (HTTP-side logging): a denial must leave a record, or the limiter
# is invisible — you cannot tell whether it is working, over-firing, or
# catching abuse nobody knows about. One WARNING per denied request; the
# message carries the client key, the window occupancy, the budget and the
# retry-after. Destination is the standard logging tree: under the serving
# unit this lands in journald (bounded by SystemMaxUse/MaxRetentionSec —
# see http-logging-report.md for the volume/retention plan).
#
# Credential rule: the ONLY identity the limiter ever sees is the client key
# (request.client.host, or the X-Forwarded-For value when explicitly trusted).
# The Authorization header never reaches this module, so no api_key can enter
# this log by construction. The client key IS an IP → personal data under
# GDPR (auth-threat-report §4.5): the retention decision covers it.
logger = logging.getLogger("service.ratelimit")


class SlidingWindowRateLimiter:
    def __init__(
        self,
        max_requests: int,
        window_seconds: float = 60.0,
        max_keys: int = 65_536,
        clock=time.monotonic,
    ) -> None:
        self.max_requests = max_requests
        self.window_seconds = window_seconds
        self.max_keys = max_keys
        self._clock = clock
        self._hits: dict[str, deque[float]] = {}

    def allow(self, key: str, now: float | None = None) -> tuple[bool, float]:
        """Record a hit for `key`. Returns (allowed, retry_after_seconds)."""
        now = now if now is not None else self._clock()
        cutoff = now - self.window_seconds

        dq = self._hits.get(key)
        if dq is None:
            if len(self._hits) >= self.max_keys:
                # Evict the key with the oldest last-hit to bound memory.
                oldest_key = min(self._hits, key=lambda k: self._hits[k][-1])
                del self._hits[oldest_key]
            dq = deque()
            self._hits[key] = dq

        while dq and dq[0] <= cutoff:
            dq.popleft()

        if len(dq) >= self.max_requests:
            retry_after = dq[0] + self.window_seconds - now
            # Issue #60: make every denial visible. Additive only — the
            # return values above/below are unchanged, so limiter semantics
            # (#56's territory) are untouched.
            logger.warning(
                "rate_limit_denial key=%s window_hits=%d max_requests=%d "
                "retry_after=%.1fs",
                key,
                len(dq),
                self.max_requests,
                retry_after,
            )
            return False, max(retry_after, 0.0)

        dq.append(now)
        return True, 0.0

    def reset(self) -> None:
        self._hits.clear()
