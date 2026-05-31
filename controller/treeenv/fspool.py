"""Per-branch filesystem isolation via a btrfs subvolume pool.

CRIU snapshots the *process*, not the rootfs — so without this every branch
shares (and mutates, un-rolled-back) the same on-disk bundle rootfs. This
module gives each env-instance its own writable rootfs as a btrfs subvolume
CoW-snapshotted from a shared base, and snapshots that subvolume read-only
alongside each CRIU dump so a restore brings back the node's exact files.

Why btrfs (not overlayfs): the dev host's `/` is itself overlayfs and the
kernel rejects overlay-on-overlay; and a btrfs *subvolume* presents a plain
directory to CRIU (no overlay mountinfo parsing → none of the overlay C/R
failure modes). CoW snapshot is O(1) and shares extents, and `btrfs send`
gives a cheap delta for cross-VM migration later. (See doc/smoke_progress
M20/M21.)

Layout inside the pool mount:
    bases/<bundle-key>/        base subvol — a copy of the bundle rootfs
    fs/<snap_id>/              read-only subvol — a node's rootfs at dump time
    live/<env_id>/             a runc bundle DIR (regular) containing:
        config.json            copied from the source bundle
        rootfs/                writable subvol (CoW snapshot) — the env's root

The probe (probe_btrfs_fs.sh) confirmed runc + CRIU dump/restore work with
this exact shape (bundle dir on btrfs, rootfs as a nested subvolume).

All ops are subprocess btrfs calls; root-only, matching the rest of the
controller. No third-party deps.
"""

from __future__ import annotations

import glob
import os
import shlex
import subprocess
from pathlib import Path


class FsPoolError(RuntimeError):
    pass


def _run(cmd: list[str], *, check: bool = True) -> subprocess.CompletedProcess:
    r = subprocess.run(cmd, capture_output=True, text=True)
    if check and r.returncode != 0:
        raise FsPoolError(
            f"command failed (rc={r.returncode}): {' '.join(shlex.quote(a) for a in cmd)}\n"
            f"stdout: {r.stdout}\nstderr: {r.stderr}"
        )
    return r


class FsPool:
    """A loopback btrfs pool that hands out CoW rootfs subvolumes."""

    def __init__(
        self,
        mount_dir: str = "/var/lib/treeenv/fs",
        image: str = "/var/lib/treeenv/fspool.img",
        size_gb: int = 20,
    ) -> None:
        self.mount_dir = mount_dir
        self.image = image
        self.size_gb = size_gb

    # ---------------- pool lifecycle ----------------

    def is_mounted(self) -> bool:
        r = subprocess.run(["findmnt", "-no", "FSTYPE", self.mount_dir],
                           capture_output=True, text=True)
        return r.returncode == 0 and r.stdout.strip() == "btrfs"

    def _loops_for_image(self) -> list[tuple[str, bool]]:
        """Return [(loopdev, is_deleted)] currently backing this image path."""
        r = subprocess.run(["losetup", "-j", self.image],
                           capture_output=True, text=True)
        out = []
        for ln in r.stdout.splitlines():
            if not ln.strip():
                continue
            out.append((ln.split(":", 1)[0], "(deleted)" in ln))
        return out

    def ensure_mounted(self) -> None:
        """Create the loopback btrfs image (once) and mount it (idempotent).

        Allocates the loop device explicitly via `losetup` rather than
        `mount -o loop` — the latter's internal loop setup is flaky in this
        container (fails even when free loop devices exist)."""
        if self.is_mounted():
            self._ensure_dirs()
            return
        os.makedirs(os.path.dirname(self.image), exist_ok=True)
        os.makedirs(self.mount_dir, exist_ok=True)
        if not os.path.exists(self.image):
            # sparse image — only consumes what the subvolumes actually use.
            _run(["truncate", "-s", f"{self.size_gb}G", self.image])
            _run(["mkfs.btrfs", "-q", self.image])
        dev = self._alloc_loop()
        try:
            _run(["mount", "-t", "btrfs", "-o", "compress=zstd:1",
                  dev, self.mount_dir])
        except FsPoolError:
            subprocess.run(["losetup", "-d", dev], capture_output=True)
            raise
        if not self.is_mounted():
            raise FsPoolError(f"failed to mount btrfs pool at {self.mount_dir}")
        self._ensure_dirs()

    def _alloc_loop(self) -> str:
        """Attach the image to a loop device and return it.

        This container has max_loop=8 while the host already holds loop0..28
        (snapd), so `losetup --find` (which tries to *create* a new node via
        loop-control) fails — we must attach to a free *existing* node.
        Detach our own stale (deleted) loops first to reclaim nodes."""
        for dev, deleted in self._loops_for_image():
            if deleted:
                subprocess.run(["losetup", "-d", dev], capture_output=True)
        live = [d for d, deleted in self._loops_for_image() if not deleted]
        if live:
            return live[0]
        inuse = set()
        r = subprocess.run(["losetup", "-a"], capture_output=True, text=True)
        for ln in r.stdout.splitlines():
            if ln.strip():
                inuse.add(ln.split(":", 1)[0])
        nodes = sorted(glob.glob("/dev/loop[0-9]*"),
                       key=lambda p: int(p.rsplit("loop", 1)[1]))
        for node in nodes:
            if node in inuse:
                continue
            r = subprocess.run(["losetup", node, self.image],
                               capture_output=True, text=True)
            if r.returncode == 0:
                return node
        # Normal hosts: let losetup auto-allocate.
        r = subprocess.run(["losetup", "--find", "--show", self.image],
                           capture_output=True, text=True)
        if r.returncode == 0:
            return r.stdout.strip()
        raise FsPoolError("no free loop device available (max_loop exhausted); "
                          "free one with `losetup -d` or raise max_loop")

    def unmount(self) -> None:
        """Unmount the pool and detach its loop device (frees a scarce node)."""
        if self.is_mounted():
            subprocess.run(["umount", self.mount_dir], capture_output=True)
        for dev, _ in self._loops_for_image():
            subprocess.run(["losetup", "-d", dev], capture_output=True)

    def _ensure_dirs(self) -> None:
        for d in ("bases", "fs", "live"):
            os.makedirs(os.path.join(self.mount_dir, d), exist_ok=True)

    def available(self) -> bool:
        """Best-effort check that this host can host a btrfs pool at all."""
        try:
            self.ensure_mounted()
            return True
        except FsPoolError:
            return False

    # ---------------- paths ----------------

    def base_path(self, key: str) -> str:
        """rootfs subvol cloned for a fresh env from this bundle."""
        return os.path.join(self.mount_dir, "bases", key)

    def fs_path(self, snap_id: str) -> str:
        """read-only rootfs subvol = a node's filesystem at dump time."""
        return os.path.join(self.mount_dir, "fs", snap_id)

    def bundle_dir(self, env_id: str) -> str:
        """runc bundle dir for a live env (contains config.json + rootfs/)."""
        return os.path.join(self.mount_dir, "live", env_id)

    def live_rootfs(self, env_id: str) -> str:
        return os.path.join(self.bundle_dir(env_id), "rootfs")

    # ---------------- subvolume ops ----------------

    def _subvol_create(self, path: str) -> None:
        _run(["btrfs", "subvolume", "create", path])

    def _snapshot(self, src: str, dst: str, readonly: bool = False) -> None:
        cmd = ["btrfs", "subvolume", "snapshot"]
        if readonly:
            cmd.append("-r")
        cmd += [src, dst]
        _run(cmd)

    def delete_subvol(self, path: str) -> None:
        """Delete a subvolume (best-effort; ignores absent)."""
        if os.path.exists(path):
            _run(["btrfs", "subvolume", "delete", path], check=False)

    # ---------------- high-level operations ----------------

    def ensure_base(self, key: str, src_rootfs: str) -> str:
        """Create the base rootfs subvol for a bundle (once) by copying its
        rootfs into a fresh subvolume. Returns the base subvol path.
        Idempotent — re-import only if absent."""
        self.ensure_mounted()
        base = self.base_path(key)
        if os.path.exists(base):
            return base
        tmp = base + ".tmp"
        self.delete_subvol(tmp)
        self._subvol_create(tmp)
        # copy the bundle rootfs contents into the subvolume (one-time cost).
        _run(["cp", "-a", f"{src_rootfs.rstrip('/')}/.", tmp + "/"])
        os.rename(tmp, base)
        return base

    def provision_live(self, src_rootfs_subvol: str, env_id: str,
                       config_src: str) -> str:
        """Build a runc bundle for a live env: a regular bundle dir holding
        config.json + a writable rootfs subvol CoW-snapshotted from
        `src_rootfs_subvol` (a base or an fs-layer). Returns the bundle dir
        (pass as runc bundle_path; rootfs is <bundle>/rootfs)."""
        self.ensure_mounted()
        bundle = self.bundle_dir(env_id)
        self.destroy_live(env_id)
        os.makedirs(bundle, exist_ok=True)
        self._snapshot(src_rootfs_subvol, self.live_rootfs(env_id), readonly=False)
        _run(["cp", config_src, os.path.join(bundle, "config.json")])
        return bundle

    def commit_fs(self, env_id: str, snap_id: str) -> str:
        """Read-only CoW-snapshot a live env's rootfs as a node's FS layer.
        Use when the env stays live (snapshot/auto-snapshot turn). Returns
        the fs subvol path (what a future restore clones from)."""
        self.ensure_mounted()
        dst = self.fs_path(snap_id)
        self.delete_subvol(dst)
        self._snapshot(self.live_rootfs(env_id), dst, readonly=True)
        return dst

    def adopt_live_as_fs(self, env_id: str, snap_id: str) -> str:
        """Reclaim a DYING env's rootfs subvol directly as a node's FS layer
        by MOVING it (a rename, ~1 ms) instead of snapshot+delete. Only valid
        once the env's process is dead — the subvol must be idle. Returns the
        fs subvol path.

        We deliberately do NOT `btrfs property set ro` it: that forces a
        transaction commit (~12 ms, measured) for zero benefit here — the
        controller never writes to fs layers, it only snapshots *from* them,
        and a writable source snapshots fine. Keeping fs layers writable
        trades a safety guard for ~12 ms off the switch critical path."""
        self.ensure_mounted()
        dst = self.fs_path(snap_id)
        self.delete_subvol(dst)
        src = self.live_rootfs(env_id)
        if os.path.exists(src):
            _run(["mv", src, dst])           # ~1 ms rename, no commit
        bundle = self.bundle_dir(env_id)
        if os.path.isdir(bundle):
            _run(["rm", "-rf", bundle], check=False)
        return dst

    def destroy_live(self, env_id: str) -> None:
        """Delete a live env's rootfs subvol and its bundle dir."""
        self.delete_subvol(self.live_rootfs(env_id))
        bundle = self.bundle_dir(env_id)
        if os.path.isdir(bundle):
            _run(["rm", "-rf", bundle], check=False)

    def drop_fs(self, snap_id: str) -> None:
        self.delete_subvol(self.fs_path(snap_id))
