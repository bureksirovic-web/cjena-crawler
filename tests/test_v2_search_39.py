"""Issue bureksirovic-web/cjena-crawler#39 (F08, S2): the v2 substring
search fallback concatenated raw user input into LIKE patterns without
escaping SQL LIKE metacharacters (%, _, \\).

DB-free tests: a recording fake pool is monkeypatched over v2._v2db (the
same pattern as tests/test_v2_akcija_wiring.py::FakeDB), so no seeded
cjena_api_test is needed. PostgreSQL LIKE semantics (with the ESCAPE '\\'
clause the fix adds) are re-implemented locally in `pg_like` so the
matching behaviour can be proven without a database.

service.routers.v2 is imported LAZILY (never at collection time): the
module builds `_limiter = SlidingWindowRateLimiter(settings.v2_rate_limit_per_min)`
at import, and a collection-time import would freeze the default 120/min
limit before conftest's `client` fixture can patch settings — the rest of
the suite would then 429. `_v2()` resets the limiter to the same
test-friendly 100_000/min the conftest client fixture uses.

(a) "50%" matches only rows containing the literal "50%" — not "50"
    followed by any character (the pre-fix behaviour).
(b) "a_b" does not match "axb".
(c) '100\\' / '100"' do not break the query (backslash escaped, query
    still parameterized and executed).
(d) Normal inputs pass through unchanged and search still works.
"""

from __future__ import annotations

import asyncio
import re


def _v2():
    """Lazily import the v2 router module (see module docstring)."""
    import service.routers.v2 as v2
    from service.ratelimit import SlidingWindowRateLimiter

    v2._limiter = SlidingWindowRateLimiter(100_000)
    return v2


# --------------------------------------------------------------------------
# PostgreSQL LIKE semantics, local re-implementation (ESCAPE '\' mode)
# --------------------------------------------------------------------------


def pg_like(pattern: str, text: str) -> bool:
    """True iff PostgreSQL `text LIKE pattern ESCAPE '\\'` would match.

    `%` matches any run of characters, `_` matches exactly one, and a
    backslash escapes the next character (making it literal).
    """
    out: list[str] = []
    i = 0
    while i < len(pattern):
        c = pattern[i]
        if c == "\\" and i + 1 < len(pattern):
            out.append(re.escape(pattern[i + 1]))
            i += 2
        elif c == "%":
            out.append(".*")
            i += 1
        elif c == "_":
            out.append(".")
            i += 1
        else:
            out.append(re.escape(c))
            i += 1
    return re.fullmatch("".join(out), text) is not None


class RecordingDB:
    """Fake read-only pool: records every call, returns canned rows."""

    def __init__(self, rows=None, fetchval_result="folded"):
        self.rows = rows if rows is not None else []
        self.fetchval_result = fetchval_result
        self.calls: list[tuple[str, tuple]] = []

    async def fetch(self, sql, *args, **kwargs):
        self.calls.append((sql, args))
        return [dict(r) for r in self.rows]

    async def fetchrow(self, sql, *args, **kwargs):
        self.calls.append((sql, args))
        return None

    async def fetchval(self, sql, *args, **kwargs):
        self.calls.append((sql, args))
        return self.fetchval_result


def _patch_db(monkeypatch, db):
    _v2()
    import service.routers.v2 as v2

    monkeypatch.setattr(v2, "_v2db", lambda: db)


# --------------------------------------------------------------------------
# (0) The escape helper itself
# --------------------------------------------------------------------------


def test_escape_like_helper():
    v2 = _v2()
    # Escape character first, so its own backslashes are not re-escaped.
    assert v2._escape_like("50%") == "50\\%"
    assert v2._escape_like("a_b") == "a\\_b"
    assert v2._escape_like("100\\") == "100\\\\"
    assert v2._escape_like('100"') == '100"'  # quote is not a LIKE metachar
    assert v2._escape_like("kruh") == "kruh"  # normal input unchanged
    assert v2._escape_like("\\%_") == "\\\\\\%\\_"


# --------------------------------------------------------------------------
# (a) "50%" must not behave as a wildcard
# --------------------------------------------------------------------------


def test_percent_input_does_not_match_wildcard_rows():
    q = "50%"
    escaped = _v2()._escape_like(q)
    # Pre-fix: raw input in the pattern — "500 ml" WRONGLY matched because
    # the user's % became a wildcard.
    assert pg_like("%" + q + "%", "500 ml") is True  # the bug, demonstrated
    # Post-fix: escaped input — only the literal "50%" matches.
    assert pg_like("%" + escaped + "%", "50% OFF") is True
    assert pg_like("%" + escaped + "%", "500 ml") is False
    assert pg_like("%" + escaped + "%", "50%") is True


def test_underscore_input_does_not_match_any_char():
    q = "a_b"
    escaped = _v2()._escape_like(q)
    # Pre-fix: "a_b" matched "axb" via the _ wildcard.
    assert pg_like("%" + q + "%", "axb") is True  # the bug, demonstrated
    # Post-fix: only the literal "a_b" matches.
    assert pg_like("%" + escaped + "%", "a_b") is True
    assert pg_like("%" + escaped + "%", "axb") is False


# --------------------------------------------------------------------------
# (c) backslash / quote input does not break the query
# --------------------------------------------------------------------------


def test_backslash_and_quote_inputs_do_not_break(monkeypatch):
    v2 = _v2()
    db = RecordingDB(rows=[{"product_id": 7, "score": 0.5}])
    _patch_db(monkeypatch, db)
    for q in ("100\\", '100"', "50%_\\"):
        out = asyncio.run(v2._search_matched_product_ids(q, 20, None, False))
        assert out == [(7, 0.5)]
    sql, args = db.calls[-1]
    # The backslash arrives doubled in the parameter; SQL stays parameterized.
    assert args[3] == "50\\%\\_\\\\"  # 50\%\_\\ — every metachar escaped
    assert "ESCAPE" in sql
    # Proof of parameterization: user input never reaches the SQL text.
    assert q not in sql


# --------------------------------------------------------------------------
# SQL shape: escaped param in LIKE, raw param in trigram operator, ESCAPE
# --------------------------------------------------------------------------


def test_search_sql_shape_fuzzy_and_substring(monkeypatch):
    v2 = _v2()
    db = RecordingDB(rows=[])
    _patch_db(monkeypatch, db)
    asyncio.run(v2._search_matched_product_ids("50%", 20, None, fuzzy=True))
    sql, args = db.calls[-1]
    # LIKE branch consumes the ESCAPED input ($4); the % operator keeps raw.
    assert "LIKE '%' || lower(immutable_unaccent($4)) || '%' ESCAPE '\\'" in sql
    assert "% immutable_unaccent($1)" in sql
    assert args == ("50%", None, 20, "50\\%")

    db2 = RecordingDB(rows=[])
    _patch_db(monkeypatch, db2)
    asyncio.run(v2._search_matched_product_ids("a_b", 10, [1, 2], fuzzy=False))
    sql2, args2 = db2.calls[-1]
    assert "LIKE '%' || lower(immutable_unaccent($4)) || '%' ESCAPE '\\'" in sql2
    assert args2 == ("a_b", [1, 2], 10, "a\\_b")


# --------------------------------------------------------------------------
# (d) normal inputs still work end-to-end through the fake
# --------------------------------------------------------------------------


def test_normal_query_still_returns_products(monkeypatch):
    v2 = _v2()
    db = RecordingDB(rows=[{"product_id": 1, "score": 0.9}])
    _patch_db(monkeypatch, db)
    out = asyncio.run(v2._search_matched_product_ids("kruh", 20, None, fuzzy=False))
    assert out == [(1, 0.9)]
    sql, args = db.calls[-1]
    # Normal input: escaped param identical to raw; SQL unchanged in shape.
    assert args[3] == "kruh"
    assert "ESCAPE" in sql


def test_towns_search_escapes_like_input(monkeypatch):
    v2 = _v2()
    db = RecordingDB(rows=[], fetchval_result="a_b")  # fold of the query
    _patch_db(monkeypatch, db)
    out = asyncio.run(v2.search_towns(q="a_b", limit=10))
    assert out == {"towns": []}
    sql, args = db.calls[-1]
    # Equality keeps the raw fold; LIKE operands take the escaped fold.
    assert args == ("a_b", "a\\_b", 10)
    assert sql.count("ESCAPE '\\'") == 2
    assert "name_norm = $1" in sql
