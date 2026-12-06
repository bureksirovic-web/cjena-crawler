"""Issue #56 (defect 1): the search-query length floor.

Measured on cjena_api_test (155,588 chain_products rows, PostgreSQL 18.6,
pg_trgm 1.6), with EXPLAIN (ANALYZE, BUFFERS) replicating the asyncpg query
shape exactly (see search-perf-report.md and scratch/search-perf/):

  - substring 'e'  (1 char): the trigram GIN index cannot filter a pattern
    shorter than 3 chars; the bitmap index scan returns 100% of the table
    (155,588 rows) and the request takes 1377 ms (generic plan) or 567 ms
    (custom plan, parallel seq scan).
  - substring 'ml' (2 chars): 625 ms, same degeneration.
  - fuzzy 'a' / 'e' / 'ml': 0 matches after 70-290 ms of candidate extraction
    (similarity to a <3-char string can never reach the 0.3 threshold).
  - queries >= 3 chars ('mlijeko', 'ano'): the index IS used in both plan
    modes (custom and generic), 8-41 ms. The floor does not touch these.

So the public endpoint must reject queries whose trimmed length is < 3 with
HTTP 422 before any DB work happens. Unchanged behaviors this file also
pins: whitespace-only q keeps the legacy empty-200 response, empty q keeps
the FastAPI min_length=1 validation 422, and realistic queries keep working.
"""

from __future__ import annotations


def test_two_char_query_rejected(client):
    """The measured DoS case: 1-2 char queries degenerate the trigram index."""
    for params in ({"q": "ab"}, {"q": "ab", "fuzzy": "false"}):
        r = client.get("/v2/search/", params=params)
        assert r.status_code == 422, (
            f"q={params['q']!r} fuzzy={params.get('fuzzy')}: expected 422 "
            f"(trigram floor), got {r.status_code} — short queries must not "
            f"reach the DB (measured 0.6-1.5 s per request)"
        )


def test_padded_short_query_rejected(client):
    """The floor applies to the TRIMMED length: ' a ' is a 1-char query."""
    r = client.get("/v2/search/", params={"q": " a "})
    assert r.status_code == 422


def test_three_char_query_accepted(client):
    """The floor must not over-reject: 3 chars is the trigram minimum."""
    r = client.get("/v2/search/", params={"q": "abc"})
    assert r.status_code == 200


def test_whitespace_only_query_still_empty_200(client):
    """Pre-existing behavior: whitespace-only q returns an empty 200."""
    r = client.get("/v2/search/", params={"q": "   "})
    assert r.status_code == 200
    assert r.json()["products"] == []


def test_empty_query_still_validation_422(client):
    """Pre-existing behavior: empty q fails FastAPI min_length=1 validation."""
    r = client.get("/v2/search/", params={"q": ""})
    assert r.status_code == 422


def test_realistic_query_unaffected(client):
    """Regression guard: the common case ('mlijeko') keeps returning products."""
    r = client.get("/v2/search/", params={"q": "mlijeko", "limit": 5})
    assert r.status_code == 200
    assert r.json()["products"], "search for 'mlijeko' returned nothing"
