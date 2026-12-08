"""Tests for GitHub issue #153 (S3 debt): opt-in lenient acceptance of raw
(un-percent-encoded) UTF-8 request targets — the "option 2" follow-up to #849.

The debt: #849 made the parse-error 400 honest, but raw UTF-8 query bytes
(`?q=šećer` sent without percent-encoding) were still rejected by BOTH uvicorn
HTTP parsers before the ASGI app ran. Measured for this lane (see
evidence/lenient-utf8-153/): httptools raises "Invalid char in url query" and
its set_dangerous_leniencies() has no URL-char leniency; h11 raises "illegal
request line"; upstream uvicorn has no built-in lenient mode (open PR
Kludex/uvicorn#3201). Acceptance therefore happens BEFORE the parser:
service/main.py wraps data_received (gated by CJENA_LENIENT_UTF8_TARGET,
default OFF) and percent-encodes the raw bytes of an origin-form request
target, which starlette/FastAPI then percent-decodes back to the original
UTF-8.

Coverage required by the issue:
1. raw UTF-8 query ACCEPTED (200) when the flag is on — both parsers;
2. percent-encoded query still returns 200 (unaffected, flag on or off);
3. with the flag off (the default) the strict + honest-400 behaviour of #849
   is unchanged.

The E2E tests run the REAL service (uvicorn subprocess against a scratch
database, never the live cjena DB) and speak raw HTTP over a socket, exactly
as tests/test_request_encoding_849.py does — TestClient/httpx would bypass the
uvicorn parser entirely and prove nothing about this issue. The 422-echo test
additionally proves the raw bytes reach the ASGI app DECODED (FastAPI echoes
the invalid query value it received).

Falsification: revert the service/main.py #153 block and the flag-on raw tests
fail (the answer becomes the #849 honest JSON 400); the strict-default and
percent-encoded tests still pass, proving the change is opt-in and does not
alter behaviour for valid requests.
"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

import pytest

from tests._db_provision import deprovision, provision_scratch

REPO_ROOT = Path(__file__).resolve().parents[1]

FLAG_ENV = "CJENA_LENIENT_UTF8_TARGET"

# Raw UTF-8 bytes for "šećer" — the exact bytes a curl client sends for
# ?q=šećer without --data-urlencode (same bytes as the #849 tests). The
# acceptance assertions use /health (the #849 pattern): parse-level rejection
# happens before routing, so any route proves it; /health needs no table data
# in the scratch DB. The 422-echo test below proves the bytes ALSO reach the
# ASGI app decoded on a real query-parameter route.
RAW_QUER = "šećer"
RAW_TARGET_BYTES = b"/health?q=\xc5\xa1e\xc4\x87er&town=prelog"
ENCODED_TARGET = b"/health?q=%c5%A1e%C4%87er&town=prelog"

# The issue's prescribed honest body (issue #849), unchanged by #153.
EXPECTED_ERROR = "bad_request"
EXPECTED_DETAIL_HINTS = ("percent-encoded", "RFC 3986")


# --------------------------------------------------------------------------
# Unit tests: the rewrite is pure, structural-mismatch-safe, and reversible.
# --------------------------------------------------------------------------


def test_percent_encode_raw_bytes_round_trips() -> None:
    """Every raw >=0x80 byte becomes %XX; unquoting restores the original."""
    import service.main as main_mod

    raw = "q=\xc5\xa1e\xc4\x87er&x=čvpis".encode("utf-8")
    encoded = main_mod._percent_encode_raw_bytes(raw)
    assert b"\xc5" not in encoded and b"\x87" not in encoded  # no raw bytes left
    assert urllib.parse.unquote(encoded.decode("ascii")).encode("utf-8") == raw
    # ASCII (including existing %XX triples) is untouched: already-valid
    # targets are no-ops, so percent-encoded requests are unaffected.
    assert main_mod._percent_encode_raw_bytes(b"a%20b/c") == b"a%20b/c"


def test_rewrite_only_origin_form_lines_with_raw_bytes() -> None:
    """The rewrite fires ONLY on a well-formed origin-form request line whose
    target carries raw bytes; every other shape passes through untouched."""
    import service.main as main_mod

    rewrite = main_mod._lenient_rewrite_request_line
    # The supported shape: raw target bytes get percent-encoded, method and
    # version and line ending preserved exactly.
    assert rewrite(b"GET /v2/search?q=\xc5\xa1e\xc4\x87er HTTP/1.1\r\n") == (
        b"GET /v2/search?q=%C5%A1e%C4%87er HTTP/1.1\r\n"
    )
    # LF-only endings are preserved as-is.
    assert rewrite(b"GET /\xc5\xa1 HTTP/1.0\n") == b"GET /%C5%A1 HTTP/1.0\n"
    # Already-valid (ASCII) targets: no-op.
    line = b"GET /health?q=secer HTTP/1.1\r\n"
    assert rewrite(line) == line
    # Structural mismatches: unchanged (defensive — #153 never touches what
    # it does not fully understand).
    for mismatch in (
        b"GET http://example.com/\xc5\xa1 HTTP/1.1\r\n",  # absolute-form
        b"CONNECT example.com:443 HTTP/1.1\r\n",  # authority-form
        b"OPTIONS * HTTP/1.1\r\n",  # asterisk-form
        b"get /x\xc5\xa1 HTTP/1.1\r\n",  # lowercase method
        b"GET /x\xc5\xa1 HTTP/11\r\n",  # malformed version
        b"GET /x\xc5\xa1\r\n",  # no version token
        b"\xc5\xa1 garbage\r\n",  # not a request line at all
        b"",  # empty
    ):
        assert rewrite(mismatch) == mismatch, mismatch


def test_flag_parsing() -> None:
    """The gate reads CJENA_LENIENT_UTF8_TARGET; only truthy strings enable.

    Default (unset) and any other value keep the strict #849 behaviour.
    """
    import service.main as main_mod

    monkey = pytest.MonkeyPatch()
    try:
        monkey.delenv(FLAG_ENV, raising=False)
        assert main_mod._lenient_utf8_target_enabled() is False
        for value in ("1", "true", "TRUE", "yes", "on", " on "):
            monkey.setenv(FLAG_ENV, value)
            assert main_mod._lenient_utf8_target_enabled() is True, value
        for value in ("", "0", "false", "off", "maybe", "2"):
            monkey.setenv(FLAG_ENV, value)
            assert main_mod._lenient_utf8_target_enabled() is False, value
    finally:
        monkey.undo()


def test_install_is_gated_idempotent_and_restorable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Import-time install: no-op with the flag off, installs on both
    uvicorn protocol classes with the flag on, and does not double-stack.

    The originals are captured and restored so the pytest process is left
    exactly as found, whatever the ambient environment says.
    """
    import service.main as main_mod
    from uvicorn.protocols.http.h11_impl import H11Protocol
    from uvicorn.protocols.http.httptools_impl import HttpToolsProtocol

    classes = (HttpToolsProtocol, H11Protocol)
    originals = {
        cls: cls.__dict__["data_received"]
        for cls in classes
        if "data_received" in cls.__dict__
    }
    try:
        # Flag off: install must not patch anything.
        monkeypatch.delenv(FLAG_ENV, raising=False)
        for cls in classes:
            if cls in originals:
                cls.data_received = originals[cls]
        main_mod._install_lenient_utf8_target()
        for cls in classes:
            assert not getattr(cls.data_received, "__cjena153__", False), cls

        # Flag on: both protocol classes get the wrapper, once.
        monkeypatch.setenv(FLAG_ENV, "1")
        main_mod._install_lenient_utf8_target()
        first = {cls: cls.data_received for cls in classes}
        for cls in classes:
            assert getattr(cls.data_received, "__cjena153__", False), cls
        # Re-install must not stack a second wrapper (idempotent).
        main_mod._install_lenient_utf8_target()
        assert {cls: cls.data_received for cls in classes} == first
    finally:
        for cls, method in originals.items():
            cls.data_received = method


# --------------------------------------------------------------------------
# E2E tests: the REAL service over a raw socket, flag on and flag off.
# --------------------------------------------------------------------------


def _free_port() -> int:
    """An ephemeral port that is free right now (never :3210/:8123/etc.)."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    assert port not in (3210, 3211, 8123, 8125, 8131, 3260)
    return port


def _raw_http_get(port: int, target: bytes) -> tuple[int, dict[str, str], bytes]:
    """Send one raw HTTP/1.1 request with the given (raw) target bytes.

    Returns (status_code, lowercased headers, body). The target is sent
    verbatim — no percent-encoding — which is what makes this a test of the
    HTTP-parse layer rather than of the ASGI app.
    """
    s = socket.create_connection(("127.0.0.1", port), timeout=10)
    try:
        s.sendall(
            b"GET "
            + target
            + b" HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\n\r\n"
        )
        chunks: list[bytes] = []
        while True:
            chunk = s.recv(65536)
            if not chunk:
                break
            chunks.append(chunk)
    finally:
        s.close()
    data = b"".join(chunks)
    head, _, body = data.partition(b"\r\n\r\n")
    status_line, _, header_block = head.partition(b"\r\n")
    code = int(status_line.split(b" ")[1])
    headers = {
        k.decode("latin-1").lower(): v.decode("latin-1")
        for k, _, v in (line.partition(b": ") for line in header_block.split(b"\r\n"))
        if k
    }
    return code, headers, body


def _start_server(flag_value: str | None, parser: str) -> Any:
    """Launch `uvicorn service.main:app` against a scratch DB; yield the port.

    ``flag_value`` is the value of CJENA_LENIENT_UTF8_TARGET for the child
    process (None = unset, the default). ``parser`` is uvicorn's --http value.
    The scratch database is provisioned per-run with a private role
    (tests/_db_provision.py, issue #193 pattern); the live cjena DB is never
    touched. SKIP_CREATE_TABLES=true: the 400/200 decisions happen at the
    HTTP-parse and validation layers, before any table is read.
    """
    provision = provision_scratch(with_schema=False)
    port = _free_port()
    env = {
        **os.environ,
        "DB_DSN": provision.dsn,
        "V2_DB_DSN": provision.dsn,
        "SKIP_CREATE_TABLES": "true",
        "HOST": "127.0.0.1",
        "DEBUG": "false",
    }
    # Hermetic: do not let an ambient registration DSN drag a third pool in.
    env.pop("REG_DB_DSN", None)
    if flag_value is None:
        env.pop(FLAG_ENV, None)
    else:
        env[FLAG_ENV] = flag_value
    log = tempfile.TemporaryFile(mode="w+b")
    proc = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "uvicorn",
            "service.main:app",
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
            "--http",
            parser,
            "--log-level",
            "info",
        ],
        cwd=REPO_ROOT,
        env=env,
        stdout=log,
        stderr=subprocess.STDOUT,
    )
    try:
        deadline = time.monotonic() + 30
        last_err: Exception | None = None
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                log.seek(0)
                pytest.fail(
                    f"uvicorn exited early (rc={proc.returncode}):\n"
                    + log.read().decode("utf-8", "replace")[-2000:]
                )
            try:
                with urllib.request.urlopen(
                    f"http://127.0.0.1:{port}/health", timeout=2
                ) as resp:
                    if resp.status == 200:
                        break
            except (urllib.error.URLError, OSError) as exc:
                last_err = exc
            time.sleep(0.25)
        else:
            log.seek(0)
            pytest.fail(
                f"service did not become healthy on :{port} "
                f"(last error: {last_err}):\n"
                + log.read().decode("utf-8", "replace")[-2000:]
            )
        yield port
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:  # pragma: no cover - defensive
            proc.kill()
            proc.wait(timeout=10)
        log.close()
        deprovision(provision)


@pytest.fixture(params=["httptools", "h11"])
def lenient_server(request: pytest.FixtureRequest) -> Any:
    """Real service with CJENA_LENIENT_UTF8_TARGET=1, on each parser."""
    yield from _start_server("1", request.param)


@pytest.fixture()
def strict_server() -> Any:
    """Real service with the flag UNSET (the default): strict #849 behaviour."""
    yield from _start_server(None, "httptools")


def _assert_honest_json_400(code: int, headers: dict[str, str], body: bytes) -> None:
    assert code == 400, f"expected 400, got {code}"
    assert headers.get("content-type", "").startswith("application/json"), (
        f"expected an application/json 400, got content-type="
        f"{headers.get('content-type')!r}; body={body!r}"
    )
    payload: dict[str, Any] = json.loads(body)  # fails loudly on empty/opaque body
    assert payload.get("error") == EXPECTED_ERROR
    detail = str(payload.get("detail", ""))
    for hint in EXPECTED_DETAIL_HINTS:
        assert hint in detail, f"detail {detail!r} missing hint {hint!r}"


def test_flag_on_raw_utf8_query_is_accepted(lenient_server: int) -> None:
    """The issue's core demand: raw ?q=šećer is ACCEPTED (200), not 400."""
    code, _headers, body = _raw_http_get(lenient_server, RAW_TARGET_BYTES)
    assert code == 200, f"expected 200 for raw UTF-8 target, got {code}: {body!r}"


def test_flag_on_percent_encoded_query_unaffected(lenient_server: int) -> None:
    """Control: an encoded target is still accepted with the flag on — the
    lenient path must not change behaviour for valid requests."""
    code, _headers, body = _raw_http_get(lenient_server, ENCODED_TARGET)
    assert code == 200, f"expected 200 for encoded target, got {code}: {body!r}"


def test_flag_on_raw_bytes_reach_the_app_decoded(lenient_server: int) -> None:
    """End-to-end decode proof: raw non-ASCII bytes in a query VALUE are
    percent-encoded before the parser and percent-decoded by starlette back
    to the exact original UTF-8. /v2/search/ rejects a non-integer `limit`
    with FastAPI echoing the received value (validation runs before any DB
    access, so the empty scratch DB suffices)."""
    target = b"/v2/search/?q=x&limit=\xc5\xa1e\xc4\x87er"
    code, headers, body = _raw_http_get(lenient_server, target)
    assert code == 422, f"expected a validation 422, got {code}: {body!r}"
    assert headers.get("content-type", "").startswith("application/json")
    payload: dict[str, Any] = json.loads(body)
    echoed = [d.get("input") for d in payload.get("detail", [])]
    assert RAW_QUER in echoed, (
        f"the app did not receive the decoded query value: {payload!r}"
    )


def test_flag_off_default_is_strict_honest_400_unchanged(
    strict_server: int,
) -> None:
    """With the flag unset (the default), the #849 behaviour is unchanged:
    a raw non-ASCII target still gets the honest JSON 400."""
    code, headers, body = _raw_http_get(strict_server, RAW_TARGET_BYTES)
    _assert_honest_json_400(code, headers, body)


def test_flag_off_percent_encoded_still_200(strict_server: int) -> None:
    """Control on the default path: encoded targets were never affected."""
    code, _headers, body = _raw_http_get(strict_server, b"/health?q=%c5%A1e%C4%87er")
    assert code == 200
    assert json.loads(body) == {"status": "healthy"}
