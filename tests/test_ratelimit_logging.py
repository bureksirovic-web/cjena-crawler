"""429 observability tests (issue #60 item 2, lane http-logging).

A denied request must leave a log record — without it the limiter is
invisible: you cannot tell whether it is working, over-firing, or catching
abuse nobody knows about. These tests pin:

1. every denial emits exactly one WARNING record carrying the client key,
   the window occupancy, the budget and the retry-after;
2. allowed requests emit NOTHING (a log that grows on every request is a
   volume problem, not observability);
3. the record contains no credential-shaped secret — the limiter only ever
   sees the client key (IP), the Authorization header never reaches this
   module, so an api_key cannot enter this log by construction;
4. the change is ADDITIVE: allow()'s return values are untouched (#56 owns
   the algorithm; this lane owns only the logging).

Run (from fork/): no DB needed —
    uv run --frozen pytest tests/test_ratelimit_logging.py -v
"""

from __future__ import annotations

import logging

from service.ratelimit import SlidingWindowRateLimiter

LOGGER_NAME = "service.ratelimit"


def _denial_records(caplog) -> list[str]:
    return [
        r.getMessage()
        for r in caplog.records
        if r.name == LOGGER_NAME and r.levelno == logging.WARNING
    ]


def test_denial_emits_one_record_with_key_count_and_retry(caplog):
    """The falsifiable core: a 429 decision leaves a structured record."""
    lim = SlidingWindowRateLimiter(3, window_seconds=60.0)
    with caplog.at_level(logging.WARNING, logger=LOGGER_NAME):
        for _ in range(3):
            assert lim.allow("203.0.113.7", now=100.0)[0]
        ok, retry = lim.allow("203.0.113.7", now=101.0)
    assert ok is False and 0 < retry <= 60.0
    recs = _denial_records(caplog)
    assert len(recs) == 1, recs
    msg = recs[0]
    assert "rate_limit_denial" in msg
    assert "key=203.0.113.7" in msg
    assert "window_hits=3" in msg
    assert "max_requests=3" in msg
    assert f"retry_after={retry:.1f}s" in msg


def test_allowed_requests_emit_no_log(caplog):
    """Volume rule: within-budget traffic is silent; only denials log."""
    lim = SlidingWindowRateLimiter(5, window_seconds=60.0)
    with caplog.at_level(logging.WARNING, logger=LOGGER_NAME):
        for i in range(5):
            assert lim.allow("198.51.100.4", now=100.0 + i)[0]
    assert _denial_records(caplog) == []


def test_denial_record_contains_no_credential(caplog):
    """Logging is where credentials leak. The limiter's only identity input
    is the client key; a bearer token sent alongside the request never
    reaches this module, so it cannot appear in the record. Prove the record
    contains exactly the key value and nothing secret-shaped."""
    fake_secret = "sk-FAKE-SECRET-NOT-A-REAL-KEY-abc123"
    lim = SlidingWindowRateLimiter(1, window_seconds=60.0)
    with caplog.at_level(logging.WARNING, logger=LOGGER_NAME):
        lim.allow("203.0.113.9", now=100.0)
        lim.allow("203.0.113.9", now=101.0)
    recs = _denial_records(caplog)
    assert len(recs) == 1
    msg = recs[0]
    assert fake_secret not in msg
    assert "203.0.113.9" in msg
    # The record is the four documented fields and nothing else.
    assert msg == (
        "rate_limit_denial key=203.0.113.9 window_hits=1 "
        "max_requests=1 retry_after=59.0s"
    ), msg


def test_logging_is_additive_return_values_unchanged(caplog):
    """#56 owns limiter semantics; this lane adds logging only. The same
    sequence must produce the same (allowed, retry_after) results whether
    or not a log handler is attached."""

    def run(with_handler: bool):
        lim = SlidingWindowRateLimiter(2, window_seconds=10.0)
        out = []
        for t in (0.0, 1.0, 2.0, 3.0):
            out.append(lim.allow("ip", now=t))
        return out

    baseline = run(False)
    caplog.clear()  # caplog's handler lives for the whole test; count only
    # the second run's records, so the assertion pins THIS run's emissions.
    with caplog.at_level(logging.WARNING, logger=LOGGER_NAME):
        logged = run(True)
    assert logged == baseline
    assert len(_denial_records(caplog)) == 2  # t=2.0 and t=3.0 denials
