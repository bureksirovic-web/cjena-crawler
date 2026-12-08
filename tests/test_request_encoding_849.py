"""Regression tests for GitHub issue #849 (S3): raw non-ASCII query strings.

The bug: ``GET /v2/search?q=šećer`` with RAW (un-percent-encoded) non-ASCII
bytes in the request target got a bare 400 with an opaque body, because
uvicorn's HTTP parser (h11 or httptools — measured: BOTH reject raw non-ASCII
before the ASGI app is invoked) rejects the request line at HTTP-parse level.
Percent-encoded ``?q=%c5%A1e%C4%87er`` worked (200). Croatian diacritics are
central to the product, so non-browser clients need an honest error.

The fix (service/main.py): uvicorn's ``send_400_response`` — the single method
both protocol classes call on a parse error — is overridden at import time to
answer with ``{"error": "bad_request", "detail": "query string must be
percent-encoded (RFC 3986)"}`` as ``application/json``.

These tests run the REAL service against a scratch database (never the live
cjena DB): they launch ``uvicorn service.main:app`` — the same launch shape as
the rig demo processes — on an ephemeral port, and speak raw HTTP to it over a
socket (TestClient/httpx would bypass the uvicorn parser entirely and prove
nothing about this bug).

Falsification: revert the service/main.py fix and the raw-non-ASCII tests fail
(the body becomes uvicorn's opaque text/plain "Invalid HTTP request
received."); the percent-encoded control still passes, proving the fix did not
change acceptance behaviour for valid requests.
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

# The issue's prescribed honest body (issue #849, "Proposed fix" 1).
EXPECTED_ERROR = "bad_request"
EXPECTED_DETAIL_HINTS = ("percent-encoded", "RFC 3986")

# Raw UTF-8 bytes for "šećer" (U+0161 U+0065 U+0107 U+0065 U+0072) — the exact
# bytes a curl client sends for ?q=šećer without --data-urlencode.
RAW_TARGET = b"/v2/search?q=\xc5\xa1e\xc4\x87er&town=prelog"
ENCODED_TARGET = b"/v2/search?q=%c5%A1e%C4%87er&town=prelog"


def _free_port() -> int:
    """An ephemeral port that is free right now (never :3210/:8123/etc.)."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    assert port not in (3210, 3211, 8123, 8125, 8131, 3260)
    return port


def _raw_http_get(port: int, target: bytes) -> tuple[int, dict[str, str], bytes]:
    """Send one raw HTTP/1.1 request with the given (raw) target bytes.

    Returns (status_code, lowercased headers, body). The request target is
    sent verbatim — no percent-encoding — which is what makes this a test of
    the HTTP-parse layer rather than of the ASGI app.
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


@pytest.fixture(scope="module")
def api_server() -> Any:
    """Run the real service on an ephemeral port against a scratch DB.

    The scratch database is provisioned per-run with a private role
    (tests/_db_provision.py, issue #193 pattern); the live cjena DB is never
    touched. SKIP_CREATE_TABLES=true because the schema is applied out-of-band
    in production and this test only needs the pools to connect (the 400 is
    produced before routing, and /health touches no tables).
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


def test_raw_non_ascii_query_gets_honest_json_400(api_server: int) -> None:
    """The issue's exact repro: raw ?q=šećer must not be a silent 400."""
    code, headers, body = _raw_http_get(api_server, RAW_TARGET)
    _assert_honest_json_400(code, headers, body)


def test_raw_non_ascii_on_any_path_is_parse_level(api_server: int) -> None:
    """The rejection is at HTTP-parse level, not route-specific: /health too."""
    code, headers, body = _raw_http_get(api_server, b"/health?q=\xc5\xa1e\xc4\x87er")
    _assert_honest_json_400(code, headers, body)


def test_percent_encoded_query_still_works(api_server: int) -> None:
    """Control: an encoded non-ASCII target is accepted — the fix did not
    change acceptance behaviour for valid requests (issue #849 evidence:
    percent-encoded ?q=%c5%A1e%C4%87er returns 200)."""
    code, _headers, body = _raw_http_get(api_server, b"/health?q=%c5%A1e%C4%87er")
    assert code == 200
    assert json.loads(body) == {"status": "healthy"}


def test_patch_is_installed_and_idempotent() -> None:
    """The import-time override is in place on BOTH uvicorn parsers and
    re-importing service.main does not stack a second override."""
    import importlib

    import service.main as main_mod

    from uvicorn.protocols.http.h11_impl import H11Protocol
    from uvicorn.protocols.http.httptools_impl import HttpToolsProtocol

    before = {cls: cls.send_400_response for cls in (HttpToolsProtocol, H11Protocol)}
    for cls, method in before.items():
        assert getattr(method, "__cjena849__", False), (
            f"{cls.__name__}.send_400_response is not the honest-400 override"
        )
    importlib.reload(main_mod)
    for cls, method in before.items():
        # Re-importing service.main must not stack a second override: the
        # marker check makes the install idempotent, so the method object
        # is bit-identical after a reload.
        assert cls.send_400_response is method
