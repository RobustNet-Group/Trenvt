"""Regression guard for the _serialize_ns refcount-dirtying bug (M20).

A no-op turn on a base with a large fragmented Python object graph must
produce a SMALL incremental dump. Before the fix, the sentinel repr()'d
every namespace var after each turn; repr() of a big container does
Py_INCREF/DECREF on every element, writing ob_refcnt across the heap and
dirtying ~80% of the base — so a no-op re-dumped the whole object graph.

This test builds a ~1M-entry dict base and asserts the no-op delta is a
small fraction of the base. If it regresses, the delta jumps to ~80%.

Must run as root (CRIU + reads root-owned node dirs). Controller at :8000.
"""
from __future__ import annotations

import os
import sys

import httpx

BASE = "http://127.0.0.1:8000"
BUNDLE = "/var/lib/treeenv/bundles/test"
NODES = "/var/lib/treeenv/nodes"
THRESHOLD = 0.10  # no-op delta must be < 10% of base (it's ~0.4% when correct)


def pages_mb(sid: str) -> float:
    p = f"{NODES}/{sid}/criu/pages-1.img"
    return os.path.getsize(p) / 1024 / 1024 if os.path.exists(p) else 0.0


def mcp(c, env, code, auto=False):
    return c.post(f"{BASE}/env-instance/{env}/mcp", json={"jsonrpc": "2.0", "id": 1,
        "method": "tools/call", "params": {"name": "exec_python",
        "arguments": {"code": code, "timeout": 120, "auto_snapshot": auto}}}).json()


def main() -> int:
    print("=== incremental-delta regression guard ===")
    c = httpx.Client(timeout=300)
    be = c.post(f"{BASE}/env-instance", json={"bundle_path": BUNDLE}).json()["env_id"]
    mcp(c, be, "import hashlib\n"
               "INDEX = {i: hashlib.sha1(str(i).encode()).hexdigest() "
               "for i in range(1_000_000)}\n"
               "import gc; gc.collect()")
    base = c.post(f"{BASE}/env-instance/{be}/snapshot").json()["snapshot_id"]
    base_mb = pages_mb(base)
    c.delete(f"{BASE}/env-instance/{be}")
    print(f"  fragmented base: {base_mb:.1f} MB ({base})")

    eid = c.post(f"{BASE}/v1/restore", json={"snapshot_id": base}).json()["env_id"]
    sid = mcp(c, eid, "x = 1", auto=True)["result"]["snapshot_id"]
    delta_mb = pages_mb(sid)
    c.delete(f"{BASE}/env-instance/{eid}")

    frac = delta_mb / base_mb if base_mb else 1.0
    print(f"  no-op turn delta: {delta_mb:.1f} MB ({frac*100:.1f}% of base)")
    if frac >= THRESHOLD:
        print(f"  FAIL: delta {frac*100:.1f}% >= {THRESHOLD*100:.0f}% "
              f"— _serialize_ns is walking large object graphs again")
        return 1
    print(f"  OK  delta is {frac*100:.1f}% of base (< {THRESHOLD*100:.0f}%)")
    print("\n=== PASS ===")
    return 0


if __name__ == "__main__":
    sys.exit(main())
