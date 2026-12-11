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
