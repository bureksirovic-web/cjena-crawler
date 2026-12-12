"""Honest live-data demonstration for cjena-hr issue #104 — READ ONLY (cjena_ro).

Measures the live database's current depth and runs the PURE classifier
(``service.price_flags.classify_akcija``) on real akcija rows. Measured
2026-12-07 (this script): the live database holds ONE price_date
(2026-12-06), so own-history depth is 0 earlier days everywhere and every
comparison that needs our own history comes out INSUFFICIENT_HISTORY. No
history is invented.

Measured live fact that shapes the demo: on akcija rows the crawler
currently stores ``regular_price == special_price`` (902,029 such rows;
zero rows where they differ). The in-row rule (special >= regular => no
discount) therefore dominates, and every live akcija row classifies
NOT_GENUINE. GENUINE and INSUFFICIENT_HISTORY verdicts are exercised by
the synthetic unit tests in tests/test_price_flags.py, because a single-date
live DB cannot prove them without fabricating history.

Run from the repo root (rig-local, read-only; SELECTs only, no cjena writes):

    PYTHONPATH=. uv run --frozen python evidence/price-flags/live_demo.py <db> [--allow-live]

The target database is REQUIRED and never defaults to live (fleet rule from
incident hr#1528, issue hr#1541): pass a plain database name explicitly; the
live ``cjena`` additionally requires the explicit ``--allow-live`` opt-in.
Any guard failure exits 2 with a FATAL message BEFORE any credential
decryption or connection (mirrors ops/check_fn_resolution.sh in cjena-hr).

DSN resolution (never written to any file): env ``CJENA_RO_DSN``, else
``/etc/cjena/ro-db-password.cred`` decrypted in-memory via
``sudo -n systemd-creds`` (same pattern as tests/conftest.py). The DSN is
never printed; when an env DSN appears in a FATAL message its password is
redacted. The env DSN's database target must equal the gated DB (Luna FIX
on PR #412): a mismatch, a live ``cjena`` target without ``--allow-live``,
or an unprovable target fails closed with exit 2 — the env bypass can no
longer connect to a different database than the one the gate validated.
The env DSN's HOST is proven local too (Luna FIX round, head 453a2368):
only 127.0.0.1, localhost, ::1, an empty host (unix-socket default) or a
unix-socket path are approved; a remote host fails closed with exit 2.
"""

from __future__ import annotations

import asyncio
import os
import re
import subprocess
import sys
from urllib.parse import quote, unquote

import asyncpg

from service.price_flags import PriceRow, Verdict, classify_akcija

CRED_FILE = "/etc/cjena/ro-db-password.cred"
SAMPLE_LIMIT = 5

# Fail-closed DB gate (issue hr#1541, incident hr#1528 fleet rule): the target
# database is REQUIRED (never defaults to live) and the live `cjena` is opt-in
# via --allow-live — the same contract as ops/check_fn_resolution.sh in
# cjena-hr. Every guard failure exits 2 before any credential decryption or
# connection.
USAGE = (
    "usage: PYTHONPATH=. uv run --frozen python "
    "evidence/price-flags/live_demo.py <db> [--allow-live]"
)
_PLAIN_DB_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


def _require_db(argv: list[str]) -> str:
    """Parse argv under the fail-closed DB gate; return the target DB name."""
    allow_live = False
    db: str | None = None
    for a in argv:
        if a == "--allow-live":
            if allow_live:
                # Luna FIX round on PR #412 (head 6a4dd37): a repeated opt-in
                # flag is ambiguous; reject it like any other extra argument
                # (fail closed, exit 2).
                print(
                    f"FATAL: --allow-live given twice: duplicate opt-in flags "
                    f"are ambiguous (pass it at most once).\n{USAGE}",
                    file=sys.stderr,
                )
                raise SystemExit(2)
            allow_live = True
        elif a in ("-h", "--help"):
            print(USAGE)
            raise SystemExit(0)
        elif a.startswith("-"):
            print(f"FATAL: unknown option: {a}\n{USAGE}", file=sys.stderr)
            raise SystemExit(2)
        elif db is None:
            db = a
        else:
            print(f"FATAL: unexpected extra argument: {a}\n{USAGE}", file=sys.stderr)
            raise SystemExit(2)
    if db is None:
        print(
            f"FATAL: a target database is required (never defaults to live).\n{USAGE}",
            file=sys.stderr,
        )
        raise SystemExit(2)
    if not _PLAIN_DB_RE.fullmatch(db):
        # A conninfo/URI-style target can hide the real database behind a
        # libpq keyword; refuse it (fail closed) and require a plain name.
        print(
            f"FATAL: '{db}' is not a plain database name — a conninfo/URI "
            "target can hide the real database, so it is refused (fail "
            "closed). Pass a plain name such as cjena_scratchdb_1.\n"
            f"{USAGE}",
            file=sys.stderr,
        )
        raise SystemExit(2)
    if db == "cjena" and not allow_live:
        print(
            f"FATAL: '{db}' is the live database. This demo is read-only "
            "(cjena_ro, SELECT-only), but live access is opt-in per the "
            "fleet rule (incident hr#1528). Re-run with --allow-live to "
            f"opt in, or point it at a scratch/staging DB.\n{USAGE}",
            file=sys.stderr,
        )
        raise SystemExit(2)
    if allow_live and db != "cjena":
        # The opt-in applies to production only (hr#1541 contract, same rule
        # as scripts/check_accuracy.py in cjena-hr).
        print(
            f"FATAL: --allow-live applies only to the live database "
            f"'cjena' (got '{db}'); drop the flag, or re-run it with "
            f"--allow-live against 'cjena'.\n{USAGE}",
            file=sys.stderr,
        )
        raise SystemExit(2)
    return db


def _redact_dsn(dsn: str) -> str:
    """Hide the password so a DSN is safe to put in a FATAL message.

    Mirrors the redaction approach in evidence/adapter-emmezeta/scratch-import.py
    (userinfo -> ``user:<redacted>@host``), hardened three ways: the host part
    is split on the LAST ``@`` (the password itself may contain one), a
    conninfo ``password=`` token is redacted too, and — Luna FIX round on PR
    #412 (head b2bf7b5e) — a ``password=`` token in a URI QUERY STRING
    (``?password=...``) is redacted as well. The query string is split off at
    the FIRST ``?`` before the userinfo redaction, so an ``@`` inside a query
    password can no longer pollute the last-``@`` split; the same
    ``password=`` redaction then applies to the query portion.
    """
    _pw_token = r"password=(?:'[^']*'|[^ ]+)"
    if "://" in dsn:
        scheme, rest = dsn.split("://", 1)
        # Split off the query string FIRST: userinfo lives in the authority
        # (before the first '/'), and a query may contain '@' (e.g. a
        # password carrying one), which would break the last-'@' split.
        base, qsep, query = rest.partition("?")
        if "@" in base:
            creds, host = base.rsplit("@", 1)
            user = creds.split(":", 1)[0]
            base = f"{user}:<redacted>@{host}"
        out = f"{scheme}://{base}"
        if qsep:
            # Redact a password in the query string too (conservative: the
            # same token pattern as the conninfo redaction; over-redacting
            # is the safe direction).
            out += "?" + re.sub(_pw_token, "password=<redacted>", query)
        return out
    return re.sub(_pw_token, "password=<redacted>", dsn)


def _conninfo_dbname(dsn: str) -> str | None:
    """Extract an unambiguous dbname from a libpq conninfo string, or None.

    Fail-closed scanner, validated against libpq 18's ``PQconninfoParse``
    (measured offline). A conninfo is a sequence of ``keyword=value`` tokens
    separated by whitespace; a value is either single-quoted (a doubled quote
    inside is an ERROR, so quoting is exact and ``''`` is refused) or unquoted
    (runs to whitespace). On duplicate ``dbname=`` keys libpq uses the LAST
    value, so any duplicate is ambiguous and is refused. A token that is not
    ``keyword=value`` (e.g. a trailing bare word) is a libpq ERROR, so any
    malformed token is refused. An empty ``dbname`` value names no database,
    so it is refused too. Luna FIX round on PR #412 (head 6a4dd37): the
    permitted connection field is ``dbname`` ONLY — any other keyword
    (``host=``, ``port=``, ``service=``, ...) redirects which server libpq
    resolves ``dbname`` against (probe-confirmed: ``dbname=cjena
    host=evil.example`` was accepted while libpq connects to evil.example),
    so the gate cannot prove the target and refuses it. Only a conninfo whose
    SOLE keyword is a single, non-empty, plain ``dbname`` yields a provable
    target; everything else is None (the caller fails closed).
    """
    key_chars = frozenset(
        "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_"
    )
    i, n = 0, len(dsn)
    dbname: str | None = None
    seen = False
    while True:
        while i < n and dsn[i].isspace():
            i += 1
        if i >= n:
            break
        start = i
        while i < n and dsn[i] in key_chars:
            i += 1
        if i == start:
            return None  # token does not begin with a keyword char: malformed
        key = dsn[start:i]
        while i < n and dsn[i].isspace():
            i += 1
        if i >= n or dsn[i] != "=":
            return None  # missing '=': malformed (libpq errors)
        i += 1
        while i < n and dsn[i].isspace():
            i += 1
        if i < n and dsn[i] == "'":
            i += 1
            vstart = i
            while i < n and dsn[i] != "'":
                i += 1
            if i >= n:
                return None  # unterminated quote: malformed
            val = dsn[vstart:i]
            i += 1  # consume the closing quote
            if i < n and not dsn[i].isspace():
                return None  # trailing junk after a quoted value: malformed
        else:
            vstart = i
            while i < n and not dsn[i].isspace():
                i += 1
            val = dsn[vstart:i]
        if key != "dbname":
            # Luna FIX round on PR #412 (head 6a4dd37): host/port/service (or
            # any other keyword) redirects which server libpq resolves the
            # target against, so the dbname alone no longer proves the
            # effective target — refuse the whole conninfo (fail closed).
            return None
        if seen:
            return None  # duplicate dbname: ambiguous (fail closed)
        seen = True
        dbname = val
    if not seen or not dbname:
        return None  # no dbname, or an empty one: unprovable
    return dbname if _PLAIN_DB_RE.fullmatch(dbname) else None


def _dsn_database(dsn: str) -> str | None:
    """Return the database name a CJENA_RO_DSN targets, or None if unprovable.

    Understands the two DSN shapes this repo documents: a ``postgresql://``
    (or ``postgres://``) URI — the database is its path segment — and a libpq
    conninfo carrying ``dbname=``. Everything else yields None: the caller
    fails closed, because an unprovable target could hide any database, live
    included (same doctrine as the plain-name rule for the argv target).

    Hardened per Luna FIX on PR #412 (measured against libpq 18 and asyncpg
    0.30, offline): a URI query string is refused because the consumers
    DISAGREE on what it does — libpq lets ``?dbname=`` override the path and
    ``?options=`` pass server GUCs, while asyncpg ignores ``?dbname`` and
    treats leftover keys as server settings — so a query makes the target
    unprovable. The URI path is percent-decoded (both consumers decode it)
    before the plain-identifier check. Conninfo duplicates, quoting anomalies
    and malformed tokens are refused by ``_conninfo_dbname``.
    """
    for scheme in ("postgresql://", "postgres://"):
        if dsn.startswith(scheme):
            rest = dsn[len(scheme) :]
            # A non-empty URI query is unprovable: libpq and asyncpg disagree
            # on its meaning (measured), so refuse it (fail closed). An empty
            # query ('db?') is harmless and allowed.
            pathpart, qsep, query = rest.partition("?")
            if qsep and query:
                return None
            # The database is the path segment: everything after the FIRST '/'.
            # Userinfo sits before it, so a '@' in the password never pollutes
            # the path (no last-'@' splitting is needed here).
            slash = pathpart.find("/")
            if slash < 0:
                # No path: the target defaults to the user's name, i.e. hidden.
                return None
            # Both libpq and asyncpg percent-decode the URI path.
            db = unquote(pathpart[slash + 1 :])
            return db if _PLAIN_DB_RE.fullmatch(db) else None
    return _conninfo_dbname(dsn)


# Approved local hosts for a CJENA_RO_DSN URI (Luna FIX round on PR #412,
# head 453a2368): the env DSN was validated only by its database target, so
# ``postgresql://cjena_ro:pw@evil.example:5432/...`` was accepted and sent
# the cjena_ro credentials to an arbitrary remote host. Only these hosts are
# approved: the IPv4/IPv6 loopbacks and ``localhost``, an empty/absent host
# (libpq defaults to a unix socket), or a unix-socket path (starts with
# '/'). Anything else is refused fail-closed.
_APPROVED_HOSTS = frozenset(("127.0.0.1", "localhost", "::1"))


def _dsn_host(env: str) -> str | None:
    """Return the host component of a URI DSN, or None if it is not a URI.

    Luna FIX round on PR #412: ``_dsn_database`` proves the DATABASE target
    but ignores the host, so a URI DSN could point the cjena_ro credentials
    at an arbitrary remote host. This extracts the host the way the consumers
    parse the authority: userinfo is everything before the LAST '@', then a
    numeric port is split off (bracketed IPv6 literals ``[::1]`` handled).

    Fail-closed contract: for a URI the return value is either an approved
    local host / empty string (unix-socket default) / unix-socket path, or a
    string the caller refuses (a remote host or a malformed authority — the
    raw text is returned so the FATAL message can name it). A non-URI DSN
    (conninfo) yields None: ``_conninfo_dbname`` already refuses any keyword
    other than ``dbname``, so a conninfo DSN carries no host at all.
    """
    for scheme in ("postgresql://", "postgres://"):
        if not env.startswith(scheme):
            continue
        rest = env[len(scheme) :]
        # The authority runs to the first '/' or '?'.
        authority = rest.split("/", 1)[0].split("?", 1)[0]
        # Userinfo is everything before the LAST '@' of the authority.
        host = authority.rsplit("@", 1)[-1]
        if not host:
            return ""  # absent host: libpq unix-socket default
        if host.startswith("["):
            # Bracketed IPv6 literal: [::1] or [::1]:port.
            close = host.find("]")
            if close < 0:
                return host  # unterminated bracket: malformed, refuse
            tail = host[close + 1 :]
            if tail and (not tail.startswith(":") or not tail[1:].isdigit()):
                return host  # junk or a malformed port after the bracket
            return host[1:close]
        # Unbracketed host: try it as-is, then with a numeric port split off
        # at the last ':' (an unbracketed IPv6 literal such as ::1 has no
        # port to split; the as-is check accepts it). Percent-decoded forms
        # are accepted too (a unix-socket path may be percent-encoded).
        candidates = [host]
        if ":" in host:
            head, _, port = host.rpartition(":")
            if port.isdigit():
                candidates.append(head)
        for c in candidates:
            for form in (c, unquote(c)):
                if form in _APPROVED_HOSTS or form.startswith("/"):
                    return form
        return host  # not provably local: refuse
    return None  # not a URI (conninfo): no host keyword possible


def _validate_env_dsn(env: str, db: str, allow_live: bool) -> None:
    """Fail closed unless CJENA_RO_DSN targets exactly the gated DB (hr#1541).

    Luna FIX on PR #412: the env bypass used to return ANY DSN, so
    ``CJENA_RO_DSN=.../cjena`` plus a scratch argv target would connect to
    the live database without ``--allow-live``. The env DSN's target is now
    proven to equal the gated DB; a live target keeps the ``--allow-live``
    opt-in contract, and an unprovable target is refused. The env DSN's HOST
    is proven local too (Luna FIX round, head 453a2368): a remote host would
    send the cjena_ro credentials to an arbitrary server.
    """
    target = _dsn_database(env)
    if target is None:
        print(
            f"FATAL: CJENA_RO_DSN ({_redact_dsn(env)}) names no database "
            f"target the gate can validate — expected a postgresql:// URI "
            f"whose path is '{db}', or a conninfo with dbname={db}. Refused "
            f"(fail closed, hr#1541).\n{USAGE}",
            file=sys.stderr,
        )
        raise SystemExit(2)
    if target != db:
        hint = ""
        if target == "cjena":
            hint = (
                " The env DSN targets the LIVE database, which additionally "
                "requires --allow-live (fleet rule, incident hr#1528)."
            )
        print(
            f"FATAL: CJENA_RO_DSN targets database '{target}', but the gated "
            f"target is '{db}' — the env DSN would bypass the fail-closed "
            f"gate (hr#1541). Unset CJENA_RO_DSN, or re-run with a DSN "
            f"targeting '{db}' (redacted: {_redact_dsn(env)}).{hint}\n{USAGE}",
            file=sys.stderr,
        )
        raise SystemExit(2)
    # Luna FIX round on PR #412 (head 453a2368): the env DSN's HOST is proven
    # local too. A URI DSN with a remote host would send the cjena_ro
    # credentials to an arbitrary server even when the database target is the
    # gated one; an empty host (unix-socket default) and unix-socket paths
    # are approved, anything else is refused fail-closed. Conninfo DSNs carry
    # no host (``_conninfo_dbname`` refuses every keyword other than dbname).
    host = _dsn_host(env)
    if (
        host is not None
        and host
        and host not in _APPROVED_HOSTS
        and not host.startswith("/")
    ):
        print(
            f"FATAL: CJENA_RO_DSN targets remote host '{host}', but only "
            f"local hosts are approved (127.0.0.1, localhost, ::1, or a "
            f"unix-socket path) — the env DSN would send the cjena_ro "
            f"credentials to an arbitrary remote host (hr#1541). Refused "
            f"(fail closed). Unset CJENA_RO_DSN, or re-run with a local "
            f"host (redacted: {_redact_dsn(env)}).\n{USAGE}",
            file=sys.stderr,
        )
        raise SystemExit(2)
    if target == "cjena" and not allow_live:
        # Defensive: _require_db already refuses 'cjena' without the opt-in,
        # so this is unreachable today — but the env path states the live
        # contract too, so a future refactor of the argv guard cannot quietly
        # drop the opt-in requirement.
        print(
            f"FATAL: CJENA_RO_DSN targets the live database 'cjena' without "
            f"--allow-live — live access is opt-in per the fleet rule "
            f"(incident hr#1528). Re-run with --allow-live, or unset "
            f"CJENA_RO_DSN.\n{USAGE}",
            file=sys.stderr,
        )
        raise SystemExit(2)


def resolve_ro_dsn(argv: list[str]) -> str:
    """Return a cjena_ro DSN for the gated DB, from env or the credential.

    ``argv`` must carry the explicit target database (fail-closed gate,
    hr#1541); the guard fires before the env bypass or any credential I/O.
    The env DSN, when set, is validated against the gated DB (Luna FIX on
    PR #412): its target must equal the gated DB, or the run fails closed.
    """
    db = _require_db(argv)
    env = os.environ.get("CJENA_RO_DSN")
    if env:
        _validate_env_dsn(env, db, "--allow-live" in argv)
        return env
    proc = subprocess.run(  # noqa: S603
        ["sudo", "-n", "systemd-creds", "decrypt", CRED_FILE],
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(
            f"cannot decrypt {CRED_FILE}: {proc.stderr.decode().strip()}; "
            "set CJENA_RO_DSN instead"
        )
    password = proc.stdout.decode().strip()
    # Percent-encode the password: reserved URI characters (@ / ? #) would
    # otherwise break asyncpg's URI parse (measured), and the encoded form
    # round-trips to the exact password (Luna FIX on PR #412).
    return f"postgresql://cjena_ro:{quote(password, safe='')}@127.0.0.1:5432/{db}"


async def measure_depth(conn: asyncpg.Connection) -> None:
    """Quote the measured state of the live database (read-only)."""
    row = await conn.fetchrow(
        "SELECT count(*) AS rows, count(DISTINCT price_date) AS days, "
        "min(price_date) AS first_day, max(price_date) AS last_day "
        "FROM prices"
    )
    chain_row = await conn.fetchrow(
        "SELECT count(*) AS rows, count(DISTINCT price_date) AS days FROM chain_prices"
    )
    print(
        f"prices: {row['rows']} rows, {row['days']} distinct price_date "
        f"({row['first_day']} .. {row['last_day']})"
    )
    print(
        f"chain_prices: {chain_row['rows']} rows, "
        f"{chain_row['days']} distinct price_date"
    )
    depth = await conn.fetchval(
        "SELECT count(DISTINCT price_date) FROM prices "
        "WHERE price_date < (SELECT max(price_date) FROM prices)"
    )
    print(f"own-history depth before the latest date: {depth} day(s)")
    if depth == 0:
        print(
            "NOTE: single-date database — today-only comparisons that need "
            "our own history are labelled insufficient-history (no history "
            "invented)."
        )


async def measure_akcija_shape(conn: asyncpg.Connection) -> None:
    """Quote the measured regular-vs-special shape of live akcija rows."""
    akcij = "special_sale_type ILIKE '%akcij%'"
    same = await conn.fetchval(
        f"SELECT count(*) FROM prices WHERE {akcij} "
        "AND special_price IS NOT NULL AND regular_price IS NOT NULL "
        "AND special_price = regular_price"
    )
    below = await conn.fetchval(
        f"SELECT count(*) FROM prices WHERE {akcij} "
        "AND special_price IS NOT NULL AND regular_price IS NOT NULL "
        "AND special_price < regular_price"
    )
    above = await conn.fetchval(
        f"SELECT count(*) FROM prices WHERE {akcij} "
        "AND special_price IS NOT NULL AND regular_price IS NOT NULL "
        "AND special_price > regular_price"
    )
    print(
        f"akcija rows: regular==special {same}, special<regular {below}, "
        f"special>regular {above}"
    )
    if below == 0 and above == 0 and same > 0:
        print(
            "MEASURED: every live akcija row carries regular==special, so the "
            "in-row rule (no discount vs the row's own regular price) decides "
            "all of them; best_price_30/history verdicts need data the "
            "single-date DB does not have yet."
        )


async def demo_rows(conn: asyncpg.Connection) -> None:
    """Classify a deterministic sample of real akcija rows with the pure module.

    Ordering is deterministic (chain_product_id, store_id), not random, so
    the evidence is reproducible.
    """
    rows = await conn.fetch(
        "SELECT chain_product_id, store_id, regular_price, special_price, "
        "best_price_30, special_sale_type, price_date "
        "FROM prices "
        "WHERE special_price IS NOT NULL AND special_sale_type ILIKE '%akcij%' "
        "ORDER BY chain_product_id, store_id "
        "LIMIT $1",
        SAMPLE_LIMIT,
    )
    print(f"\nclassifying a deterministic sample of {len(rows)} akcija rows:\n")
    verdicts: dict[Verdict, int] = {}
    for r in rows:
        row = PriceRow(
            price_date=r["price_date"],
            regular_price=r["regular_price"],
            special_price=r["special_price"],
            best_price_30=r["best_price_30"],
        )
        # Our own history for this chain product: with the single-date live
        # DB these are all same-day rows, which the classifier correctly
        # excludes as one observation (history_days stays 0).
        result = classify_akcija(row, ())
        verdicts[result.verdict] = verdicts.get(result.verdict, 0) + 1
        print(
            f"chain_product={r['chain_product_id']} store={r['store_id']} "
            f"sale_type={r['special_sale_type']!r} regular={r['regular_price']} "
            f"special={r['special_price']} best_price_30={r['best_price_30']}\n"
            f"  -> {result.explain()}\n"
        )
    print("verdict summary:", {v.value: n for v, n in sorted(verdicts.items())})


async def main(argv: list[str]) -> None:
    dsn = resolve_ro_dsn(argv)
    conn = await asyncpg.connect(dsn=dsn, timeout=10)
    try:
        print(
            "LIVE DEMO (read-only, cjena_ro) — measured values, no invented history\n"
        )
        await measure_depth(conn)
        await measure_akcija_shape(conn)
        await demo_rows(conn)
    finally:
        await conn.close()


if __name__ == "__main__":
    # SystemExit(2) from the DB gate propagates through asyncio.run: the
    # script fails closed before any connection (hr#1541).
    asyncio.run(main(sys.argv[1:]))
    sys.exit(0)
