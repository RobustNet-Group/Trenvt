"""Subprocess wrappers around runc + CRIU, using the flag set proven by
scripts/smoke_chain_and_tree.sh.

If the controller process is running as root (effective uid 0), we skip
sudo entirely — the entire per-op cost of sudo + fork is gone. Otherwise
we fall back to passwordless sudo for backward-compat with the dev-time
ubuntu workflow.

Similarly, when running as root we talk to the sentinel REPL directly
via a Unix socket connect to /proc/<host_pid>/root/tmp/repl.sock; when
not root we shell out to _repl_client.py under sudo because that path
isn't reachable as uid 1000.
"""

from __future__ import annotations

import json
import os
import shlex
import socket
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

# These flags came directly from the smoke test. Don't tweak without re-running it.
CRIU_COMMON_FLAGS = [
    "--shell-job",
    "--file-locks",
    "--tcp-established",
    "--ext-unix-sk",
    "--link-remap",
    "--skip-in-flight",
    "--evasive-devices",
    "--manage-cgroups=ignore",
]

RUNC_ROOT = "/run/runc"

# Detect once at module load — controller-as-root drops a huge per-op cost.
_IS_ROOT = os.geteuid() == 0


class MechanismError(RuntimeError):
    """Raised when an underlying runc/criu command fails."""


def _sudo(*args: str) -> list[str]:
    """Wrap a command with `sudo -n` only if we aren't already root."""
    if _IS_ROOT:
        return list(args)
    return ["sudo", "-n", *args]


def _recv_all(s: socket.socket, n: int) -> bytes:
    buf = bytearray()
    while len(buf) < n:
        chunk = s.recv(n - len(buf))
        if not chunk:
            raise MechanismError("repl socket closed early")
        buf.extend(chunk)
    return bytes(buf)


def _sentinel_inproc(host_pid: int, payload: bytes, timeout: float) -> dict:
    """Connect directly to the sentinel's Unix socket and exchange one
    framed JSON request/response. Requires root."""
    sock_path = f"/proc/{host_pid}/root/tmp/repl.sock"
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(timeout)
    deadline = time.monotonic() + min(timeout, 5.0)
    while True:
        try:
            s.connect(sock_path)
            break
        except (FileNotFoundError, ConnectionRefusedError) as e:
            if time.monotonic() > deadline:
                raise MechanismError(f"sentinel socket not reachable at "
                                     f"{sock_path}: {e}") from e
            time.sleep(0.005)
    s.sendall(len(payload).to_bytes(4, "little"))
    s.sendall(payload)
    hdr = _recv_all(s, 4)
    n = int.from_bytes(hdr, "little")
    body = _recv_all(s, n)
    s.close()
    return json.loads(body)


def _sentinel_subproc(host_pid: int, payload: bytes, timeout: float) -> dict:
    """Non-root fallback. Shells out to _repl_client.py which now also
    forwards framed JSON request/response."""
    helper = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                          "_repl_client.py")
    r = subprocess.run(
        _sudo("python3", helper, str(host_pid), str(timeout)),
        input=payload.decode("utf-8", errors="replace"),
        capture_output=True, text=True,
        timeout=timeout + 5,
    )
    if r.returncode != 0:
        raise MechanismError(
            f"sentinel_subproc failed (rc={r.returncode}): {r.stderr}"
        )
    try:
        return json.loads(r.stdout)
    except json.JSONDecodeError as e:
        raise MechanismError(f"sentinel returned non-JSON: {r.stdout!r}") from e


def _run(cmd: list[str], *, capture: bool = True, check: bool = True) -> subprocess.CompletedProcess:
    r = subprocess.run(cmd, capture_output=capture, text=True)
    if check and r.returncode != 0:
        raise MechanismError(
            f"command failed (rc={r.returncode}): {' '.join(shlex.quote(a) for a in cmd)}\n"
            f"stdout: {r.stdout}\nstderr: {r.stderr}"
        )
    return r


@dataclass
class DumpResult:
    image_dir: Path
    work_dir: Path
    pages_bytes: int
    duration_ms: float


@dataclass
class RestoreResult:
    host_pid: int
    duration_ms: float


@dataclass
class ExecResult:
    stdout: str
    stderr: str
    exit_code: int
    duration_ms: float


@dataclass
class ReplResult:
    """Result of a Mode-2 exec_python call to the container's sentinel REPL."""
    stdout: str
    stderr: str
    vars: dict[str, str]      # repr'd values for visibility
    error: str | None         # traceback if the snippet raised
    duration_ms: float


@dataclass
class ToolCallResult:
    """Result of a registered-tool dispatch."""
    stdout: str
    stderr: str
    result: object | None
    error: str | None
    duration_ms: float


class Mechanism:
    """Thin shell-out layer. No state of its own."""

    def __init__(self, runc_root: str = RUNC_ROOT) -> None:
        self.runc_root = runc_root
        # The runc root must exist before any runc commands run.
        # When root we just os.makedirs; otherwise fall back to sudo mkdir.
        if _IS_ROOT:
            os.makedirs(self.runc_root, exist_ok=True)
        else:
            _run(_sudo("mkdir", "-p", self.runc_root))

    # ---------------- runc lifecycle ----------------

    def runc_run_detached(self, runc_id: str, bundle_path: str, pidfile: str) -> int:
        """Start a container as a detached runc run. Stdio is forced to /dev/null
        because CRIU cannot dump fds pointing at host-namespace paths."""
        cmd = _sudo(
            "sh",
            "-c",
            f"cd {shlex.quote(bundle_path)} && "
            f"runc --root {shlex.quote(self.runc_root)} run -d "
            f"--pid-file {shlex.quote(pidfile)} {shlex.quote(runc_id)} "
            f"< /dev/null > /dev/null 2>&1",
        )
        _run(cmd)
        return int(Path(pidfile).read_text().strip())

    def runc_exec(self, runc_id: str, command: str, timeout: float | None = None) -> ExecResult:
        """Exec a command in a runc-managed container."""
        t0 = time.monotonic()
        cmd = _sudo(
            "runc",
            "--root", self.runc_root,
            "exec",
            runc_id,
            "/bin/sh", "-c", command,
        )
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return ExecResult(
            stdout=r.stdout,
            stderr=r.stderr,
            exit_code=r.returncode,
            duration_ms=(time.monotonic() - t0) * 1000,
        )

    def runc_delete(self, runc_id: str) -> None:
        _run(_sudo("runc", "--root", self.runc_root, "delete", "-f", runc_id), check=False)

    # ---------------- nsenter (for direct-CRIU-restored processes) ----------------

    def nsenter_exec(self, host_pid: int, command: str, timeout: float | None = None) -> ExecResult:
        """Exec a command inside the namespaces of a host PID (typically one we
        restored directly via CRIU and that runc does not know about)."""
        t0 = time.monotonic()
        cmd = _sudo(
            "nsenter",
            "-t", str(host_pid),
            "-m", "-p", "-u", "-i",
            "/bin/sh", "-c", command,
        )
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return ExecResult(
            stdout=r.stdout,
            stderr=r.stderr,
            exit_code=r.returncode,
            duration_ms=(time.monotonic() - t0) * 1000,
        )

    # ---------------- CRIU dump / restore ----------------

    def criu_dump(
        self,
        host_pid: int,
        image_dir: str,
        work_dir: str,
        prev_image_dir: str | None = None,
        trust_parent: bool = False,
    ) -> DumpResult:
        """Dump a live host process to image_dir. If prev_image_dir is given,
        the dump is incremental against that parent (relative path computed
        from image_dir's perspective).

        trust_parent=True is the TreeEnv CRIU extension: skips detect_pid_reuse
        so the first dump after a CRIU restore can still be incremental. Only
        safe when the caller knows the parent images belong to this same
        logical task (which is exactly the case in our branch-from-snapshot
        flow)."""
        if _IS_ROOT:
            os.makedirs(image_dir, exist_ok=True)
            os.makedirs(work_dir, exist_ok=True)
        else:
            _run(_sudo("mkdir", "-p", image_dir, work_dir))
        flags = [
            "criu", "dump",
            "--tree", str(host_pid),
            "--images-dir", image_dir,
            "--work-dir", work_dir,
            "--track-mem",
            "--leave-running",
            *CRIU_COMMON_FLAGS,
        ]
        if prev_image_dir:
            rel = os.path.relpath(prev_image_dir, image_dir)
            flags += ["--prev-images-dir", rel]
        if trust_parent:
            flags += ["--trust-parent"]

        t0 = time.monotonic()
        _run(_sudo(*flags))
        duration_ms = (time.monotonic() - t0) * 1000

        pages = Path(image_dir) / "pages-1.img"
        pages_bytes = pages.stat().st_size if pages.exists() else 0
        return DumpResult(
            image_dir=Path(image_dir),
            work_dir=Path(work_dir),
            pages_bytes=pages_bytes,
            duration_ms=duration_ms,
        )

    def criu_restore(
        self,
        image_dir: str,
        work_dir: str,
        bundle_rootfs: str,
        pidfile: str,
        lazy_pages: bool = False,
    ) -> RestoreResult:
        """Restore a CRIU image dir into a live process.

        If lazy_pages=True, a `criu lazy-pages` daemon is launched first; the
        restore returns as soon as the process is resumed (with anonymous VMAs
        registered via userfaultfd), and pages are background-filled by the
        daemon. We wait for the daemon to finish before returning, so the
        subsequent dump path sees a fully-populated process — that mirrors the
        eager-restore contract for callers while still giving the
        wall-clock benefit on workloads where dumped RSS >> resident touched.
        """
        if _IS_ROOT:
            os.makedirs(work_dir, exist_ok=True)
        else:
            _run(_sudo("mkdir", "-p", work_dir))
        flags = [
            "criu", "restore",
            "--images-dir", image_dir,
            "--work-dir", work_dir,
            "--restore-detached",
            "--restore-sibling",
            *CRIU_COMMON_FLAGS,
            "--pidfile", pidfile,
            "--root", bundle_rootfs,
        ]

        daemon: subprocess.Popen | None = None
        if lazy_pages:
            # The criu lazy-pages daemon picks the socket path itself —
            # `<work_dir>/lazy-pages.socket`. The --address flag is for
            # page-server, not lazy-pages. Restore finds the socket by
            # convention via its own --work-dir.
            sock = os.path.join(work_dir, "lazy-pages.socket")
            daemon = subprocess.Popen(
                _sudo(
                    "criu", "lazy-pages",
                    "--images-dir", image_dir,
                    "--work-dir", work_dir,
                ),
                stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
            )
            deadline = time.monotonic() + 5.0
            while not os.path.exists(sock) and time.monotonic() < deadline:
                if daemon.poll() is not None:
                    err = daemon.stderr.read().decode() if daemon.stderr else ""
                    raise MechanismError(f"criu lazy-pages daemon exited before "
                                         f"ready: {err}")
                time.sleep(0.005)
            if not os.path.exists(sock):
                daemon.terminate()
                raise MechanismError(f"criu lazy-pages daemon never created {sock}")
            flags += ["--lazy-pages"]

        t0 = time.monotonic()
        try:
            _run(_sudo(*flags))
        except MechanismError:
            if daemon and daemon.poll() is None:
                daemon.terminate()
            raise
        resume_ms = (time.monotonic() - t0) * 1000

        if daemon:
            # Block until the daemon has finished serving all UFFD events
            # (it exits naturally when there's nothing left to fault). This
            # ensures the next criu dump sees a fully-populated process.
            try:
                daemon.wait(timeout=30)
            except subprocess.TimeoutExpired:
                daemon.terminate()
                daemon.wait(timeout=5)
            duration_ms = (time.monotonic() - t0) * 1000
        else:
            duration_ms = resume_ms

        pid_text = _run(_sudo("cat", pidfile)).stdout.strip()
        return RestoreResult(host_pid=int(pid_text), duration_ms=duration_ms)

    # ---------------- Mode-2 sentinel REPL + tool registry ----------------

    def _sentinel_request(self, host_pid: int, req: dict, timeout: float) -> dict:
        """Send a JSON request to the container's sentinel, return parsed JSON."""
        payload = json.dumps(req).encode()
        if _IS_ROOT:
            return _sentinel_inproc(host_pid, payload, timeout)
        return _sentinel_subproc(host_pid, payload, timeout)

    def repl_call(self, host_pid: int, code: str, timeout: float = 30.0) -> ReplResult:
        t0 = time.monotonic()
        data = self._sentinel_request(host_pid,
                                      {"op": "exec_python", "code": code},
                                      timeout)
        return ReplResult(
            stdout=data.get("stdout", ""),
            stderr=data.get("stderr", ""),
            vars=data.get("vars", {}),
            error=data.get("error"),
            duration_ms=(time.monotonic() - t0) * 1000,
        )

    def list_tools(self, host_pid: int, timeout: float = 5.0) -> list[dict]:
        """Ask the sentinel for its currently-registered @register_tool fns."""
        data = self._sentinel_request(host_pid, {"op": "list_tools"}, timeout)
        return data.get("tools", [])

    def call_tool(self, host_pid: int, name: str, args: dict,
                  timeout: float = 30.0) -> ToolCallResult:
        t0 = time.monotonic()
        data = self._sentinel_request(host_pid,
                                      {"op": "call_tool", "name": name,
                                       "args": args or {}},
                                      timeout)
        return ToolCallResult(
            stdout=data.get("stdout", ""),
            stderr=data.get("stderr", ""),
            result=data.get("result"),
            error=data.get("error"),
            duration_ms=(time.monotonic() - t0) * 1000,
        )

    # ---------------- process management ----------------

    def kill_pid_fast(self, host_pid: int) -> None:
        """Kill a host PID via os.kill — only valid when the controller
        process has permission to signal the target (true when running
        as root). Avoids forking sudo+kill (~10 ms per call)."""
        import os, signal
        try:
            os.kill(host_pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass

    def clear_softdirty(self, host_pid: int) -> None:
        """Reset /proc/<pid>/clear_refs softdirty tracking for a restored task.

        After criu_restore, the kernel marks every restored page as
        softdirty (the restore process literally wrote them). Without
        clearing, the next incremental dump's softdirty read sees "all
        pages dirty" and emits a full dump — even with --trust-parent.
        We clear softdirty here so the immediate next dump can be a
        true incremental against the parent images.
        """
        _run(_sudo("sh", "-c", f"echo 4 > /proc/{host_pid}/clear_refs"),
             check=False)

    def kill_pid(self, host_pid: int) -> None:
        # When running as root, use os.kill directly — saves ~10 ms of
        # subprocess fork+exec per call.
        if _IS_ROOT:
            self.kill_pid_fast(host_pid)
        else:
            _run(_sudo("kill", "-9", str(host_pid)), check=False)

    def pid_alive(self, host_pid: int) -> bool:
        r = subprocess.run(
            _sudo("test", "-d", f"/proc/{host_pid}"),
            capture_output=True,
        )
        return r.returncode == 0
