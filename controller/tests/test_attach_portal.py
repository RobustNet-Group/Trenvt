"""Smoke test for the PTY attach portal.

Verifies the wire format and the marquee restore→attach loop:

  1. Create a fresh env. POST returns an attach_path.
  2. Connect to attach_path, send winsize + a shell command,
     read back the prompt and the command output.
  3. Detach (close socket); the lazy bash inside the container should
     exit so the next snapshot dump sees a clean process tree.
  4. Set some state via the JSON REPL (independent of the PTY).
  5. Snapshot, then POST /v1/restore — assert the response carries
     attach_path and env_id.
  6. Verify the restored env still has the state (so we know the
     snapshot was valid).
  7. Attach to the restored env and run a fresh shell command —
     proves PTY works after a restore.
  8. Tear both envs down.

Assumes the controller is running at http://127.0.0.1:8000.

Must run as root: the attach symlink at
/var/lib/treeenv/sockets/<env>.sock points into /proc/<pid>/root/tmp/...
which only root can traverse.
"""

from __future__ import annotations

import json
import select
import socket
import struct
import sys
import time

import httpx

BASE = "http://127.0.0.1:8000"
BUNDLE = "/var/lib/treeenv/bundles/test"


# ---------- attach wire helpers ----------

def _send_input(s: socket.socket, data: bytes) -> None:
    """opcode 0x00 + 4-byte LE length + payload → write to pty."""
    s.sendall(b"\x00" + len(data).to_bytes(4, "little") + data)


def _send_winsize(s: socket.socket, rows: int, cols: int) -> None:
    """opcode 0x01 + 2-byte BE rows + 2-byte BE cols → TIOCSWINSZ."""
    s.sendall(b"\x01" + struct.pack(">HH", rows, cols))


def _drain(s: socket.socket, timeout: float = 0.5) -> bytes:
    """Read everything the pty emits within `timeout` of silence."""
    buf = b""
    while True:
        r, _, _ = select.select([s], [], [], timeout)
        if not r:
            return buf
        chunk = s.recv(65536)
        if not chunk:
            return buf
        buf += chunk


def _attach_exec(attach_path: str, command: bytes,
                 expect: bytes, timeout: float = 3.0) -> bytes:
    """Open the attach socket, send winsize + command, return all output
    received within `timeout`. Raises if `expect` not in the output."""
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    # The sentinel binds /tmp/attach.sock a few ms after the env-instance
    # is created; retry the connect briefly (same pattern the controller's
    # own _sentinel_call uses) so we don't race socket creation.
    deadline = time.monotonic() + 5.0
    while True:
        try:
            s.connect(attach_path)
            break
        except (FileNotFoundError, ConnectionRefusedError) as e:
            if time.monotonic() > deadline:
                raise RuntimeError(f"could not connect to {attach_path}: {e}") from e
            time.sleep(0.02)
    try:
        _send_winsize(s, 24, 80)
        # Drain initial banner (busybox sh prints one).
        _drain(s, 0.3)
        _send_input(s, command)
        deadline = time.monotonic() + timeout
        buf = b""
        while time.monotonic() < deadline:
            chunk = _drain(s, 0.3)
            if not chunk:
                break
            buf += chunk
            if expect in buf:
                break
        if expect not in buf:
            raise AssertionError(
                f"expected {expect!r} in PTY output, got {buf!r}"
            )
        return buf
    finally:
        s.close()


# ---------- assertion helpers ----------

def ok(label: str, val=None) -> None:
    if val is None:
        print(f"  OK  {label}")
    else:
        print(f"  OK  {label}: {val!r}")


def main() -> int:
    print("=== PTY attach portal smoke ===")
    c = httpx.Client(timeout=60)

    # ---- 1. fresh env ----
    print("\n-- creating a fresh env --")
    r = c.post(f"{BASE}/env-instance", json={"bundle_path": BUNDLE}).json()
    env_id = r["env_id"]
    attach_path = r["attach_path"]
    assert env_id and attach_path, r
    ok("env_id", env_id)
    ok("attach_path", attach_path)
    assert attach_path.startswith("/var/lib/treeenv/sockets/"), attach_path
    ok("attach_path under sockets/")

    # ---- 2. attach + exec a shell command ----
    print("\n-- attach #1: exec a shell command on fresh env --")
    out = _attach_exec(attach_path,
                       b"echo PTY_WORKS=$((1+2))\n",
                       b"PTY_WORKS=3")
    ok("PTY_WORKS=3 echoed via pty", out[-80:].decode(errors="replace").strip())

    # Give the sentinel a beat to reap the dead bash before we snapshot.
    time.sleep(0.2)

    # ---- 3. set state via REPL (independent of PTY) ----
    print("\n-- setting state via the JSON REPL --")
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "exec_python",
                       "arguments": {"code": "import os; os.environ['X']='hello'; print('set')"}}}
    r = c.post(f"{BASE}/env-instance/{env_id}/mcp", json=body).json()
    assert "result" in r, r
    ok("REPL set os.environ['X']=hello")

    # ---- 4. snapshot ----
    print("\n-- snapshot after detach --")
    r = c.post(f"{BASE}/env-instance/{env_id}/snapshot").json()
    snap_id = r["snapshot_id"]
    ok("snapshot_id", snap_id)
    ok(f"dump_bytes={r['dump_bytes']} checkpoint_ms={r['checkpoint_ms']:.1f}")

    # ---- 5. restore — returns attach path directly ----
    print("\n-- restore from snapshot via POST /v1/restore --")
    r = c.post(f"{BASE}/v1/restore", json={"snapshot_id": snap_id}).json()
    new_env_id = r["env_id"]
    new_attach = r["attach_path"]
    assert new_env_id and new_env_id != env_id, r
    ok("restored env_id", new_env_id)
    ok("restored attach_path", new_attach)
    assert new_attach.endswith(f"/{new_env_id}.sock"), new_attach

    # ---- 6. verify state survived via REPL ----
    print("\n-- verify os.environ['X'] survived restore --")
    body["params"]["arguments"]["code"] = (
        "import os, sys\n"
        "sys.stdout.write(os.environ.get('X','MISSING'))\n"
    )
    r = c.post(f"{BASE}/env-instance/{new_env_id}/mcp", json=body).json()
    got = r["result"]["stdout"]
    if got != "hello":
        raise AssertionError(f"state not preserved: stdout={got!r}")
    ok("os.environ['X'] preserved across restore", got)

    # ---- 7. attach to the restored env ----
    print("\n-- attach #2: exec on the restored env --")
    out = _attach_exec(new_attach,
                       b"echo BRANCH_PTY=$((10+1))\n",
                       b"BRANCH_PTY=11")
    ok("BRANCH_PTY=11 echoed via pty on restored env",
       out[-80:].decode(errors="replace").strip())

    # ---- 8. cleanup ----
    print("\n-- cleanup --")
    c.delete(f"{BASE}/env-instance/{env_id}")
    c.delete(f"{BASE}/env-instance/{new_env_id}")
    ok("envs destroyed")

    print("\n=== PASS ===")
    return 0


if __name__ == "__main__":
    sys.exit(main())
