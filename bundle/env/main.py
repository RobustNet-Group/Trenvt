"""Example TreeEnv env: mini-terminal.

Mirrors AEnvironment's mini-terminal: one persistent bash subprocess,
@register_tool execute_command sends a line to its stdin and returns
captured output. Because the entire python sentinel (including the
running bash subprocess) is CRIU-checkpointed, the shell's working
directory, env vars, and shell state are preserved across snapshot/
restore."""

import os
import subprocess
import time
from treeenv_env import register_tool


_BASH = None


def _ensure_bash():
    global _BASH
    if _BASH is None or _BASH.poll() is not None:
        _BASH = subprocess.Popen(
            ["/bin/sh"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, bufsize=0,
        )
    return _BASH


@register_tool
def execute_command(command: str, timeout: float = 5.0) -> dict:
    """Run a shell command in the persistent /bin/sh session.

    Returns {"stdout": str, "exit_code": int}. The shell's CWD, env vars,
    and shell variables persist across calls (and across CRIU restore)."""
    bash = _ensure_bash()
    marker = f"__TREEENV_END_{int(time.time()*1e6)}__"
    full = f"{command}\nec=$?; echo {marker}:$ec\n"
    bash.stdin.write(full.encode())
    bash.stdin.flush()
    out = []
    deadline = time.monotonic() + timeout
    while True:
        if time.monotonic() > deadline:
            return {"stdout": b"".join(out).decode(errors="replace"),
                    "exit_code": -1, "timeout": True}
        line = bash.stdout.readline()
        if not line:
            return {"stdout": b"".join(out).decode(errors="replace"),
                    "exit_code": -1, "closed": True}
        if line.startswith(marker.encode()):
            ec = int(line.decode().split(":", 1)[1])
            return {"stdout": b"".join(out).decode(errors="replace"),
                    "exit_code": ec}
        out.append(line)
