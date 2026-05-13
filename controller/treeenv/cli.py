"""`treeenv` — the simple interaction portal for the TreeEnv controller.

This is the thin client that the user reaches for. Two kinds of
subcommands:

- *control plane* — `new`, `restore`, `snap`, `switch`, `rm`, `ls`,
  `tree`. These talk to the controller over HTTP. They return strings,
  not session state.

- *interaction* — `attach`, `exec`, `py`. `attach` opens a local PTY
  proxy onto the env's in-container `bash -i`. `exec` and `py` are
  one-shot dispatch sugar over the MCP `tools/call` endpoint.

The marquee command is `treeenv restore <snap_id>`: it spins up an env
from a snapshot and prints the attach socket path on stdout, ready to
pipe into `treeenv attach -`.

Usage examples (matching what the user spelled out):

    $ treeenv up                            # start controller as root
    $ treeenv new                           # fresh env from default bundle
    env-abc123  /var/lib/treeenv/sockets/env-abc123.sock
    $ treeenv attach env-abc123             # opens an interactive shell
    $ treeenv snap env-abc123               # take a snapshot
    snap-deadbeef
    $ treeenv restore snap-deadbeef         # restore -> new env + path
    env-fedcba9  /var/lib/treeenv/sockets/env-fedcba9.sock
    $ treeenv attach env-fedcba9            # interact with the restored env
"""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import select
import shlex
import signal
import socket
import struct
import sys
import termios
import time
import tty
import urllib.error
import urllib.request

DEFAULT_URL = "http://127.0.0.1:8000"
DEFAULT_BUNDLE = "/var/lib/treeenv/bundles/test"


# ===================== HTTP helpers =================================

def _http(method: str, url: str, body: dict | None = None,
          timeout: float = 60.0) -> dict:
    data = None
    headers = {"Content-Type": "application/json"}
    if body is not None:
        data = json.dumps(body).encode()
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read()
            if not raw:
                return {}
            return json.loads(raw)
    except urllib.error.HTTPError as e:
        msg = e.read().decode(errors="replace")
        sys.exit(f"error: {e.code} {e.reason}: {msg}")
    except urllib.error.URLError as e:
        sys.exit(f"error: controller not reachable at {url}: {e.reason}")


def _ctrl(args) -> str:
    return args.controller_url.rstrip("/")


# ===================== subcommands ==================================

def cmd_up(args) -> int:
    """Start the controller via scripts/run_controller.sh."""
    here = os.path.dirname(os.path.abspath(__file__))
    repo = os.path.abspath(os.path.join(here, "..", ".."))
    script = os.path.join(repo, "scripts", "run_controller.sh")
    if not os.path.isfile(script):
        sys.exit(f"can't find {script}")
    os.execv("/bin/bash", ["bash", script])
    return 0  # unreachable


def cmd_new(args) -> int:
    r = _http("POST", f"{_ctrl(args)}/env-instance",
              {"bundle_path": args.bundle, "lazy_pages": args.lazy_pages})
    if args.json:
        print(json.dumps(r))
    else:
        print(f"{r['env_id']}\t{r['attach_path']}")
    return 0


def cmd_restore(args) -> int:
    r = _http("POST", f"{_ctrl(args)}/v1/restore",
              {"snapshot_id": args.snapshot_id, "lazy_pages": args.lazy_pages})
    if args.json:
        print(json.dumps(r))
    else:
        print(f"{r['env_id']}\t{r['attach_path']}")
    return 0


def cmd_snap(args) -> int:
    r = _http("POST", f"{_ctrl(args)}/env-instance/{args.env_id}/snapshot")
    if args.json:
        print(json.dumps(r))
    else:
        print(r["snapshot_id"])
    return 0


def cmd_switch(args) -> int:
    r = _http("POST", f"{_ctrl(args)}/v1/switch",
              {"from_env_id": args.env_id, "to_snapshot": args.snapshot_id,
               "lazy_pages": args.lazy_pages})
    if args.json:
        print(json.dumps(r))
    else:
        print(f"{r['new_env_id']}\t{r['attach_path']}")
    return 0


def cmd_rm(args) -> int:
    _http("DELETE", f"{_ctrl(args)}/env-instance/{args.env_id}")
    return 0


def cmd_ls(args) -> int:
    r = _http("GET", f"{_ctrl(args)}/tree")
    if args.json:
        print(json.dumps(r))
        return 0
    live_ids = {l["env_id"] for l in r.get("live", [])}
    for e in r.get("env_instances", []):
        live = "LIVE" if e["id"] in live_ids else "    "
        print(f"{live}  {e['id']}  root={e['root_snapshot_id']}  "
              f"branched_from={e.get('branched_from') or '-'}")
    return 0


def cmd_tree(args) -> int:
    r = _http("GET", f"{_ctrl(args)}/tree")
    if args.json:
        print(json.dumps(r))
        return 0
    snaps = {s["id"]: s for s in r.get("snapshots", [])}
    children: dict[str | None, list[str]] = {}
    for s in snaps.values():
        children.setdefault(s.get("parent_id"), []).append(s["id"])
    live_leaves = {l["leaf_snapshot_id"]: l["env_id"]
                   for l in r.get("live", [])}

    def walk(sid: str, depth: int) -> None:
        s = snaps[sid]
        live_mark = f"  *LIVE {live_leaves[sid]}*" if sid in live_leaves else ""
        size_kb = s["dump_bytes"] / 1024
        print(f"{'  ' * depth}{sid}  {s['kind']}  {size_kb:7.1f} KB{live_mark}")
        for c in children.get(sid, []):
            walk(c, depth + 1)

    for root in children.get(None, []):
        walk(root, 0)
    return 0


def cmd_exec(args) -> int:
    """One-shot shell exec via the MCP tools/call endpoint."""
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "exec_shell",
                       "arguments": {"command": args.command,
                                     "timeout": args.timeout,
                                     "auto_snapshot": not args.no_snapshot}}}
    r = _http("POST", f"{_ctrl(args)}/env-instance/{args.env_id}/mcp", body)
    if "error" in r:
        sys.exit(f"error: {r['error']}")
    out = r["result"]
    sys.stdout.write(out.get("stdout", ""))
    if out.get("stderr"):
        sys.stderr.write(out["stderr"])
    return int(out.get("exit_code", 0) or 0)


def cmd_py(args) -> int:
    """One-shot exec_python via the MCP tools/call endpoint."""
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "exec_python",
                       "arguments": {"code": args.code,
                                     "timeout": args.timeout,
                                     "auto_snapshot": not args.no_snapshot}}}
    r = _http("POST", f"{_ctrl(args)}/env-instance/{args.env_id}/mcp", body)
    if "error" in r:
        sys.exit(f"error: {r['error']}")
    out = r["result"]
    sys.stdout.write(out.get("stdout", ""))
    if out.get("stderr"):
        sys.stderr.write(out["stderr"])
    if out.get("error"):
        sys.stderr.write(out["error"])
        return 1
    return 0


# ===================== attach (PTY proxy) ============================

def _resolve_attach_path(args) -> str:
    """Either user passed a literal path or an env_id."""
    arg = args.target
    if arg.startswith("/") or os.path.exists(arg):
        return arg
    # treat as env_id
    r = _http("GET", f"{_ctrl(args)}/env-instance/{arg}")
    p = r.get("attach_path")
    if not p:
        sys.exit(f"env {arg} has no attach socket (not live?)")
    return p


def _send_input(s: socket.socket, data: bytes) -> None:
    """Framed payload: opcode 0x00 + 4-byte LE len + data."""
    s.sendall(b"\x00" + len(data).to_bytes(4, "little") + data)


def _send_winsize(s: socket.socket, rows: int, cols: int) -> None:
    s.sendall(b"\x01" + struct.pack(">HH", rows, cols))


def _get_terminal_winsize() -> tuple[int, int]:
    try:
        buf = fcntl.ioctl(sys.stdin.fileno(), termios.TIOCGWINSZ, b"\x00" * 8)
        rows, cols, _, _ = struct.unpack("HHHH", buf)
        return rows, cols
    except OSError:
        return 24, 80


def cmd_attach(args) -> int:
    """Open an interactive PTY session to the env's sentinel shell."""
    path = _resolve_attach_path(args)
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        s.connect(path)
    except (FileNotFoundError, ConnectionRefusedError) as e:
        sys.exit(f"attach failed: {path}: {e}")

    stdin_is_tty = sys.stdin.isatty()
    old_attrs = None
    if stdin_is_tty:
        old_attrs = termios.tcgetattr(sys.stdin.fileno())
        tty.setraw(sys.stdin.fileno())
        rows, cols = _get_terminal_winsize()
        _send_winsize(s, rows, cols)

        # Resize-on-SIGWINCH.
        def _on_winch(_sig, _frm):
            try:
                _send_winsize(s, *_get_terminal_winsize())
            except OSError:
                pass
        signal.signal(signal.SIGWINCH, _on_winch)

    print(f"\r\n[treeenv] attached to {path} — Ctrl-]  to detach\r\n",
          file=sys.stderr, flush=True)

    EOT = b"\x1d"  # Ctrl-]  → local detach
    try:
        while True:
            rlist, _, _ = select.select([sys.stdin, s], [], [])
            if s in rlist:
                try:
                    data = s.recv(65536)
                except OSError:
                    break
                if not data:
                    break
                os.write(sys.stdout.fileno(), data)
            if sys.stdin in rlist:
                try:
                    chunk = os.read(sys.stdin.fileno(), 65536)
                except OSError:
                    break
                if not chunk:
                    break
                if EOT in chunk:
                    chunk = chunk[: chunk.index(EOT)]
                    if chunk:
                        _send_input(s, chunk)
                    break
                _send_input(s, chunk)
    finally:
        if old_attrs is not None:
            termios.tcsetattr(sys.stdin.fileno(), termios.TCSADRAIN, old_attrs)
        try:
            s.close()
        except OSError:
            pass
        sys.stderr.write("\r\n[treeenv] detached\r\n")
    return 0


# ===================== parser =======================================

def _add_common(p: argparse.ArgumentParser) -> None:
    p.add_argument("--controller-url", default=os.environ.get(
        "TREEENV_URL", DEFAULT_URL))
    p.add_argument("--json", action="store_true", help="emit raw JSON")


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="treeenv",
                                description="TreeEnv controller client")
    sub = p.add_subparsers(dest="cmd", required=True)

    sp = sub.add_parser("up", help="start the controller as root")
    sp.set_defaults(func=cmd_up)

    sp = sub.add_parser("new", help="create a fresh env from a bundle")
    _add_common(sp)
    sp.add_argument("--bundle", default=DEFAULT_BUNDLE)
    sp.add_argument("--lazy-pages", action="store_true")
    sp.set_defaults(func=cmd_new)

    sp = sub.add_parser("restore", help="restore from a snapshot, "
                                        "print attach path")
    _add_common(sp)
    sp.add_argument("snapshot_id")
    sp.add_argument("--lazy-pages", action="store_true")
    sp.set_defaults(func=cmd_restore)

    sp = sub.add_parser("snap", help="take a snapshot of a live env")
    _add_common(sp)
    sp.add_argument("env_id")
    sp.set_defaults(func=cmd_snap)

    sp = sub.add_parser("switch", help="atomic dump + restore to a snapshot")
    _add_common(sp)
    sp.add_argument("env_id")
    sp.add_argument("snapshot_id")
    sp.add_argument("--lazy-pages", action="store_true")
    sp.set_defaults(func=cmd_switch)

    sp = sub.add_parser("rm", help="destroy a live env")
    _add_common(sp)
    sp.add_argument("env_id")
    sp.set_defaults(func=cmd_rm)

    sp = sub.add_parser("ls", help="list env-instances")
    _add_common(sp)
    sp.set_defaults(func=cmd_ls)

    sp = sub.add_parser("tree", help="print the snapshot tree")
    _add_common(sp)
    sp.set_defaults(func=cmd_tree)

    sp = sub.add_parser("attach", help="interactive PTY session "
                                       "(env_id or socket path)")
    _add_common(sp)
    sp.add_argument("target", help="env_id or attach socket path")
    sp.set_defaults(func=cmd_attach)

    sp = sub.add_parser("exec", help="one-shot shell command")
    _add_common(sp)
    sp.add_argument("env_id")
    sp.add_argument("command")
    sp.add_argument("--timeout", type=float, default=30.0)
    sp.add_argument("--no-snapshot", action="store_true",
                    help="leader mode — skip the post-exec CRIU dump")
    sp.set_defaults(func=cmd_exec)

    sp = sub.add_parser("py", help="one-shot Python in the env's sentinel REPL")
    _add_common(sp)
    sp.add_argument("env_id")
    sp.add_argument("code")
    sp.add_argument("--timeout", type=float, default=30.0)
    sp.add_argument("--no-snapshot", action="store_true",
                    help="leader mode — skip the post-call CRIU dump")
    sp.set_defaults(func=cmd_py)

    return p


def main() -> int:
    args = build_parser().parse_args()
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
