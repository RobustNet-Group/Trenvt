"""Subprocess wrappers around runc + CRIU.

The controller always runs as root (see `scripts/run_controller.sh`), so
this layer is straight `subprocess.run` + direct socket I/O — no sudo
shells, no helper scripts. The CRIU flag set is what the original
smoke (`.legacy/scripts/smoke_chain_and_tree.sh`) proved works.
"""

from __future__ import annotations

import json
import os
import shlex
import signal
import socket
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path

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


class MechanismError(RuntimeError):
    """Raised when an underlying runc/criu command fails."""


def _recv_all(s: socket.socket, n: int) -> bytes:
    buf = bytearray()
    while len(buf) < n:
        chunk = s.recv(n - len(buf))
        if not chunk:
            raise MechanismError("repl socket closed early")
        buf.extend(chunk)
    return bytes(buf)


def _sentinel_call(host_pid: int, payload: bytes, timeout: float,
                   sock_name: str = "repl.sock") -> bytes:
    """One framed JSON request/response against a sentinel socket inside
    the container. Returns the raw response body."""
    sock_path = f"/proc/{host_pid}/root/tmp/{sock_name}"
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(timeout)
    deadline = time.monotonic() + min(timeout, 5.0)
    while True:
        try:
            s.connect(sock_path)
            break
        except (FileNotFoundError, ConnectionRefusedError) as e:
            if time.monotonic() > deadline:
                raise MechanismError(
                    f"sentinel socket not reachable at {sock_path}: {e}"
                ) from e
            time.sleep(0.005)
    try:
        s.sendall(len(payload).to_bytes(4, "little"))
        s.sendall(payload)
        hdr = _recv_all(s, 4)
        n = int.from_bytes(hdr, "little")
        return _recv_all(s, n)
    finally:
        s.close()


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
    vars: dict[str, str]
    error: str | None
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
        os.makedirs(self.runc_root, exist_ok=True)

    # ---------------- runc lifecycle ----------------

    def runc_run_detached(self, runc_id: str, bundle_path: str, pidfile: str) -> int:
        """Start a container as a detached runc run. Stdio is forced to /dev/null
        because CRIU cannot dump fds pointing at host-namespace paths."""
        cmd = [
            "sh", "-c",
            f"cd {shlex.quote(bundle_path)} && "
            f"runc --root {shlex.quote(self.runc_root)} run -d "
            f"--pid-file {shlex.quote(pidfile)} {shlex.quote(runc_id)} "
            f"< /dev/null > /dev/null 2>&1",
        ]
        _run(cmd)
        return int(Path(pidfile).read_text().strip())

    def runc_exec(self, runc_id: str, command: str, timeout: float | None = None) -> ExecResult:
        """Exec a command in a runc-managed container."""
        t0 = time.monotonic()
        cmd = [
            "runc", "--root", self.runc_root,
            "exec", runc_id,
            "/bin/sh", "-c", command,
        ]
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return ExecResult(
            stdout=r.stdout,
            stderr=r.stderr,
            exit_code=r.returncode,
            duration_ms=(time.monotonic() - t0) * 1000,
        )

    def runc_delete(self, runc_id: str) -> None:
        _run(["runc", "--root", self.runc_root, "delete", "-f", runc_id], check=False)

    # ---------------- nsenter (for direct-CRIU-restored processes) ----------------

    def nsenter_exec(self, host_pid: int, command: str, timeout: float | None = None) -> ExecResult:
        """Exec a command inside the namespaces of a host PID (typically one we
        restored directly via CRIU and that runc does not know about)."""
        t0 = time.monotonic()
        cmd = [
            "nsenter", "-t", str(host_pid), "-m", "-p", "-u", "-i",
            "/bin/sh", "-c", command,
        ]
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
        os.makedirs(image_dir, exist_ok=True)
        os.makedirs(work_dir, exist_ok=True)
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
        _run(flags)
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
        os.makedirs(work_dir, exist_ok=True)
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
            sock = os.path.join(work_dir, "lazy-pages.socket")
            daemon = subprocess.Popen(
                ["criu", "lazy-pages",
                 "--images-dir", image_dir,
                 "--work-dir", work_dir],
                stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
            )
            deadline = time.monotonic() + 5.0
            while not os.path.exists(sock) and time.monotonic() < deadline:
                if daemon.poll() is not None:
                    err = daemon.stderr.read().decode() if daemon.stderr else ""
                    raise MechanismError(
                        f"criu lazy-pages daemon exited before ready: {err}"
                    )
                time.sleep(0.005)
            if not os.path.exists(sock):
                daemon.terminate()
                raise MechanismError(f"criu lazy-pages daemon never created {sock}")
            flags += ["--lazy-pages"]

        t0 = time.monotonic()
        try:
            _run(flags)
        except MechanismError:
            if daemon and daemon.poll() is None:
                daemon.terminate()
            raise
        resume_ms = (time.monotonic() - t0) * 1000

        if daemon:
            try:
                daemon.wait(timeout=30)
            except subprocess.TimeoutExpired:
                daemon.terminate()
                daemon.wait(timeout=5)
            duration_ms = (time.monotonic() - t0) * 1000
        else:
            duration_ms = resume_ms

        pid_text = Path(pidfile).read_text().strip()
        return RestoreResult(host_pid=int(pid_text), duration_ms=duration_ms)

    # ---------------- Mode-2 sentinel REPL + tool registry ----------------

    def _sentinel_request(self, host_pid: int, req: dict, timeout: float) -> dict:
        body = _sentinel_call(host_pid, json.dumps(req).encode(), timeout)
        return json.loads(body)

    def repl_call(self, host_pid: int, code: str, timeout: float = 30.0) -> ReplResult:
        t0 = time.monotonic()
        data = self._sentinel_request(
            host_pid, {"op": "exec_python", "code": code}, timeout
        )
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
        data = self._sentinel_request(
            host_pid, {"op": "call_tool", "name": name, "args": args or {}}, timeout
        )
        return ToolCallResult(
            stdout=data.get("stdout", ""),
            stderr=data.get("stderr", ""),
            result=data.get("result"),
            error=data.get("error"),
            duration_ms=(time.monotonic() - t0) * 1000,
        )

    # ---------------- process management ----------------

    def kill_pid(self, host_pid: int) -> None:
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
        try:
            with open(f"/proc/{host_pid}/clear_refs", "w") as f:
                f.write("4")
        except (FileNotFoundError, PermissionError):
            pass

    def pid_alive(self, host_pid: int) -> bool:
        return os.path.isdir(f"/proc/{host_pid}")
