"""End-to-end test for FsPool: per-branch FS isolation + per-node FS capture
+ restore brings back the node's files, all through runc + CRIU.

Mirrors the controller flow:
  A: provision_live(base) -> runc run -> write /root/marker_A -> CRIU dump
     -> commit_fs(A, snapA)              (snapA = read-only subvol w/ marker)
  isolation: provision_live(base) for B -> B's rootfs must NOT have marker_A
  restore:   provision_live(fs/snapA) for C -> CRIU restore A's image into C
             -> C's process AND C's rootfs both carry A's state

Must run as root (btrfs + runc + CRIU). Self-contained (no controller).
"""
from __future__ import annotations

import os
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from treeenv.fspool import FsPool          # noqa: E402
from treeenv.mechanism import Mechanism    # noqa: E402

BUNDLE = "/var/lib/treeenv/bundles/test"
CONFIG = f"{BUNDLE}/config.json"
RUNC_ROOT = "/run/runc"


def main() -> int:
    print("=== FsPool end-to-end (isolation + FS capture + restore) ===")
    pool = FsPool(mount_dir="/var/lib/treeenv/fs_test",
                  image="/var/lib/treeenv/fspool_test.img", size_gb=8)
    mech = Mechanism()
    pool.ensure_mounted()
    print(f"  pool mounted at {pool.mount_dir}")

    # one-time base import
    base = pool.ensure_base("test", f"{BUNDLE}/rootfs")
    print(f"  base subvol: {base}")

    cleanup_ids = []

    def run_env(env_id, src_subvol):
        bundle = pool.provision_live(src_subvol, env_id, CONFIG)
        rid = f"fspool-{env_id}"
        pidfile = f"/tmp/{rid}.pid"
        mech.runc_delete(rid)
        pid = mech.runc_run_detached(rid, bundle, pidfile)
        cleanup_ids.append((rid, env_id, pid))
        time.sleep(0.5)
        return pid

    # --- A: fresh from base, write a marker, dump, commit FS ---
    pidA = run_env("A", base)
    mech.nsenter_exec(pidA, "echo MARK_A > /root/fs_marker.txt")
    print(f"\n  A wrote /root/fs_marker.txt (pid={pidA})")
    imgA = "/var/lib/treeenv/fs_test/imgA/criu"
    workA = "/var/lib/treeenv/fs_test/imgA/work"
    dr = mech.criu_dump(pidA, imgA, workA)
    print(f"  CRIU dump A: {dr.pages_bytes/1024:.0f} KB, {dr.duration_ms:.0f} ms")
    fsA = pool.commit_fs("A", "snapA")
    print(f"  committed A's FS as read-only subvol: {fsA}")

    # --- isolation: B fresh from base must NOT see A's marker ---
    pidB = run_env("B", base)
    rB = mech.nsenter_exec(pidB, "cat /root/fs_marker.txt 2>&1 || echo ABSENT")
    b_sees = rB.stdout.strip()
    print(f"\n  B (fresh from base) reads marker -> {b_sees!r}")
    assert "MARK_A" not in b_sees, f"ISOLATION FAILED: B sees A's write: {b_sees!r}"
    print("  OK  per-branch FS isolation: B does NOT see A's /root write")

    # --- restore: C from A's FS layer + A's process image ---
    # kill A first (frees the pid/image consistency); restore into a clone of A's FS.
    mech.kill_pid(pidA)
    mech.runc_delete("fspool-A")
    time.sleep(0.3)
    bundleC = pool.provision_live(fsA, "C", CONFIG)   # C's rootfs = clone of A's FS (has marker)
    pidfileC = f"/tmp/fspool-C.pid"
    rr = mech.criu_restore(imgA, "/var/lib/treeenv/fs_test/imgA/restoreC",
                           f"{bundleC}/rootfs", pidfileC)
    cleanup_ids.append(("fspool-C", "C", rr.host_pid))
    time.sleep(0.4)
    print(f"\n  restored A's image into C (pid={rr.host_pid}, {rr.duration_ms:.0f} ms)")
    rC = mech.nsenter_exec(rr.host_pid, "cat /root/fs_marker.txt 2>&1 || echo ABSENT")
    c_sees = rC.stdout.strip()
    print(f"  C reads marker -> {c_sees!r}")
    assert "MARK_A" in c_sees, f"FS RESTORE FAILED: C missing A's file: {c_sees!r}"
    print("  OK  node FS captured + restored: C (from snapA) carries A's /root write")

    # --- cleanup ---
    for rid, env_id, pid in cleanup_ids:
        mech.kill_pid(pid)
        mech.runc_delete(rid)
        pool.destroy_live(env_id)
    pool.drop_fs("snapA")
    pool.unmount()   # loop devices are scarce in this container — free it
    print("\n=== PASS ===")
    return 0


if __name__ == "__main__":
    sys.exit(main())
