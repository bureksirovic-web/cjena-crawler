"""Reproduction for cjena-crawler#153 step 1: do BOTH uvicorn parsers reject
raw (un-percent-encoded) UTF-8 request targets with a bare 400?

Runs the REAL service (uvicorn service.main:app) on ephemeral ports against a
scratch DB (tests/_db_provision, never the live cjena DB), once with
--http h11 and once with --http httptools, and sends raw HTTP over a socket.
Raw target GET /v2/search?q=<raw UTF-8 šećer> and percent-encoded control.
"""

import os
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT))

from tests._db_provision import deprovision, provision_scratch  # noqa: E402

RAW_TARGET = b"/v2/search?q=\xc5\xa1e\xc4\x87er&town=prelog"
# Encoded control hits /health (no tables needed; the scratch DB runs with
# SKIP_CREATE_TABLES=true) — the point is that the ENCODED target passes the
# parser and reaches the ASGI app, while the raw one never does.
ENCODED_TARGET = b"/health?q=%c5%A1e%C4%87er"
RAW_CONTROL = b"/health?q=\xc5\xa1e\xc4\x87er"


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    assert port not in (3210, 3211, 8123, 8125, 8131, 3260)
    return port


def raw_get(port: int, target: bytes):
    s = socket.create_connection(("127.0.0.1", port), timeout=10)
    try:
        s.sendall(
            b"GET "
            + target
            + b" HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\n\r\n"
        )
        chunks = []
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


def run_server(parser: str, provision):
    port = free_port()
    env = {
        **os.environ,
        "DB_DSN": provision.dsn,
        "V2_DB_DSN": provision.dsn,
        "SKIP_CREATE_TABLES": "true",
        "HOST": "127.0.0.1",
        "DEBUG": "false",
    }
    env.pop("REG_DB_DSN", None)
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
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                log.seek(0)
                raise RuntimeError(
                    f"uvicorn exited early:\n{log.read().decode('utf-8', 'replace')[-2000:]}"
                )
            try:
                with urllib.request.urlopen(
                    f"http://127.0.0.1:{port}/health", timeout=2
                ) as resp:
                    if resp.status == 200:
                        break
            except (urllib.error.URLError, OSError):
                pass
            time.sleep(0.25)
        else:
            raise RuntimeError("service never became healthy")

        print(f"=== parser={parser} port={port} ===")
        for label, target in (
            ("raw /v2/search?q=šećer", RAW_TARGET),
            ("raw /health?q=šećer", RAW_CONTROL),
            ("encoded /health (control)", ENCODED_TARGET),
        ):
            code, headers, body = raw_get(port, target)
            print(f"{label:32s} -> {code} content-type={headers.get('content-type')!r}")
            print(f"    body: {body[:160]!r}")
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=10)
        log.close()


def main() -> None:
    provision = provision_scratch(with_schema=False)
    try:
        for parser in ("h11", "httptools"):
            run_server(parser, provision)
    finally:
        deprovision(provision)


if __name__ == "__main__":
    main()
