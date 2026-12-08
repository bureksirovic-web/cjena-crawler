# ruff: noqa: E401, E701, E702
import socket, subprocess, sys, time

with socket.socket() as s:
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
proc = subprocess.Popen(
    [sys.executable, "-m", "daphne", "-p", str(port), "daphne_app:app"],
    stdout=subprocess.DEVNULL,
    stderr=subprocess.STDOUT,
)
time.sleep(3)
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
    print(
        "daphne raw target:",
        data.split(b"\r\n")[0],
        "| body:",
        data.split(b"\r\n\r\n", 1)[1][:60] if b"\r\n\r\n" in data else data[:80],
    )
finally:
    proc.terminate()
    proc.wait(timeout=5)
