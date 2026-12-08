"""#868 diagnosis script (re-runnable, read-only against the live cjena DB).

Run from the repo root:
    CJENA_REQUIRE_DB=1 uv run --frozen python evidence/searchfold-868/diagnose_fold.py

It connects as cjena_ro (SELECT-only) to the live cjena DB and:
  1. folds the issue's literal repro strings and the mis-encodings they
     actually contained;
  2. exhaustively checks, for every one of the 6,791 register towns, that
     cjena.f_unaccent(lower(upper(name))) == name_norm (the #868 question:
     is the stored fold reachable from an all-uppercase query?);
  3. checks the whitespace dead-end (q='Čepin ' -> 0 rows).
The ro password is decrypted via sudo systemd-creds, same as
tests/conftest.py; it is never printed.
"""

import asyncio
import subprocess

import asyncpg


def _ro_dsn(database: str) -> str:
    pw = subprocess.run(
        ["sudo", "-n", "systemd-creds", "decrypt", "/etc/cjena/ro-db-password.cred"],
        capture_output=True,
        text=True,
        timeout=15,
        check=True,
    ).stdout.strip()
    assert pw, "empty ro password"
    return f"postgresql://cjena_ro:{pw}@127.0.0.1:5432/{database}"


async def main() -> None:
    dsn = _ro_dsn("cjena")
    print("connecting read-only to: cjena (dsn password redacted)")
    conn = await asyncpg.connect(dsn)
    try:
        # 1. the issue's literal strings and what they really decode to
        print("\n== issue literal repro strings ==")
        from urllib.parse import unquote

        for enc in ("%C4%8CPIN", "%C4%8CEPIN", "%C8%8CA"):
            # percent-decode: well-formed %XX triples are bytes; the rest
            # is literal ASCII (that is where the E went missing).
            decoded = unquote(enc)
            print(
                f"  {enc:14} decodes to {decoded!r} "
                f"(codepoints {[hex(ord(c)) for c in decoded]})"
            )
        print("  -> %C4%8CPIN is ČPIN (U+010C + 'PIN'): the E is MISSING.")
        print("  -> %C8%8CA is U+020C (O with double grave), not Č (U+010C).")
        print("  Both are client-side mis-encodings, not fold gaps.")

        # 2. fold correctness for the issue's inputs
        print("\n== fold of issue inputs ==")
        rows = await conn.fetch(
            "SELECT q, cjena.f_unaccent(lower(q)) AS f FROM "
            "(VALUES ('ČEPIN'),('ČEPINSK'),('ČEP'),('Č'),('ŠIBENIK'),"
            "('ĐAKOVO'),('CEPIN'),('Čepin'),('POPOVAČA')) v(q)"
        )
        for r in rows:
            print(f"  {r['q']!r:12} -> {r['f']!r}")

        # 3. exhaustive: every register town, uppercase-folded
        print("\n== exhaustive uppercase-fold check over cjena.towns ==")
        towns = await conn.fetch("SELECT name, name_norm FROM cjena.towns")
        uppers = [t["name"].upper() for t in towns]
        folded = await conn.fetch(
            "SELECT q, cjena.f_unaccent(lower(q)) AS f FROM "
            "(SELECT unnest($1::text[]) AS q) v",
            uppers,
        )
        fmap = {r["q"]: r["f"] for r in folded}
        mism = [t for t, u in zip(towns, uppers) if fmap[u] != t["name_norm"]]
        print(f"  towns checked: {len(towns)}")
        print(f"  uppercase-fold mismatches vs stored name_norm: {len(mism)}")
        for t in mism[:10]:
            print(
                f"    {t['name']!r} -> {fmap[t['name'].upper()]!r} "
                f"!= {t['name_norm']!r}"
            )

        # 4. the real dead-end: whitespace
        print("\n== whitespace dead-end (the real server-side bug) ==")
        for q in ("ČEPIN", "ČEPIN ", " ČEPIN", "cepin ", "   "):
            f = await conn.fetchval("SELECT cjena.f_unaccent(lower($1))", q)
            n = await conn.fetchval(
                "SELECT count(*) FROM cjena.towns "
                "WHERE name_norm LIKE '%' || $1 || '%'",
                f,
            )
            print(f"  q={q!r:10} folded={f!r:12} LIKE matches={n}")
    finally:
        await conn.close()


if __name__ == "__main__":
    asyncio.run(main())
