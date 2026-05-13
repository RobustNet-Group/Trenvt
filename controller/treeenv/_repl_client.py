#!/usr/bin/env python3
"""Host-side helper for talking to a container's sentinel REPL.

Run via sudo because /proc/<pid>/root/tmp/repl.sock for a root-owned
container is not reachable as uid 1000.

Argv:  <host_pid>  [<timeout_seconds>]
Stdin:  UTF-8 code chunk
Stdout: JSON response from the sentinel (or {"error": "..."} on
        connection failure)
Exit:   0 on success, 1 on hard failure.
"""

import json
import socket
import sys
import time


def recv_all(s: socket.socket, n: int) -> bytes:
    buf = b""
    while len(buf) < n:
        chunk = s.recv(n - len(buf))
        if not chunk:
            raise IOError("socket closed early")
        buf += chunk
    return buf


def main() -> int:
    if len(sys.argv) < 2:
        sys.stderr.write("usage: _repl_client.py <host_pid> [timeout]\n")
        return 2
    host_pid = int(sys.argv[1])
    timeout = float(sys.argv[2]) if len(sys.argv) > 2 else 30.0

    sock_path = f"/proc/{host_pid}/root/tmp/repl.sock"

    # On a fresh restore the sentinel takes a brief moment to be back in
    # accept(). Retry the connection up to a short deadline.
    deadline = time.monotonic() + min(timeout, 5.0)
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(timeout)
    last_err: Exception | None = None
    while time.monotonic() < deadline:
        try:
            s.connect(sock_path)
            break
        except (FileNotFoundError, ConnectionRefusedError) as e:
            last_err = e
            time.sleep(0.01)
    else:
        sys.stdout.write(json.dumps({"error": f"connect failed: {last_err}"}))
        return 1

    payload = sys.stdin.buffer.read()
    s.sendall(len(payload).to_bytes(4, "little"))
    s.sendall(payload)

    hdr = recv_all(s, 4)
    n = int.from_bytes(hdr, "little")
    body = recv_all(s, n)
    sys.stdout.buffer.write(body)
    return 0


if __name__ == "__main__":
    sys.exit(main())
