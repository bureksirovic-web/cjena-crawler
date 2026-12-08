# ruff: noqa: E401, E701, E702
import socket, subprocess, sys, time

with socket.socket() as s:
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
proc = subprocess.Popen(
    [
        sys.executable,
        "-m",
        "hypercorn",
        "--bind",
        f"127.0.0.1:{port}",
        "daphne_app:app",
    ],
    stdout=subprocess.DEVNULL,
    stderr=subprocess.STDOUT,
)
time.sleep(4)
try:
    c = socket.create_connection(("127.0.0.1", port), timeout=5)
    c.sendall(
        b"GET /?q=\xc5\xa1e\xc4\x87er HTTP/1.1\r\nHost: h\r\nConnection: close\r\n\r\n"
    )
    data = b""
    while True:
        ch = c.recv(4096)
        if not ch:
            break
        data += ch
    c.close()
    print("hypercorn raw target:", data.split(b"\r\n")[0])
finally:
    proc.terminate()
    try:
        proc.wait(timeout=5)
    except Exception:
        proc.kill()
