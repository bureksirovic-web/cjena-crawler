"""Fail-closed DB gate on the two read-only evidence scripts (hr#1541).

Incident hr#1528 (S1): a lane ran SQL against the PRODUCTION ``cjena``
database because a script defaulted its DB name to ``cjena``. The fleet rule
(issue hr#1541): ANY script whose default DB name is ``cjena`` must fail
closed — require an explicit DB argument, and refuse ``cjena`` unless an
explicit ``--allow-live`` opt-in is present — mirroring
``ops/check_fn_resolution.sh`` in the hr repo.

Two crawler scripts still defaulted to ``cjena``:

* ``evidence/price-flags/live_demo.py`` (module-level ``LIVE_DB = "cjena"``);
* ``evidence/unit-headline-45/verify_live.py`` (``ro_dsn(db="cjena")``).

Both are READ-ONLY (cjena_ro, SELECT-only) demo/verification scripts. The
contract pinned here:

1. no DB argument            -> SystemExit 2, FATAL "never defaults to live";
2. ``cjena`` without opt-in  -> SystemExit 2, FATAL mentioning --allow-live;
3. ``cjena --allow-live``    -> proceeds (DSN built for cjena);
4. explicit non-cjena DB     -> proceeds without any flag;
5. ``--allow-live`` on a non-cjena DB -> SystemExit 2 (production-only opt-in,
   same rule as hr#1541's check_accuracy.py);
6. unknown option            -> SystemExit 2;
7. non-plain identifier (conninfo/URI could hide the target) -> SystemExit 2;
8. the guard fires BEFORE any credential decryption or connection;
9. ``CJENA_RO_DSN`` whose target MATCHES the gated DB -> proceeds (the env
   DSN is returned as-is; no credential decryption) — Luna FIX on PR #412;
10. ``CJENA_RO_DSN`` whose target MISMATCHES the gated DB -> SystemExit 2,
    FATAL naming the gated DB and the env DSN's actual target with the
    password redacted (the env bypass Luna flagged on PR #412);
11. ``CJENA_RO_DSN`` targeting live ``cjena`` without ``--allow-live`` ->
    SystemExit 2 (the live opt-in is required on the env path too);
12. unparseable ``CJENA_RO_DSN`` (no provable database target) -> SystemExit
    2 (fail closed: an unprovable target could hide any database);
13. ``verify_live.py`` reads NO env DSN at all: a stray ``CJENA_RO_DSN``
    cannot redirect its connection (``ro_dsn`` always builds the DSN for the
    gated DB from the decrypted credential).

Hardening pass (Luna FIX round on PR #412, head 54d792d), all three findings
VERIFIED REAL by measurement against libpq 18 (``PQconninfoParse``) and
asyncpg 0.30 (``_parse_connect_dsn_and_args``), offline:

14. a ``CJENA_RO_DSN`` URI carrying a NON-EMPTY query string -> SystemExit 2
    (fail closed): libpq lets ``?dbname=`` override the path and ``?options=``
    pass server GUCs, while asyncpg ignores ``?dbname`` and treats leftover
    keys as server settings — the consumers DISAGREE, so the query makes the
    target unprovable;
15. a percent-encoded URI path is decoded before the plain-name check (both
    libpq and asyncpg percent-decode the path), so ``cj%65na`` still proves
    ``cjena``;
16. a conninfo ``CJENA_RO_DSN`` with a DUPLICATE ``dbname=`` -> SystemExit 2
    (libpq uses the LAST value, so a duplicate is ambiguous);
17. a conninfo ``CJENA_RO_DSN`` with a quoting anomaly (e.g. ``dbname='a''b'``,
    which libpq rejects) or a malformed token (e.g. a trailing bare word) ->
    SystemExit 2; a single, well-formed, plain ``dbname`` still proceeds;
18. the decrypted password is PERCENT-ENCODED into the built URI: reserved
    characters (``@ / ? #``) in a password would otherwise break asyncpg's URI
    parse (measured: ``ValueError`` / wrong host), and the encoded form
    round-trips to the exact password.

Luna FIX round on PR #412 (head 6a4dd37), two findings:

19. a conninfo ``CJENA_RO_DSN`` proves its target ONLY when ``dbname`` is its
    sole keyword: any other keyword (``host=``, ``port=``, ``service=``, ...)
    redirects which server libpq resolves ``dbname`` against (orchestrator
    probe on 6a4dd37: ``dbname=cjena host=evil.example`` was accepted while
    libpq would connect to evil.example), so it is refused fail-closed;
20. ``--allow-live`` given twice -> SystemExit 2 (a duplicate opt-in flag is
    ambiguous; the contract rejects unknown/extra arguments);
21. ``verify_live.py`` mirrors ``live_demo.py`` (Luna FIX on PR #412, head
    b5b0cdb): ``--allow-live`` given twice -> SystemExit 2 (duplicate opt-in
    rejected), and a SINGLE ``--allow-live`` still proceeds (no regression);
22. ``_redact_dsn`` ALSO redacts a ``password=`` token in a URI query string
    (``?password=...``), so a FATAL message echoing the DSN never exposes a
    query-string password (Luna FIX on PR #412, head b2bf7b5e);
23. a ``CJENA_RO_DSN`` URI whose HOST is not an approved local host ->
    SystemExit 2, FATAL naming the remote host (Luna FIX on PR #412, head
    453a2368): the env DSN was validated only by its database target, so
    ``postgresql://cjena_ro:pw@evil.example:5432/...`` was accepted and sent
    the ``cjena_ro`` credentials to an arbitrary remote host. Approved hosts:
    ``127.0.0.1``, ``localhost``, ``::1``, an empty/absent host (libpq
    unix-socket default), or a unix-socket path (starts with ``/``). The
    conninfo path is unaffected (``_conninfo_dbname`` already refuses any
    keyword other than ``dbname``).

All tests are offline: the credential decryption and the connection are
monkeypatched, so the suite never touches the live ``cjena`` database.
"""

from __future__ import annotations

import asyncio
import importlib.util
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]


def _load(name: str, relpath: str):
    """Load an evidence script by file location (they are not packages)."""
    spec = importlib.util.spec_from_file_location(name, REPO_ROOT / relpath)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


live_demo = _load("live_demo_1541", "evidence/price-flags/live_demo.py")
verify_live = _load("verify_live_1541", "evidence/unit-headline-45/verify_live.py")

SCRATCH = "cjena_scratchdb_1541"


def _fake_run_ok(*args, **kwargs):
    """subprocess.run stub: credential 'decrypt' succeeds with password 'pw'."""
    text = kwargs.get("text") is True
    stdout = "pw\n" if text else b"pw\n"
    # typeshed: CompletedProcess.args is _CMD (never None); the stub is only
    # ever called with a command list, so the defensive fallback is an empty
    # command list (a valid _CMD), keeping the stub's contract type-correct.
    return subprocess.CompletedProcess(
        args=args[0] if args else [], returncode=0, stdout=stdout, stderr=""
    )


# ---------------------------------------------------------------------------
# evidence/price-flags/live_demo.py
# ---------------------------------------------------------------------------


def test_live_demo_requires_db_argument(monkeypatch, capsys):
    # The guard must fire before any credential decryption (no I/O at all).
    monkeypatch.setattr(
        live_demo.subprocess,
        "run",
        lambda *a, **k: pytest.fail("cred decrypt ran before the DB guard"),
    )
    monkeypatch.delenv("CJENA_RO_DSN", raising=False)
    with pytest.raises(SystemExit) as exc:
        live_demo.resolve_ro_dsn([])
    assert exc.value.code == 2
    err = capsys.readouterr().err
    assert "FATAL" in err
    assert "never defaults to live" in err


def test_live_demo_env_dsn_still_requires_db_argument(monkeypatch, capsys):
    # Even with CJENA_RO_DSN set, the explicit DB argument is required: the
    # gate fires before the env bypass.
    monkeypatch.setenv("CJENA_RO_DSN", "postgresql://u:p@127.0.0.1:5432/x")
    with pytest.raises(SystemExit) as exc:
        live_demo.resolve_ro_dsn([])
    assert exc.value.code == 2
    assert "FATAL" in capsys.readouterr().err


def test_live_demo_cjena_without_optin_fails_closed(monkeypatch, capsys):
    monkeypatch.setattr(
        live_demo.subprocess,
        "run",
        lambda *a, **k: pytest.fail("cred decrypt ran before the DB guard"),
    )
    monkeypatch.delenv("CJENA_RO_DSN", raising=False)
    with pytest.raises(SystemExit) as exc:
        live_demo.resolve_ro_dsn(["cjena"])
    assert exc.value.code == 2
    err = capsys.readouterr().err
    assert "FATAL" in err
    assert "--allow-live" in err


def test_live_demo_cjena_with_allow_live_proceeds(monkeypatch):
    monkeypatch.delenv("CJENA_RO_DSN", raising=False)
    monkeypatch.setattr(live_demo.subprocess, "run", _fake_run_ok)
    dsn = live_demo.resolve_ro_dsn(["cjena", "--allow-live"])
    assert dsn.endswith("/cjena")
    assert "cjena_ro" in dsn


def test_live_demo_scratch_db_proceeds_without_flag(monkeypatch):
    monkeypatch.delenv("CJENA_RO_DSN", raising=False)
    monkeypatch.setattr(live_demo.subprocess, "run", _fake_run_ok)
    dsn = live_demo.resolve_ro_dsn([SCRATCH])
    assert dsn.endswith(f"/{SCRATCH}")


def test_live_demo_allow_live_is_production_only(monkeypatch, capsys):
    # --allow-live with a non-cjena DB is rejected (hr#1541 contract: the
    # opt-in applies to production only).
    with pytest.raises(SystemExit) as exc:
        live_demo.resolve_ro_dsn([SCRATCH, "--allow-live"])
    assert exc.value.code == 2
    assert "FATAL" in capsys.readouterr().err


def test_live_demo_unknown_option_exits_2(capsys):
    with pytest.raises(SystemExit) as exc:
        live_demo.resolve_ro_dsn(["--allow"])
    assert exc.value.code == 2
    assert "unknown option" in capsys.readouterr().err


def test_live_demo_non_plain_db_exits_2(capsys):
    # conninfo/URI-style targets can hide the real database; refuse them.
    with pytest.raises(SystemExit) as exc:
        live_demo.resolve_ro_dsn(["dbname=cjena"])
    assert exc.value.code == 2
    assert "FATAL" in capsys.readouterr().err


def test_live_demo_main_without_db_exits_2_before_connecting(monkeypatch):
    async def boom(*a, **k):
        pytest.fail("asyncpg.connect ran before the DB guard")

    monkeypatch.setattr(live_demo.asyncpg, "connect", boom)
    monkeypatch.setattr(sys, "argv", ["live_demo.py"])
    monkeypatch.delenv("CJENA_RO_DSN", raising=False)
    with pytest.raises(SystemExit) as exc:
        asyncio.run(live_demo.main(sys.argv[1:]))
    assert exc.value.code == 2


# ---------------------------------------------------------------------------
# evidence/unit-headline-45/verify_live.py
# ---------------------------------------------------------------------------


def test_verify_live_requires_db_argument(monkeypatch, capsys):
    monkeypatch.setattr(
        verify_live.subprocess,
        "run",
        lambda *a, **k: pytest.fail("cred decrypt ran before the DB guard"),
    )
    with pytest.raises(SystemExit) as exc:
        verify_live.ro_dsn([])
    assert exc.value.code == 2
    err = capsys.readouterr().err
    assert "FATAL" in err
    assert "never defaults to live" in err


def test_verify_live_cjena_without_optin_fails_closed(monkeypatch, capsys):
    monkeypatch.setattr(
        verify_live.subprocess,
        "run",
        lambda *a, **k: pytest.fail("cred decrypt ran before the DB guard"),
    )
    with pytest.raises(SystemExit) as exc:
        verify_live.ro_dsn(["cjena"])
    assert exc.value.code == 2
    err = capsys.readouterr().err
    assert "FATAL" in err
    assert "--allow-live" in err


def test_verify_live_cjena_with_allow_live_proceeds(monkeypatch):
    monkeypatch.setattr(verify_live.subprocess, "run", _fake_run_ok)
    dsn = verify_live.ro_dsn(["cjena", "--allow-live"])
    assert dsn.endswith("/cjena")
    assert "cjena_ro" in dsn


def test_verify_live_scratch_db_proceeds_without_flag(monkeypatch):
    monkeypatch.setattr(verify_live.subprocess, "run", _fake_run_ok)
    dsn = verify_live.ro_dsn([SCRATCH])
    assert dsn.endswith(f"/{SCRATCH}")


def test_verify_live_allow_live_is_production_only(capsys):
    with pytest.raises(SystemExit) as exc:
        verify_live.ro_dsn([SCRATCH, "--allow-live"])
    assert exc.value.code == 2
    assert "FATAL" in capsys.readouterr().err


def test_verify_live_unknown_option_exits_2(capsys):
    with pytest.raises(SystemExit) as exc:
        verify_live.ro_dsn(["--live"])
    assert exc.value.code == 2
    assert "unknown option" in capsys.readouterr().err


def test_verify_live_non_plain_db_exits_2(capsys):
    with pytest.raises(SystemExit) as exc:
        verify_live.ro_dsn(["postgres:///cjena"])
    assert exc.value.code == 2
    assert "FATAL" in capsys.readouterr().err


def test_verify_live_main_without_db_exits_2_before_connecting(monkeypatch):
    async def boom(*a, **k):
        pytest.fail("asyncpg.connect ran before the DB guard")

    monkeypatch.setattr(verify_live.asyncpg, "connect", boom)
    monkeypatch.setattr(sys, "argv", ["verify_live.py"])
    with pytest.raises(SystemExit) as exc:
        asyncio.run(verify_live.main(sys.argv[1:]))
    assert exc.value.code == 2


# ---------------------------------------------------------------------------
# CJENA_RO_DSN must not bypass the gate (Luna FIX on PR #412, hr#1541):
# the env DSN's database target is validated against the argv-gated DB.
# ---------------------------------------------------------------------------

LIVE_ENV_DSN = "postgresql://u:s3cret@127.0.0.1:5432/cjena"


def test_live_demo_env_dsn_target_matching_gated_db_proceeds(monkeypatch):
    # Green case: the env DSN points at the SAME database the gate validated;
    # it is returned as-is and no credential decryption happens.
    monkeypatch.setattr(
        live_demo.subprocess,
        "run",
        lambda *a, **k: pytest.fail("cred decrypt ran despite a matching env DSN"),
    )
    monkeypatch.setenv(
        "CJENA_RO_DSN", f"postgresql://u:s3cret@127.0.0.1:5432/{SCRATCH}"
    )
    dsn = live_demo.resolve_ro_dsn([SCRATCH])
    assert dsn == f"postgresql://u:s3cret@127.0.0.1:5432/{SCRATCH}"


def test_live_demo_env_dsn_target_mismatch_exits_2(monkeypatch, capsys):
    # The Luna bypass (PR #412): the env DSN targets live `cjena` while the
    # argv gates a scratch DB. Pre-fix this returned the env DSN and would
    # connect to the WRONG database without --allow-live; it must fail closed.
    # RED-FIRST on head 9fd888f: this test fails before the fix (DID NOT
    # RAISE SystemExit).
    monkeypatch.setattr(
        live_demo.subprocess,
        "run",
        lambda *a, **k: pytest.fail("cred decrypt ran before the env-DSN check"),
    )
    monkeypatch.setenv("CJENA_RO_DSN", LIVE_ENV_DSN)
    with pytest.raises(SystemExit) as exc:
        live_demo.resolve_ro_dsn([SCRATCH])
    assert exc.value.code == 2
    err = capsys.readouterr().err
    assert "FATAL" in err
    assert f"'{SCRATCH}'" in err  # the gated DB is named
    assert "'cjena'" in err  # the env DSN's actual target is named
    assert "--allow-live" in err  # a live target requires the opt-in
    assert "s3cret" not in err  # the password is redacted from the message
    assert "<redacted>" in err


def test_live_demo_env_dsn_live_without_optin_exits_2(monkeypatch, capsys):
    # Env DSN targeting live `cjena` with no --allow-live anywhere: the run
    # fails closed and the message demands the opt-in (the live contract also
    # holds on the env path).
    monkeypatch.setattr(
        live_demo.subprocess,
        "run",
        lambda *a, **k: pytest.fail("cred decrypt ran before the env-DSN check"),
    )
    monkeypatch.setenv("CJENA_RO_DSN", LIVE_ENV_DSN)
    with pytest.raises(SystemExit) as exc:
        live_demo.resolve_ro_dsn(["cjena"])
    assert exc.value.code == 2
    err = capsys.readouterr().err
    assert "FATAL" in err
    assert "--allow-live" in err


def test_live_demo_env_dsn_live_with_optin_proceeds(monkeypatch):
    # Env DSN targeting live `cjena` WITH --allow-live: the opt-in is honored
    # and the env DSN is returned as-is.
    monkeypatch.setattr(
        live_demo.subprocess,
        "run",
        lambda *a, **k: pytest.fail("cred decrypt ran despite a matching env DSN"),
    )
    monkeypatch.setenv("CJENA_RO_DSN", LIVE_ENV_DSN)
    dsn = live_demo.resolve_ro_dsn(["cjena", "--allow-live"])
    assert dsn == LIVE_ENV_DSN


def test_live_demo_env_dsn_unparseable_exits_2(monkeypatch, capsys):
    # A DSN whose database target cannot be proven is refused (fail closed):
    # an unprovable target could hide any database, live included.
    # RED-FIRST on head 9fd888f: this test fails before the fix.
    monkeypatch.setattr(
        live_demo.subprocess,
        "run",
        lambda *a, **k: pytest.fail("cred decrypt ran before the env-DSN check"),
    )
    monkeypatch.setenv("CJENA_RO_DSN", "not-a-dsn")
    with pytest.raises(SystemExit) as exc:
        live_demo.resolve_ro_dsn([SCRATCH])
    assert exc.value.code == 2
    err = capsys.readouterr().err
    assert "FATAL" in err
    assert "CJENA_RO_DSN" in err


def test_verify_live_reads_no_env_dsn(monkeypatch):
    # Finding half (consistency, PR #412): verify_live.py deliberately does
    # NOT read CJENA_RO_DSN — ro_dsn always builds the DSN from the decrypted
    # credential for the gated DB, so a stray env DSN cannot redirect its
    # connection (no env bypass exists there). Pinned so a future env read
    # there must validate its target too.
    monkeypatch.setattr(verify_live.subprocess, "run", _fake_run_ok)
    monkeypatch.setenv("CJENA_RO_DSN", LIVE_ENV_DSN)
    dsn = verify_live.ro_dsn([SCRATCH])
    assert dsn == f"postgresql://cjena_ro:pw@127.0.0.1:5432/{SCRATCH}"


# ---------------------------------------------------------------------------
# Hardening (Luna FIX round on PR #412, head 54d792d): the env DSN's database
# target must be UNAMBIGUOUS. All three findings below were VERIFIED REAL by
# measurement (libpq 18 PQconninfoParse, asyncpg 0.30 _parse_connect_dsn_and_
# args, offline) before these tests were written; each is RED-FIRST on the
# unmodified scripts at 54d792d.
# ---------------------------------------------------------------------------

RESERVED_PW = "p@ss/w?d#x"  # reserved URI characters a password may carry
RESERVED_PW_ENC = "p%40ss%2Fw%3Fd%23x"  # its percent-encoded form


def _no_decrypt(*args, **kwargs):
    raise AssertionError("cred decrypt ran before the env-DSN check")


def _fake_run_reserved(*args, **kwargs):
    # Credential 'decrypt' stub yielding a password with reserved URI chars.
    # Mirrors _fake_run_ok: live_demo captures bytes (no text=True), while
    # verify_live captures text, so honour the text kwarg.
    text = kwargs.get("text") is True
    stdout = f"{RESERVED_PW}\n" if text else f"{RESERVED_PW}\n".encode()
    return subprocess.CompletedProcess(
        args=args[0] if args else [], returncode=0, stdout=stdout, stderr=""
    )


# -- Finding 1: a URI query string makes the target unprovable --------------


def test_live_demo_env_dsn_uri_query_dbname_exits_2(monkeypatch, capsys):
    # libpq 18 lets `?dbname=` OVERRIDE the path (measured:
    # `postgresql://h/scratch?dbname=cjena` -> cjena); asyncpg 0.30 IGNORES it
    # (path wins). The consumers disagree, so the query is unprovable: fail
    # closed. RED-FIRST on 54d792d: the pre-fix gate dropped the query and
    # accepted the DSN as targeting the path's DB (no SystemExit).
    monkeypatch.setattr(live_demo.subprocess, "run", _no_decrypt)
    monkeypatch.setenv(
        "CJENA_RO_DSN",
        f"postgresql://u:s3cret@127.0.0.1:5432/{SCRATCH}?dbname=cjena",
    )
    with pytest.raises(SystemExit) as exc:
        live_demo.resolve_ro_dsn([SCRATCH])
    assert exc.value.code == 2
    err = capsys.readouterr().err
    assert "FATAL" in err
    assert "s3cret" not in err  # password still redacted


def test_live_demo_env_dsn_uri_options_query_exits_2(monkeypatch, capsys):
    # `?options=` passes server GUCs through (measured on libpq 18), which can
    # change session behaviour; any non-empty query is unprovable. RED-FIRST on
    # 54d792d: the pre-fix gate accepted it.
    monkeypatch.setattr(live_demo.subprocess, "run", _no_decrypt)
    monkeypatch.setenv(
        "CJENA_RO_DSN",
        f"postgresql://u:s3cret@127.0.0.1:5432/{SCRATCH}"
        "?options=-c%20search_path%3Dpublic",
    )
    with pytest.raises(SystemExit) as exc:
        live_demo.resolve_ro_dsn([SCRATCH])
    assert exc.value.code == 2
    assert "FATAL" in capsys.readouterr().err


def test_live_demo_env_dsn_uri_percent_decoded_path_proceeds(monkeypatch):
    # Both libpq and asyncpg percent-DECODE the URI path (measured:
    # `cjen%61` -> cjena), so an encoded plain name still proves the gated DB.
    # RED-FIRST on 54d792d: the pre-fix gate matched the encoded form against
    # the plain-name regex and refused it as unprovable (SystemExit 2).
    monkeypatch.setattr(live_demo.subprocess, "run", _no_decrypt)
    monkeypatch.setenv("CJENA_RO_DSN", "postgresql://u:s3cret@127.0.0.1:5432/cj%65na")
    dsn = live_demo.resolve_ro_dsn(["cjena", "--allow-live"])
    assert dsn == "postgresql://u:s3cret@127.0.0.1:5432/cj%65na"


# -- Finding 2: conninfo duplicates / quoting anomalies / malformed ---------


def test_live_demo_env_dsn_conninfo_duplicate_dbname_exits_2(monkeypatch, capsys):
    # libpq uses the LAST `dbname=` on duplicates (measured:
    # `dbname=scratch dbname=cjena` -> cjena); the pre-fix gate read the FIRST,
    # so the gate proved 'scratch' while libpq would connect to 'cjena'. Fail
    # closed on duplicates. RED-FIRST on 54d792d: the pre-fix gate accepted it.
    monkeypatch.setattr(live_demo.subprocess, "run", _no_decrypt)
    monkeypatch.setenv("CJENA_RO_DSN", f"dbname={SCRATCH} dbname=cjena")
    with pytest.raises(SystemExit) as exc:
        live_demo.resolve_ro_dsn([SCRATCH])
    assert exc.value.code == 2
    assert "FATAL" in capsys.readouterr().err


def test_live_demo_env_dsn_conninfo_escaped_quote_exits_2(monkeypatch, capsys):
    # libpq 18 REJECTS a doubled quote inside a quoted value (measured:
    # `dbname='a''b'` -> ERROR 'missing "=" after ...'); the pre-fix regex read
    # 'a' and passed the gate. Fail closed. RED-FIRST on 54d792d: the pre-fix
    # gate read 'a', which matches the gated 'a', and proceeded (no exit).
    monkeypatch.setattr(live_demo.subprocess, "run", _no_decrypt)
    monkeypatch.setenv("CJENA_RO_DSN", "dbname='a''b'")
    with pytest.raises(SystemExit) as exc:
        live_demo.resolve_ro_dsn(["a"])
    assert exc.value.code == 2
    assert "FATAL" in capsys.readouterr().err


def test_live_demo_env_dsn_conninfo_malformed_token_exits_2(monkeypatch, capsys):
    # A bare trailing word is a libpq ERROR (measured: `dbname=x junk` ->
    # ERROR 'missing "=" after junk'); the pre-fix regex still found dbname=x
    # and passed the gate. Fail closed on malformed conninfo. RED-FIRST on
    # 54d792d: the pre-fix gate accepted it.
    monkeypatch.setattr(live_demo.subprocess, "run", _no_decrypt)
    monkeypatch.setenv("CJENA_RO_DSN", f"dbname={SCRATCH} junk")
    with pytest.raises(SystemExit) as exc:
        live_demo.resolve_ro_dsn([SCRATCH])
    assert exc.value.code == 2
    assert "FATAL" in capsys.readouterr().err


def test_live_demo_env_dsn_conninfo_quoted_valid_proceeds(monkeypatch):
    # Green control: a single, well-formed, quoted dbname still proves the
    # gated DB and proceeds (the hardening must not reject valid conninfo).
    monkeypatch.setattr(live_demo.subprocess, "run", _no_decrypt)
    monkeypatch.setenv("CJENA_RO_DSN", f"dbname='{SCRATCH}'")
    dsn = live_demo.resolve_ro_dsn([SCRATCH])
    assert dsn == f"dbname='{SCRATCH}'"


# -- Finding 3: the decrypted password is percent-encoded into the URI ------


def test_live_demo_password_reserved_chars_percent_encoded(monkeypatch):
    # asyncpg parses the built URI with urlparse: a raw reserved character in
    # the password breaks it (measured: `p@ss/w?d#x` -> ValueError 'bad query
    # field', or a wrong host for a bare '@'). The password must be
    # percent-encoded. RED-FIRST on 54d792d: the pre-fix code interpolated the
    # password raw, so the DSN below would NOT parse.
    monkeypatch.setattr(live_demo.subprocess, "run", _fake_run_reserved)
    monkeypatch.delenv("CJENA_RO_DSN", raising=False)
    dsn = live_demo.resolve_ro_dsn([SCRATCH])
    assert dsn == (f"postgresql://cjena_ro:{RESERVED_PW_ENC}@127.0.0.1:5432/{SCRATCH}")


def test_verify_live_password_reserved_chars_percent_encoded(monkeypatch):
    # Same contract on verify_live.py's ro_dsn (it builds the URI itself).
    # RED-FIRST on 54d792d: the pre-fix code interpolated the password raw.
    monkeypatch.setattr(verify_live.subprocess, "run", _fake_run_reserved)
    monkeypatch.delenv("CJENA_RO_DSN", raising=False)
    dsn = verify_live.ro_dsn([SCRATCH])
    assert dsn == (f"postgresql://cjena_ro:{RESERVED_PW_ENC}@127.0.0.1:5432/{SCRATCH}")


def test_encoded_password_round_trips_through_asyncpg():
    # Proof the encoding is CORRECT, not merely different: asyncpg's own URI
    # parser recovers the exact reserved-character password and the database.
    # (Offline; uses asyncpg's parse helper, never a connection.)
    from asyncpg import connect_utils

    dsn = f"postgresql://cjena_ro:{RESERVED_PW_ENC}@127.0.0.1:5432/{SCRATCH}"
    _, params = connect_utils._parse_connect_dsn_and_args(
        dsn=dsn,
        host=None,
        port=None,
        user=None,
        password=None,
        passfile=None,
        database=None,
        ssl=None,
        direct_tls=None,
        server_settings=None,
        target_session_attrs=None,
        krbsrvname=None,
        gsslib=None,
    )
    assert params.password == RESERVED_PW
    assert params.database == SCRATCH
    assert params.user == "cjena_ro"


# ---------------------------------------------------------------------------
# Luna FIX round on PR #412 (head 6a4dd37): two findings, both RED-FIRST on
# the unmodified script at 6a4dd37.
#
# Finding 1: _conninfo_dbname proved `dbname=` but ACCEPTED other keywords
# alongside it — `host=`/`port=`/`service=` silently redirect which server
# libpq resolves dbname against (orchestrator probe on 6a4dd37:
# 'dbname=cjena host=evil.example' was accepted, but libpq connects to
# evil.example). The DB gate proves WHICH DATABASE; the permitted connection
# field is dbname ONLY. Fail closed: any keyword other than dbname -> None.
#
# Finding 2: --allow-live could be repeated (--allow-live --allow-live was
# accepted) although the contract rejects unknown/extra args. A duplicate
# opt-in is ambiguous: FATAL, exit 2, like "unexpected extra argument".
# ---------------------------------------------------------------------------


def test_conninfo_dbname_plain_dbname_accepted():
    # Green control: a bare dbname still proves the target.
    assert live_demo._conninfo_dbname("dbname=cjena") == "cjena"


def test_conninfo_dbname_host_redirect_rejected():
    # RED-FIRST on 6a4dd37: the pre-fix scanner returned 'cjena' and libpq
    # would actually connect to evil.example (probe-confirmed by the
    # orchestrator on 6a4dd37).
    assert live_demo._conninfo_dbname("dbname=cjena host=evil.example") is None


def test_conninfo_dbname_port_redirect_rejected():
    # RED-FIRST on 6a4dd37: accepted; the port redirect was ignored.
    assert live_demo._conninfo_dbname("dbname=cjena port=5433") is None


def test_conninfo_dbname_service_redirect_rejected():
    # RED-FIRST on 6a4dd37: accepted; `service=` redirects through
    # pg_service.conf (probe-confirmed by the orchestrator on 6a4dd37).
    assert live_demo._conninfo_dbname("dbname=cjena service=evil") is None


def test_conninfo_dbname_host_before_dbname_rejected():
    # RED-FIRST on 6a4dd37: accepted (key order must not matter).
    assert live_demo._conninfo_dbname("host=evil.example dbname=cjena") is None


def test_conninfo_dbname_duplicate_dbname_rejected():
    # Pin kept from the earlier hardening round: a duplicate dbname is
    # ambiguous (libpq uses the LAST value) and stays refused.
    assert live_demo._conninfo_dbname("dbname=cjena dbname=other") is None


def test_live_demo_env_dsn_conninfo_host_redirect_exits_2(monkeypatch, capsys):
    # End-to-end: an env DSN with dbname=<gated> plus host=evil.example was
    # accepted by the pre-fix gate (which proved only dbname), while libpq
    # would connect to evil.example. Fail closed. RED-FIRST on 6a4dd37.
    monkeypatch.setattr(live_demo.subprocess, "run", _no_decrypt)
    monkeypatch.setenv("CJENA_RO_DSN", f"dbname={SCRATCH} host=evil.example")
    with pytest.raises(SystemExit) as exc:
        live_demo.resolve_ro_dsn([SCRATCH])
    assert exc.value.code == 2
    err = capsys.readouterr().err
    assert "FATAL" in err
    assert "CJENA_RO_DSN" in err


def test_live_demo_env_dsn_conninfo_service_redirect_exits_2(monkeypatch, capsys):
    # End-to-end: service= redirects through pg_service.conf. RED-FIRST on
    # 6a4dd37: the pre-fix gate accepted it.
    monkeypatch.setattr(live_demo.subprocess, "run", _no_decrypt)
    monkeypatch.setenv("CJENA_RO_DSN", f"dbname={SCRATCH} service=evil")
    with pytest.raises(SystemExit) as exc:
        live_demo.resolve_ro_dsn([SCRATCH])
    assert exc.value.code == 2
    assert "FATAL" in capsys.readouterr().err


def test_live_demo_env_dsn_conninfo_dbname_only_proceeds(monkeypatch):
    # Green control end-to-end: a dbname-only conninfo still proves the gated
    # DB and proceeds (the hardening must not reject valid conninfo).
    monkeypatch.setattr(live_demo.subprocess, "run", _no_decrypt)
    monkeypatch.setenv("CJENA_RO_DSN", f"dbname={SCRATCH}")
    dsn = live_demo.resolve_ro_dsn([SCRATCH])
    assert dsn == f"dbname={SCRATCH}"


def test_live_demo_duplicate_allow_live_exits_2(monkeypatch, capsys):
    # RED-FIRST on 6a4dd37: --allow-live --allow-live was accepted (the flag
    # simply overwrote itself). A duplicate opt-in is ambiguous and must be
    # rejected like any other extra argument: FATAL, exit 2.
    monkeypatch.setattr(
        live_demo.subprocess,
        "run",
        lambda *a, **k: pytest.fail("cred decrypt ran despite duplicate flag"),
    )
    monkeypatch.delenv("CJENA_RO_DSN", raising=False)
    with pytest.raises(SystemExit) as exc:
        live_demo.resolve_ro_dsn(["cjena", "--allow-live", "--allow-live"])
    assert exc.value.code == 2
    err = capsys.readouterr().err
    assert "FATAL" in err
    assert "--allow-live" in err


# ---------------------------------------------------------------------------
# Luna FIX on PR #412 (head b5b0cdb): verify_live.py was explicitly out of
# scope in the round that fixed live_demo.py's duplicate --allow-live (finding
# 20 above) and was flagged in the PR comment; Luna now requires the same
# contract here. Both scripts must reject a repeated --allow-live identically.
# ---------------------------------------------------------------------------


def test_verify_live_duplicate_allow_live_exits_2(monkeypatch, capsys):
    # RED-FIRST on b5b0cdb: the pre-fix flag simply overwrote itself, so
    # `cjena --allow-live --allow-live` proceeded. A duplicate opt-in is
    # ambiguous and must be rejected like any other extra argument: FATAL,
    # exit 2, mirroring live_demo.py's fix (finding 20).
    monkeypatch.setattr(
        verify_live.subprocess,
        "run",
        lambda *a, **k: pytest.fail("cred decrypt ran despite duplicate flag"),
    )
    with pytest.raises(SystemExit) as exc:
        verify_live.ro_dsn(["cjena", "--allow-live", "--allow-live"])
    assert exc.value.code == 2
    err = capsys.readouterr().err
    assert "FATAL" in err
    assert "--allow-live" in err


def test_verify_live_single_allow_live_still_accepted():
    # No-regression pin: a SINGLE --allow-live against cjena is still accepted
    # (the duplicate rejection must not regress the valid opt-in). Pure parse
    # via _require_db: no credential decryption, no connection.
    assert verify_live._require_db(["cjena", "--allow-live"]) == "cjena"


# ---------------------------------------------------------------------------
# Luna FIX round on PR #412 (head b2bf7b5e), finding 1 (VERIFIED REAL by the
# orchestrator probe): _redact_dsn returned URI DSNs WITHOUT userinfo '@'
# unchanged, so a DSN such as 'postgresql://host/db?password=secret' leaked
# the password verbatim into the FATAL message when its target was rejected
# (the FATAL paths in _validate_env_dsn echo _redact_dsn(env)). The userinfo
# and conninfo password= redactions were already in place; only the URI
# QUERY-STRING form leaked. All new tests below are RED-FIRST on b2bf7b5e.
# ---------------------------------------------------------------------------


def test_redact_dsn_uri_query_password_not_leaked():
    # RED-FIRST on b2bf7b5e: the pre-fix _redact_dsn returned this DSN
    # unchanged (no '@' in the URI), so 'secret' appeared verbatim.
    out = live_demo._redact_dsn("postgresql://host/db?password=secret")
    assert "secret" not in out
    assert "<redacted>" in out


def test_redact_dsn_uri_userinfo_password_still_redacted():
    # No-regression pin: the userinfo redaction is unchanged.
    assert (
        live_demo._redact_dsn("postgresql://user:secret@host/db")
        == "postgresql://user:<redacted>@host/db"
    )


def test_redact_dsn_uri_userinfo_and_query_both_redacted():
    # A DSN carrying BOTH a userinfo password AND a query password must
    # redact both. RED-FIRST on b2bf7b5e: the pre-fix code redacted only
    # the userinfo half (the last-'@' split), leaving '?password=pw2'
    # verbatim in the output.
    out = live_demo._redact_dsn("postgresql://user:pw1@host/db?password=pw2")
    assert "pw1" not in out
    assert "pw2" not in out
    assert "<redacted>" in out


def test_redact_dsn_plain_dsn_without_password_unchanged():
    # No-regression pin: a password-less DSN passes through unchanged.
    assert live_demo._redact_dsn("dbname=cjena") == "dbname=cjena"


def test_redact_dsn_conninfo_password_redacted():
    # No-regression pin: the conninfo password= redaction is unchanged.
    assert (
        live_demo._redact_dsn("host=h dbname=cjena password=secret")
        == "host=h dbname=cjena password=<redacted>"
    )


def test_live_demo_env_dsn_uri_query_password_not_in_fatal(monkeypatch, capsys):
    # End-to-end: an env DSN whose query string carries a password must not
    # leak it into the FATAL message. A non-empty URI query is unprovable
    # (the gate refuses it), so the 'names no database' FATAL echoes the
    # redacted DSN — the query password must be redacted there too.
    # RED-FIRST on b2bf7b5e: the pre-fix code redacted the userinfo half
    # ('ui-pw') but echoed '?password=query-pw' verbatim.
    monkeypatch.setattr(live_demo.subprocess, "run", _no_decrypt)
    monkeypatch.setenv(
        "CJENA_RO_DSN",
        f"postgresql://usr:ui-pw@127.0.0.1:5432/{SCRATCH}?password=query-pw",
    )
    with pytest.raises(SystemExit) as exc:
        live_demo.resolve_ro_dsn([SCRATCH])
    assert exc.value.code == 2
    err = capsys.readouterr().err
    assert "FATAL" in err
    assert "ui-pw" not in err  # userinfo password redacted (pre-existing)
    assert "query-pw" not in err  # query-string password redacted (the fix)


def test_live_demo_env_dsn_remote_host_fails_closed(monkeypatch, capsys):
    # Luna FIX round on PR #412 (head 453a2368): resolve_ro_dsn validated the
    # env DSN only by its database target; the HOST was never checked, so
    # postgresql://cjena_ro:pw@evil.example:5432/<gated-db> was accepted and
    # returned unchanged, sending the cjena_ro credentials to an arbitrary
    # remote host. Fail closed: only approved local hosts may be used.
    # RED-FIRST on head 453a2368: this test fails before the fix — the env
    # DSN is returned unchanged (DID NOT RAISE SystemExit).
    monkeypatch.setattr(live_demo.subprocess, "run", _no_decrypt)
    # Remote hostnames/IPs are refused: exit 2, FATAL names the remote host,
    # says refused (fail closed), and the password is redacted.
    for remote in ("evil.example", "203.0.113.7"):
        monkeypatch.setenv(
            "CJENA_RO_DSN", f"postgresql://cjena_ro:pw@{remote}:5432/{SCRATCH}"
        )
        capsys.readouterr()
        with pytest.raises(SystemExit) as exc:
            live_demo.resolve_ro_dsn([SCRATCH])
        assert exc.value.code == 2
        err = capsys.readouterr().err
        assert "FATAL" in err
        assert remote in err  # the remote host is named in the message
        assert "<redacted>" in err  # the password is redacted
        assert "pw" not in err  # ... and never leaks verbatim
    # Approved local hosts are NOT refused: 127.0.0.1, localhost, ::1 and
    # the no-host (unix-socket default) form all proceed unchanged.
    for local in ("127.0.0.1:5432", "localhost:5432", "[::1]:5432", ""):
        dsn = f"postgresql://cjena_ro:pw@{local}/{SCRATCH}"
        monkeypatch.setenv("CJENA_RO_DSN", dsn)
        assert live_demo.resolve_ro_dsn([SCRATCH]) == dsn
