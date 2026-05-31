"""End-to-end per-branch FS isolation THROUGH the controller API.

Proves the M21 integration: with fs_isolation on, a file written in one
branch's rootfs is (a) NOT visible to a sibling branch, and (b) restored
when you restore that branch's snapshot. This is the correctness gap CRIU
alone left open (it snapshots the process, not the rootfs).

Must run as root. Controller (fs_isolation ON) at 127.0.0.1:8000.
"""
from __future__ import annotations

import sys
import httpx

BASE = "http://127.0.0.1:8000"
BUNDLE = "/var/lib/treeenv/bundles/test"


def sh(c, env, command):
    r = c.post(f"{BASE}/env-instance/{env}/mcp", json={"jsonrpc": "2.0", "id": 1,
        "method": "tools/call", "params": {"name": "exec_shell",
        "arguments": {"command": command, "auto_snapshot": False}}}).json()
    return r["result"]["stdout"]


def main() -> int:
    print("=== per-branch FS isolation via the controller API ===")
    c = httpx.Client(timeout=60)

    # env A writes a file into its rootfs, then snapshots
    A = c.post(f"{BASE}/env-instance", json={"bundle_path": BUNDLE}).json()["env_id"]
    sh(c, A, "echo HELLO_FROM_A > /etc/branch_tag && echo wrote")
    snapA = c.post(f"{BASE}/env-instance/{A}/snapshot").json()["snapshot_id"]
    print(f"  A wrote /etc/branch_tag; snapshot={snapA}")

    # sibling B, fresh from the bundle, must NOT see A's file
    B = c.post(f"{BASE}/env-instance", json={"bundle_path": BUNDLE}).json()["env_id"]
    b_sees = sh(c, B, "cat /etc/branch_tag 2>&1 || echo ABSENT").strip()
    print(f"  B (fresh) reads /etc/branch_tag -> {b_sees!r}")
    assert "HELLO_FROM_A" not in b_sees, f"ISOLATION FAILED: B sees A's file: {b_sees!r}"
    print("  OK  sibling branch does NOT see A's rootfs write")

    # restore A's snapshot -> C must see A's file (FS captured + restored)
    C = c.post(f"{BASE}/v1/restore", json={"snapshot_id": snapA}).json()["env_id"]
    c_sees = sh(c, C, "cat /etc/branch_tag 2>&1 || echo ABSENT").strip()
    print(f"  C (restored from snapA) reads /etc/branch_tag -> {c_sees!r}")
    assert "HELLO_FROM_A" in c_sees, f"FS RESTORE FAILED: C missing A's file: {c_sees!r}"
    print("  OK  restoring A's snapshot brings back A's rootfs file")

    # C mutates its own copy; A's snapshot lineage must be unaffected (CoW)
    sh(c, C, "echo MUTATED_BY_C > /etc/branch_tag")
    D = c.post(f"{BASE}/v1/restore", json={"snapshot_id": snapA}).json()["env_id"]
    d_sees = sh(c, D, "cat /etc/branch_tag").strip()
    print(f"  D (fresh restore of snapA, after C mutated) -> {d_sees!r}")
    assert d_sees == "HELLO_FROM_A", f"CoW FAILED: D contaminated by C: {d_sees!r}"
    print("  OK  C's mutation did not leak into snapA's lineage (CoW isolation)")

    for e in (A, B, C, D):
        c.delete(f"{BASE}/env-instance/{e}")
    print("\n=== PASS ===")
    return 0


if __name__ == "__main__":
    sys.exit(main())
