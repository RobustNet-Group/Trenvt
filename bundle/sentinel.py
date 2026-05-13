#!/usr/bin/env python3
"""Long-running Python sentinel for TreeEnv Mode 2 — with AEnv-style tool
registry.

PID 1 of the container. Listens on a Unix socket at /tmp/repl.sock. Each
inbound connection sends a 4-byte little-endian length prefix + UTF-8
payload. The payload is JSON describing one operation:

    {"op": "exec_python", "code": "..."}
        Run the code in the persistent global namespace. Returns
        {"stdout", "stderr", "error", "vars"}.

    {"op": "list_tools"}
        Returns {"tools": [{"name", "description", "inputSchema"}, ...]}
        for tools the user env registered via @register_tool.

    {"op": "call_tool", "name": "...", "args": {...}}
        Dispatches to the registered tool. Returns
        {"stdout", "stderr", "error", "result"}.

    {"op": "call_function", "name": "...", "args": {...}}
        Like call_tool but for @register_function.

    {"op": "call_reward", "args": {...}}
        Dispatches to the single @register_reward function (if any).

Back-compat: if the inbound payload isn't valid JSON or doesn't have an
"op" key, it is treated as raw code (op=exec_python).

User env code lives at /root/env/main.py (or any file in /root/env/).
On startup the sentinel imports it; the @register_tool decorators
populate the in-process registries.

CRIU dumps this process across turns — the persistent namespace,
registered tools, and any state they maintain all survive restore.
"""

import builtins
import contextlib
import importlib
import importlib.util
import inspect
import io
import json
import os
import socket
import sys
import traceback
import types
from typing import Any, Callable, get_type_hints

SOCK_PATH = "/tmp/repl.sock"
ENV_DIR = "/root/env"
ENV_MAIN_CANDIDATES = ("main.py", "env.py", "__init__.py")

# Registries — populated by @register_tool / @register_function / @register_reward
# in user code.
_TOOLS: dict[str, dict] = {}
_FUNCTIONS: dict[str, dict] = {}
_REWARDS: dict[str, Callable] = {}


# ===================== schema generation ============================

_PY_TO_JSON_TYPE = {
    str: "string", int: "integer", float: "number", bool: "boolean",
    list: "array", dict: "object",
}


def _json_type_for(anno) -> str:
    if anno in _PY_TO_JSON_TYPE:
        return _PY_TO_JSON_TYPE[anno]
    return "string"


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
    """Mark a function as an MCP-callable tool. The function's signature
    + type hints become the tool's JSON schema; its docstring becomes the
    description."""
    _TOOLS[fn.__name__] = {
        "fn": fn,
        "description": inspect.getdoc(fn) or "",
        "schema": _build_schema(fn),
    }
    return fn


def register_function(fn: Callable) -> Callable:
    _FUNCTIONS[fn.__name__] = {
        "fn": fn,
        "description": inspect.getdoc(fn) or "",
        "schema": _build_schema(fn),
    }
    return fn


def register_reward(fn: Callable) -> Callable:
    _REWARDS[fn.__name__] = fn
    return fn


# Make decorators globally importable by user code without needing a
# real package. User code can either `import builtins; builtins.register_tool`
# or just call register_tool directly (because we inject it as a builtin).
builtins.register_tool = register_tool        # type: ignore[attr-defined]
builtins.register_function = register_function  # type: ignore[attr-defined]
builtins.register_reward = register_reward     # type: ignore[attr-defined]


# Also expose a "treeenv_env" pseudo-module for `from treeenv_env import register_tool`
# style imports (mirrors AEnv's `from aenv import register_tool`).
_pseudo = types.ModuleType("treeenv_env")
_pseudo.register_tool = register_tool
_pseudo.register_function = register_function
_pseudo.register_reward = register_reward
sys.modules["treeenv_env"] = _pseudo


# ===================== load user env if present =====================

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


_loaded = _load_user_env()
if _loaded:
    print(f"[sentinel] loaded user env from {_loaded}: "
          f"{len(_TOOLS)} tools, {len(_FUNCTIONS)} functions, "
          f"{len(_REWARDS)} rewards", file=sys.stderr, flush=True)


# ===================== request handlers =============================

MAX_REPR = 1024


def _serialize_ns(ns: dict) -> dict:
    visible: dict[str, str] = {}
    for k, v in ns.items():
        if k.startswith("__"):
            continue
        if type(v).__name__ == "module":
            continue
        if isinstance(v, (bytes, bytearray, memoryview)):
            visible[k] = f"<{type(v).__name__} len={len(v)}>"
            continue
        try:
            r = repr(v)
        except Exception:
            visible[k] = f"<unrepr {type(v).__name__}>"
            continue
        if len(r) > MAX_REPR:
            visible[k] = r[:MAX_REPR] + f"…<truncated, full len {len(r)}>"
        else:
            visible[k] = r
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
    return {
        "stdout": out.getvalue(),
        "stderr": err.getvalue(),
        "error": error,
        "vars": _serialize_ns(USER_NS),
    }


def _do_list_tools() -> dict:
    return {"tools": [
        {"name": n, "description": v["description"], "inputSchema": v["schema"]}
        for n, v in _TOOLS.items()
    ]}


def _do_call_tool(name: str, args: dict | None) -> dict:
    if name not in _TOOLS:
        return {"error": f"unknown tool: {name}",
                "available": sorted(_TOOLS.keys()), "result": None,
                "stdout": "", "stderr": ""}
    args = args or {}
    out, err = io.StringIO(), io.StringIO()
    error: str | None = None
    result: Any = None
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            result = _TOOLS[name]["fn"](**args)
        except BaseException:
            error = traceback.format_exc()
    # Make result JSON-safe.
    try:
        json.dumps(result)
    except (TypeError, ValueError):
        result = repr(result)
    return {
        "stdout": out.getvalue(),
        "stderr": err.getvalue(),
        "error": error,
        "result": result,
    }


def _do_list_functions() -> dict:
    return {"functions": [
        {"name": n, "description": v["description"], "inputSchema": v["schema"]}
        for n, v in _FUNCTIONS.items()
    ]}


def _do_call_function(name: str, args: dict | None) -> dict:
    if name not in _FUNCTIONS:
        return {"error": f"unknown function: {name}", "result": None,
                "stdout": "", "stderr": ""}
    args = args or {}
    out, err = io.StringIO(), io.StringIO()
    error: str | None = None
    result: Any = None
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            result = _FUNCTIONS[name]["fn"](**args)
        except BaseException:
            error = traceback.format_exc()
    try:
        json.dumps(result)
    except (TypeError, ValueError):
        result = repr(result)
    return {"stdout": out.getvalue(), "stderr": err.getvalue(),
            "error": error, "result": result}


def _do_call_reward(args: dict | None) -> dict:
    if not _REWARDS:
        return {"error": "no reward function registered", "result": None}
    args = args or {}
    name, fn = next(iter(_REWARDS.items()))
    try:
        return {"result": fn(**args), "error": None}
    except BaseException:
        return {"result": None, "error": traceback.format_exc()}


def _handle(req: dict) -> dict:
    op = req.get("op")
    if op == "exec_python":
        return _do_exec(req.get("code", ""))
    if op == "list_tools":
        return _do_list_tools()
    if op == "call_tool":
        return _do_call_tool(req.get("name", ""), req.get("args"))
    if op == "list_functions":
        return _do_list_functions()
    if op == "call_function":
        return _do_call_function(req.get("name", ""), req.get("args"))
    if op == "call_reward":
        return _do_call_reward(req.get("args"))
    return {"error": f"unknown op: {op!r}"}


# ===================== protocol I/O =================================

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


def _serve_one(conn: socket.socket) -> None:
    hdr = _recv(conn, 4)
    if hdr is None:
        return
    n = int.from_bytes(hdr, "little")
    body = _recv(conn, n)
    if body is None:
        return
    # Try JSON first, fall back to raw code (legacy clients).
    try:
        req = json.loads(body.decode())
        if not isinstance(req, dict) or "op" not in req:
            raise ValueError("not a request dict")
    except (json.JSONDecodeError, UnicodeDecodeError, ValueError):
        req = {"op": "exec_python", "code": body.decode(errors="replace")}
    try:
        resp = _handle(req)
    except Exception:
        resp = {"error": traceback.format_exc()}
    _send(conn, json.dumps(resp).encode())


def main() -> int:
    sys.stdin.close()
    if os.path.exists(SOCK_PATH):
        os.unlink(SOCK_PATH)
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server.bind(SOCK_PATH)
    server.listen(4)
    os.chmod(SOCK_PATH, 0o666)
    while True:
        conn, _ = server.accept()
        try:
            _serve_one(conn)
        except Exception:
            traceback.print_exc(file=sys.stderr)
        finally:
            try:
                conn.close()
            except Exception:
                pass


if __name__ == "__main__":
    raise SystemExit(main())
