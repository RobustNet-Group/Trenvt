#!/usr/bin/env python3
"""Long-running Python sentinel for TreeEnv — PID 1 of the container.

It provides three things, all CRIU-checkpointable in one shot because
they live in the same process tree:

1. A JSON REPL on /tmp/repl.sock (length-prefixed frames). Used by the
   controller for exec_python / list_tools / call_tool. AEnv-shaped.

2. A PTY-attached interactive shell on /tmp/attach.sock. The sentinel
   spawns `bash -i` on a pty pair (master held by the sentinel, slave
   wired to bash stdin/stdout/stderr). Any client that connects to
   /tmp/attach.sock gets a bidirectional byte stream to bash.

   Both ends of the pty live inside the container, so CRIU dumps them
   natively. After branch/restore, the bash is still there with its
   cwd, env vars, and history — just reconnect to the attach socket.

3. The @register_tool / @register_function / @register_reward registries
   loaded from /root/env/*. Decorators injected as builtins and as a
   `treeenv_env` pseudo-module to mirror AEnv's import surface.

Layout: a small accept-loop thread per socket. All client work is
short-lived inside `_serve_repl` / `_serve_attach`; the sentinel itself
just routes.
"""

import builtins
import contextlib
import fcntl
import importlib.util
import inspect
import io
import json
import os
import pty
import select
import signal
import socket
import struct
import sys
import termios
import threading
import traceback
import types
from typing import Any, Callable, get_type_hints

REPL_SOCK = "/tmp/repl.sock"
ATTACH_SOCK = "/tmp/attach.sock"
ENV_DIR = "/root/env"
ENV_MAIN_CANDIDATES = ("main.py", "env.py", "__init__.py")

# Registries — populated by @register_* decorators in user code.
_TOOLS: dict[str, dict] = {}
_FUNCTIONS: dict[str, dict] = {}
_REWARDS: dict[str, Callable] = {}


# ===================== schema generation ============================

_PY_TO_JSON_TYPE = {
    str: "string", int: "integer", float: "number", bool: "boolean",
    list: "array", dict: "object",
}


def _json_type_for(anno) -> str:
    return _PY_TO_JSON_TYPE.get(anno, "string")


def _build_schema(fn: Callable) -> dict:
    sig = inspect.signature(fn)
    try:
        hints = get_type_hints(fn)
    except Exception:
        hints = {}
    props: dict[str, Any] = {}
    required: list[str] = []
    for name, param in sig.parameters.items():
        if name in ("self", "cls"):
            continue
        anno = hints.get(name, str)
        entry: dict[str, Any] = {"type": _json_type_for(anno)}
        if param.default is inspect.Parameter.empty:
            required.append(name)
        else:
            entry["default"] = param.default
        props[name] = entry
    schema: dict[str, Any] = {"type": "object", "properties": props}
    if required:
        schema["required"] = required
    return schema


# ===================== decorators exposed to user code ==============

def register_tool(fn: Callable) -> Callable:
    """Mark a function as an MCP-callable tool."""
    _TOOLS[fn.__name__] = {"fn": fn,
                           "description": inspect.getdoc(fn) or "",
                           "schema": _build_schema(fn)}
    return fn


def register_function(fn: Callable) -> Callable:
    _FUNCTIONS[fn.__name__] = {"fn": fn,
                               "description": inspect.getdoc(fn) or "",
                               "schema": _build_schema(fn)}
    return fn


def register_reward(fn: Callable) -> Callable:
    _REWARDS[fn.__name__] = fn
    return fn


builtins.register_tool = register_tool        # type: ignore[attr-defined]
builtins.register_function = register_function  # type: ignore[attr-defined]
builtins.register_reward = register_reward     # type: ignore[attr-defined]

_pseudo = types.ModuleType("treeenv_env")
_pseudo.register_tool = register_tool
_pseudo.register_function = register_function
_pseudo.register_reward = register_reward
sys.modules["treeenv_env"] = _pseudo


# ===================== user-env load =================================

USER_NS: dict[str, Any] = {"__name__": "__env__", "__builtins__": builtins}


def _load_user_env() -> str | None:
    if not os.path.isdir(ENV_DIR):
        return None
    sys.path.insert(0, ENV_DIR)
    for name in ENV_MAIN_CANDIDATES:
        path = os.path.join(ENV_DIR, name)
        if os.path.isfile(path):
            try:
                with open(path) as f:
                    code = f.read()
                exec(compile(code, path, "exec"), USER_NS)
                return path
            except Exception:
                traceback.print_exc(file=sys.stderr)
                return None
    return None


# ===================== JSON REPL handlers ===========================

MAX_REPR = 1024


# Containers larger than this are summarized, never repr()'d — see below.
MAX_CONTAINER = 256


def _serialize_ns(ns: dict) -> dict:
    visible: dict[str, str] = {}
    for k, v in ns.items():
        if k.startswith("__") or type(v).__name__ == "module":
            continue
        # Raw buffers: repr() would read megabytes; just summarize.
        if isinstance(v, (bytes, bytearray, memoryview)):
            visible[k] = f"<{type(v).__name__} len={len(v)}>"
            continue
        # Strings: slice BEFORE repr so we never build a huge repr string.
        if isinstance(v, str):
            head = repr(v[:MAX_REPR])
            visible[k] = head if len(v) <= MAX_REPR else head + f" …(str len {len(v)})"
            continue
        # Large containers: summarize WITHOUT repr(). repr() of a big
        # container walks every element doing Py_INCREF/DECREF, which WRITES
        # the ob_refcnt word of every contained object — dirtying ~the whole
        # object heap. CRIU's soft-dirty tracking then re-dumps all of it,
        # turning a no-op turn into a near-full dump (measured: a 1.2M-entry
        # dict re-dumped 174 MB / 80% of base on a no-op). Summarizing keeps
        # per-turn CRIU deltas proportional to what actually changed.
        try:
            n = len(v)
        except TypeError:
            n = None
        if n is not None and n > MAX_CONTAINER:
            visible[k] = f"<{type(v).__name__} len={n}>"
            continue
        try:
            r = repr(v)
        except Exception:
            visible[k] = f"<unrepr {type(v).__name__}>"
            continue
        visible[k] = (r if len(r) <= MAX_REPR
                      else r[:MAX_REPR] + f"…<truncated, full len {len(r)}>")
    return visible


def _do_exec(code: str) -> dict:
    out, err = io.StringIO(), io.StringIO()
    error: str | None = None
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            exec(code, USER_NS)
        except SystemExit:
            raise
        except BaseException:
            error = traceback.format_exc()
    return {"stdout": out.getvalue(), "stderr": err.getvalue(),
            "error": error, "vars": _serialize_ns(USER_NS)}


def _do_call(registry: dict, name: str, args: dict | None) -> dict:
    if name not in registry:
        return {"error": f"unknown: {name}", "result": None,
                "stdout": "", "stderr": "",
                "available": sorted(registry.keys())}
    args = args or {}
    out, err = io.StringIO(), io.StringIO()
    error: str | None = None
    result: Any = None
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            result = registry[name]["fn"](**args)
        except BaseException:
            error = traceback.format_exc()
    try:
        json.dumps(result)
    except (TypeError, ValueError):
        result = repr(result)
    return {"stdout": out.getvalue(), "stderr": err.getvalue(),
            "error": error, "result": result}


def _handle_repl(req: dict) -> dict:
    op = req.get("op")
    if op == "exec_python":
        return _do_exec(req.get("code", ""))
    if op == "list_tools":
        return {"tools": [{"name": n, "description": v["description"],
                           "inputSchema": v["schema"]}
                          for n, v in _TOOLS.items()]}
    if op == "list_functions":
        return {"functions": [{"name": n, "description": v["description"],
                               "inputSchema": v["schema"]}
                              for n, v in _FUNCTIONS.items()]}
    if op == "call_tool":
        return _do_call(_TOOLS, req.get("name", ""), req.get("args"))
    if op == "call_function":
        return _do_call(_FUNCTIONS, req.get("name", ""), req.get("args"))
    if op == "call_reward":
        if not _REWARDS:
            return {"error": "no reward registered", "result": None}
        name, fn = next(iter(_REWARDS.items()))
        try:
            return {"result": fn(**(req.get("args") or {})), "error": None}
        except BaseException:
            return {"result": None, "error": traceback.format_exc()}
    return {"error": f"unknown op: {op!r}"}


# ===================== framed JSON I/O =============================

def _recv(conn: socket.socket, n: int) -> bytes | None:
    buf = bytearray()
    while len(buf) < n:
        chunk = conn.recv(n - len(buf))
        if not chunk:
            return None
        buf.extend(chunk)
    return bytes(buf)


def _send(conn: socket.socket, payload: bytes) -> None:
    conn.sendall(len(payload).to_bytes(4, "little"))
    conn.sendall(payload)


def _serve_repl(conn: socket.socket) -> None:
    hdr = _recv(conn, 4)
    if hdr is None:
        return
    n = int.from_bytes(hdr, "little")
    body = _recv(conn, n)
    if body is None:
        return
    try:
        req = json.loads(body.decode())
        if not isinstance(req, dict) or "op" not in req:
            raise ValueError("not a request dict")
    except (json.JSONDecodeError, UnicodeDecodeError, ValueError):
        req = {"op": "exec_python", "code": body.decode(errors="replace")}
    try:
        resp = _handle_repl(req)
    except Exception:
        resp = {"error": traceback.format_exc()}
    _send(conn, json.dumps(resp).encode())


def _repl_loop() -> None:
    if os.path.exists(REPL_SOCK):
        os.unlink(REPL_SOCK)
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.bind(REPL_SOCK)
    s.listen(4)
    os.chmod(REPL_SOCK, 0o666)
    while True:
        conn, _ = s.accept()
        try:
            _serve_repl(conn)
        except Exception:
            traceback.print_exc(file=sys.stderr)
        finally:
            try:
                conn.close()
            except Exception:
                pass


# ===================== PTY attach ==================================

# PTYs and CRIU don't get along (ctty inheritance check trips on dump),
# so we spawn `bash -i` on a PTY *lazily* — only while a client is
# attached. The shell + pty are torn down on detach. This keeps the
# CRIU dump tree clean of TTY state between sessions, which is the
# expected operating pattern: snapshots are taken between turns of an
# RL trainer (which uses the JSON REPL on /tmp/repl.sock, not the
# attach socket), and human "attach" sessions are for inspection.

_ATTACH_LOCK = threading.Lock()


def _ensure_ptmx() -> None:
    """devpts is mounted with `newinstance`, which means posix_openpt() on
    /dev/ptmx would hit the *initial* devpts (wrong namespace). The
    container's pty allocator lives at /dev/pts/ptmx; point /dev/ptmx
    at it so pty.fork()'s default code path works."""
    if os.path.exists("/dev/ptmx") or not os.path.exists("/dev/pts/ptmx"):
        return
    try:
        os.symlink("pts/ptmx", "/dev/ptmx")
    except FileExistsError:
        pass


def _spawn_shell() -> tuple[int, int]:
    """Fork `/bin/sh -i` on a pty. Return (master_fd, child_pid)."""
    _ensure_ptmx()
    pid, master = pty.fork()
    if pid == 0:
        os.environ.setdefault("TERM", "xterm-256color")
        os.environ.setdefault("PS1", r"treeenv:\w\$ ")
        try:
            os.execvp("/bin/sh", ["/bin/sh", "-i"])
        except Exception:
            os._exit(127)
    fl = fcntl.fcntl(master, fcntl.F_GETFL)
    fcntl.fcntl(master, fcntl.F_SETFL, fl | os.O_NONBLOCK)
    return master, pid


def _set_winsize(fd: int, rows: int, cols: int) -> None:
    fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))


def _bridge_client(conn: socket.socket) -> None:
    """Bidirectionally proxy bytes between `conn` and a freshly-spawned
    bash on a pty. On detach (client EOF or shell exit), the shell is
    killed and the pty closed — leaving the sentinel's process tree
    CRIU-dumpable again.

    Wire format from client → sentinel:
      - opcode byte 0x00 + 4-byte LE length + bytes → write to pty
      - opcode byte 0x01 + rows16 BE + cols16 BE   → TIOCSWINSZ
    Sentinel → client: raw pty output bytes, no framing.
    """
    # Serialize sessions: one attach client at a time. The previous
    # bridge thread releases the lock before we acquire.
    with _ATTACH_LOCK:
        try:
            master, shell_pid = _spawn_shell()
        except Exception:
            traceback.print_exc(file=sys.stderr)
            conn.close()
            return
        try:
            conn.setblocking(False)
            in_buf = bytearray()
            while True:
                r, _, _ = select.select([conn, master], [], [], 30)
                if not r:
                    continue
                if master in r:
                    try:
                        data = os.read(master, 65536)
                    except BlockingIOError:
                        data = b""
                    except OSError:
                        break
                    if not data:
                        break
                    try:
                        conn.sendall(data)
                    except OSError:
                        break
                if conn in r:
                    try:
                        chunk = conn.recv(65536)
                    except BlockingIOError:
                        chunk = b""
                    except OSError:
                        break
                    if not chunk:
                        break
                    in_buf.extend(chunk)
                    while in_buf:
                        op = in_buf[0]
                        if op == 0x00:
                            if len(in_buf) < 5:
                                break
                            n = int.from_bytes(bytes(in_buf[1:5]), "little")
                            if len(in_buf) < 5 + n:
                                break
                            payload = bytes(in_buf[5:5 + n])
                            del in_buf[:5 + n]
                            try:
                                os.write(master, payload)
                            except OSError:
                                pass
                        elif op == 0x01:
                            if len(in_buf) < 5:
                                break
                            rows = int.from_bytes(bytes(in_buf[1:3]), "big")
                            cols = int.from_bytes(bytes(in_buf[3:5]), "big")
                            del in_buf[:5]
                            try:
                                _set_winsize(master, rows, cols)
                            except OSError:
                                pass
                        else:
                            del in_buf[:1]
        finally:
            try:
                conn.close()
            except OSError:
                pass
            try:
                os.kill(shell_pid, signal.SIGHUP)
            except (ProcessLookupError, PermissionError):
                pass
            try:
                os.waitpid(shell_pid, 0)
            except (ChildProcessError, OSError):
                pass
            try:
                os.close(master)
            except OSError:
                pass


def _attach_loop() -> None:
    _ensure_ptmx()
    if os.path.exists(ATTACH_SOCK):
        os.unlink(ATTACH_SOCK)
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv.bind(ATTACH_SOCK)
    srv.listen(4)
    os.chmod(ATTACH_SOCK, 0o666)
    while True:
        conn, _ = srv.accept()
        threading.Thread(target=_bridge_client, args=(conn,),
                         daemon=True).start()


# ===================== entry ========================================

def main() -> int:
    sys.stdin.close()
    loaded = _load_user_env()
    if loaded:
        print(f"[sentinel] loaded user env from {loaded}: "
              f"{len(_TOOLS)} tools, {len(_FUNCTIONS)} functions, "
              f"{len(_REWARDS)} rewards", file=sys.stderr, flush=True)

    threading.Thread(target=_attach_loop, daemon=True).start()
    _repl_loop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
