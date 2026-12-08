"""Regression tests for GitHub issue #153 (S3 debt): opt-in acceptance of raw
(un-percent-encoded) UTF-8 request targets — the lenient half of #849.

The bug/debt: both uvicorn HTTP parsers (h11 AND httptools — measured:
evidence/rawutf8-153/repro_output.txt) reject a request target containing raw
non-ASCII bytes at HTTP-parse level, before the ASGI app runs. Issue #849 made
that rejection honest (JSON 400); #153 asks whether to ALSO accept raw UTF-8.

The fix (service/main.py): behind the env flag CJENA_RAW_UTF8_TARGETS
(default OFF), ``data_received`` on BOTH uvicorn HTTP protocol classes is
wrapped at import time (same pattern as the #849 send_400_response override,
so both launch paths are covered). Until the first CRLF of a connection
arrives, bytes are buffered (capped at 64 KiB); then every byte >= 0x80 in
the REQUEST LINE ONLY is rewritten to its %XX percent-encoding before the
strict parser sees it. Headers and bodies pass through untouched.

These tests run the REAL service against a scratch database (never the live
cjena DB): they launch ``uvicorn service.main:app`` on an ephemeral port and
speak raw HTTP over a socket (TestClient/httpx would bypass the uvicorn parser
entirely and prove nothing about this bug).

Coverage:
- flag ON, BOTH parsers: raw ?q=šećer -> 200; request line split across TCP
  segments -> 200 (buffering path); raw UTF-8 in a POST body arrives intact
  (the rewriter must not touch anything after the request line).
- flag OFF (default): raw target still gets the honest JSON 400 — the #849
  behaviour is unchanged (regression guard for the gate itself).
- percent-encoded control: 200 in BOTH modes (valid requests unaffected).
- unit tests for the pure rewriter and the flag parser.
- the install is idempotent (re-importing service.main does not stack a
  second wrapper).

Falsification: revert the service/main.py install and the flag-ON raw tests
fail (raw target -> honest 400 instead of 200); the flag-OFF and
percent-encoded controls still pass.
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
import urllib.request
from pathlib import Path
from typing import Any

import pytest

from tests._db_provision import deprovision, provision_scratch

REPO_ROOT = Path(__file__).resolve().parents[1]

# Raw UTF-8 bytes for "šećer" — the exact bytes a curl client sends for
# ?q=šećer without percent-encoding (issue #153's repro).
RAW_QUERY = b"\xc5\xa1e\xc4\x87er"
ENCODED_QUERY = b"%c5%A1e%C4%87er"

FLAG_ENV = "CJENA_RAW_UTF8_TARGETS"


def _free_port() -> int:
    """An ephemeral port that is free right now (never :3210/:8123/etc.)."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    assert port not in (3210, 3211, 8123, 8125, 8131, 3260)
    return port


def _raw_http_get(port: int, target: bytes) -> tuple[int, dict[str, str], bytes]:
    """Send one raw HTTP/1.1 request with the given (raw) target bytes.

    The request target is sent verbatim — no percent-encoding — which is what
    makes this a test of the HTTP-parse layer rather than of the ASGI app.
    """
    s = socket.create_connection(("127.0.0.1", port), timeout=15)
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


def _raw_http_post(port: int, target: bytes, body: bytes) -> tuple[int, bytes]:
    """Raw HTTP/1.1 POST with the given target bytes and exact body bytes."""
    s = socket.create_connection(("127.0.0.1", port), timeout=15)
    try:
        s.sendall(
            b"POST "
            + target
            + b" HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Type: application/json"
            b"\r\nContent-Length: "
            + str(len(body)).encode("ascii")
            + b"\r\nConnection: close\r\n\r\n"
            + body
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
    head, _, resp_body = data.partition(b"\r\n\r\n")
    return int(head.split(b" ")[1]), resp_body


def _wait_healthy(port: int, proc: subprocess.Popen[Any], log: Any) -> None:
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
                    return
        except (urllib.error.URLError, OSError) as exc:
            last_err = exc
        time.sleep(0.25)
    log.seek(0)
    pytest.fail(
        f"service did not become healthy on :{port} (last error: {last_err}):\n"
        + log.read().decode("utf-8", "replace")[-2000:]
    )


def _launch(raw_utf8_flag: str | None, parser: str, provision: Any) -> Any:
    """Start uvicorn service.main:app on an ephemeral port; yield the port."""
    port = _free_port()
    env = {
        **os.environ,
        "DB_DSN": provision.dsn,
        "V2_DB_DSN": provision.dsn,
        "SKIP_CREATE_TABLES": "true",
        "HOST": "127.0.0.1",
        "DEBUG": "false",
    }
    env.pop("REG_DB_DSN", None)  # hermetic: no ambient registration pool
    if raw_utf8_flag is None:
        env.pop(FLAG_ENV, None)  # default: flag absent -> strict behaviour
    else:
        env[FLAG_ENV] = raw_utf8_flag
    log = tempfile.TemporaryFile(mode="w+b")
    proc = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "uvicorn",
            "service.main:app",
            "--http",
            parser,
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
            "--log-level",
            "info",
        ],
        cwd=REPO_ROOT,
        env=env,
        stdout=log,
        stderr=subprocess.STDOUT,
    )
    try:
        _wait_healthy(port, proc, log)
        yield port
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:  # pragma: no cover - defensive
            proc.kill()
            proc.wait(timeout=10)
        log.close()


@pytest.fixture(scope="module")
def _scratch_db():
    """One scratch DB (with schema) shared by all servers in this module."""
    provision = provision_scratch(with_schema=True)
    try:
        yield provision
    finally:
        deprovision(provision)


@pytest.fixture
def server_flag_on(request, _scratch_db):
    """Real service with CJENA_RAW_UTF8_TARGETS=true, parser from the param."""
    parser = getattr(request, "param", "httptools")
    yield from _launch("true", parser, _scratch_db)


@pytest.fixture
def server_flag_off(_scratch_db):
    """Real service with the flag absent (the default, strict behaviour)."""
    yield from _launch(None, "httptools", _scratch_db)


# ---------------------------------------------------------------------------
# Flag ON: raw UTF-8 targets are accepted.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("server_flag_on", ["httptools", "h11"], indirect=True)
def test_raw_utf8_query_accepted_when_flag_on(server_flag_on: int) -> None:
    """The issue's exact ask: raw ?q=šećer must now WORK (200), on BOTH
    uvicorn parsers, when CJENA_RAW_UTF8_TARGETS is set."""
    code, _headers, body = _raw_http_get(server_flag_on, b"/health?q=" + RAW_QUERY)
    assert code == 200, f"expected 200 with flag on, got {code}: {body!r}"
    assert json.loads(body) == {"status": "healthy"}


@pytest.mark.parametrize("server_flag_on", ["httptools", "h11"], indirect=True)
def test_raw_target_split_across_tcp_segments(server_flag_on: int) -> None:
    """The rewriter buffers until the first CRLF; a request line split across
    two TCP segments (and mid multi-byte character) must still be accepted."""
    port = server_flag_on
    s = socket.create_connection(("127.0.0.1", port), timeout=15)
    try:
        # Split mid-"š" (bytes \xc5 \xa1): exercises the buffer path.
        s.sendall(b"GET /health?q=\xc5")
        time.sleep(0.2)
        s.sendall(
            b"\xa1e\xc4\x87er HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\n\r\n"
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
    code = int(data.split(b" ")[1])
    assert code == 200, (
        f"expected 200 for chunk-split raw target, got {code}: {data[:120]!r}"
    )


@pytest.mark.parametrize("server_flag_on", ["httptools", "h11"], indirect=True)
def test_raw_utf8_in_post_body_untouched_when_flag_on(server_flag_on: int) -> None:
    """Security/scope guard: the rewriter must only touch the REQUEST LINE.
    A POST body carrying raw UTF-8 must arrive at the app byte-intact — the
    Pydantic 422 error echoes the received value verbatim."""
    body = b'{"town":"prelog","lines":"' + RAW_QUERY + b'"}'
    code, resp_body = _raw_http_post(server_flag_on, b"/v2/basket/lines", body)
    assert code == 422, f"expected 422 (wrong list type), got {code}: {resp_body!r}"
    payload = json.loads(resp_body)
    echoed = payload["detail"][0]["input"]
    assert echoed == "šećer", f"body bytes were corrupted: echo={echoed!r}"


@pytest.mark.parametrize("server_flag_on", ["httptools", "h11"], indirect=True)
def test_percent_encoded_unaffected_when_flag_on(server_flag_on: int) -> None:
    """Control: encoded targets are accepted exactly as before — the flag did
    not change acceptance behaviour for valid requests."""
    code, _headers, body = _raw_http_get(server_flag_on, b"/health?q=" + ENCODED_QUERY)
    assert code == 200
    assert json.loads(body) == {"status": "healthy"}


# ---------------------------------------------------------------------------
# Flag OFF (default): strict + honest 400 unchanged (the #849 behaviour).
# ---------------------------------------------------------------------------


def test_raw_utf8_still_honest_400_when_flag_off(server_flag_off: int) -> None:
    """Default behaviour regression guard: with the flag absent, a raw target
    still gets the #849 honest JSON 400 — NOT a 200, NOT an opaque 400."""
    code, headers, body = _raw_http_get(server_flag_off, b"/health?q=" + RAW_QUERY)
    assert code == 400, f"expected 400 with flag off, got {code}"
    assert headers.get("content-type", "").startswith("application/json")
    payload = json.loads(body)
    assert payload.get("error") == "bad_request"
    assert "percent-encoded" in payload.get("detail", "")


def test_percent_encoded_unaffected_when_flag_off(server_flag_off: int) -> None:
    code, _headers, body = _raw_http_get(server_flag_off, b"/health?q=" + ENCODED_QUERY)
    assert code == 200
    assert json.loads(body) == {"status": "healthy"}


# ---------------------------------------------------------------------------
# Unit tests: the pure rewriter and the flag parser (no server needed).
# ---------------------------------------------------------------------------


def test_percent_encode_raw_bytes_semantics() -> None:
    from service.main import percent_encode_raw_bytes

    # Bytes >= 0x80 become uppercase %XX; ASCII passes through unchanged.
    assert percent_encode_raw_bytes(b"\xc5\xa1e") == b"%C5%A1e"
    # CR, LF, space and an existing '%' are ASCII: untouched (no line-structure
    # or double-encoding surprises).
    assert percent_encode_raw_bytes(b"a\r\nb c%d") == b"a\r\nb c%d"
    # Already-encoded targets are pure ASCII: bit-identical pass-through.
    assert percent_encode_raw_bytes(b"/health?q=%c5%A1") == b"/health?q=%c5%A1"
    assert percent_encode_raw_bytes(b"") == b""


def test_flag_parsing(monkeypatch: pytest.MonkeyPatch) -> None:
    from service.main import raw_utf8_enabled

    for truthy in ("1", "true", "TRUE", "Yes", "on", " on "):
        monkeypatch.setenv(FLAG_ENV, truthy)
        assert raw_utf8_enabled() is True, f"{truthy!r} should enable"
    for falsy in ("0", "false", "no", "off", "", "  ", "maybe"):
        monkeypatch.setenv(FLAG_ENV, falsy)
        assert raw_utf8_enabled() is False, f"{falsy!r} should not enable"
    monkeypatch.delenv(FLAG_ENV, raising=False)
    assert raw_utf8_enabled() is False  # default OFF


def test_install_is_idempotent(monkeypatch: pytest.MonkeyPatch) -> None:
    """With the flag on, re-importing service.main must not stack a second
    data_received wrapper (the __cjena153__ marker makes the install
    idempotent, like the #849 override)."""
    import importlib

    monkeypatch.setenv(FLAG_ENV, "true")
    import service.main as main_mod

    importlib.reload(main_mod)
    from uvicorn.protocols.http.h11_impl import H11Protocol
    from uvicorn.protocols.http.httptools_impl import HttpToolsProtocol

    for cls in (HttpToolsProtocol, H11Protocol):
        wrapped = cls.data_received
        assert getattr(wrapped, "__cjena153__", False), (
            f"{cls.__name__}.data_received is not the #153 wrapper"
        )
        first = wrapped
        importlib.reload(main_mod)
        assert cls.data_received is first, "reload stacked a second wrapper"
