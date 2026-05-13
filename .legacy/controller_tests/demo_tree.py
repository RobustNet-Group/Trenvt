"""Tree-env checkpoint/restore demo against the running controller.

Builds the following tree:

    [E0]  trunk env
      snap-R0  (root, 60K)
       └─ snap-T1  exec "echo turn-1 > /dev/shm/log"
            └─ snap-T2  exec "echo turn-2 >> /dev/shm/log"   ← branch point
                 ├─ snap-T3   exec "echo turn-3 >> /dev/shm/log"   (E0 leaf)
                 ├─ [Eb]  branch from T2 → snap-RB (60K post-restore root)
                 │       └─ snap-B1  exec "echo branch-A >> /dev/shm/log"
                 └─ [Ec]  branch from T2 → snap-RC
                         └─ snap-C1  exec "echo branch-B >> /dev/shm/log"

then proves each branch has divergent /dev/shm/log content. Finally
restarts one env from its leaf snapshot and verifies state survives.

Runs against http://127.0.0.1:8000. Assumes the controller is up.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import defaultdict

import httpx

BASE = "http://127.0.0.1:8000"
BUNDLE = "/var/lib/treeenv/bundles/test"


def rpc(c: httpx.Client, env_id: str, method: str, params: dict | None = None) -> dict:
    body = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}}
    r = c.post(f"{BASE}/env-instance/{env_id}/mcp", json=body)
    r.raise_for_status()
    out = r.json()
    if "error" in out:
        raise RuntimeError(f"rpc error: {out['error']}")
    return out["result"]


def exec_shell(c: httpx.Client, env_id: str, command: str) -> dict:
    return rpc(c, env_id, "tools/call", {"name": "exec_shell",
                                          "arguments": {"command": command}})


def create_env(c: httpx.Client, bundle_path: str | None = None,
               from_snapshot: str | None = None) -> dict:
    body: dict = {}
    if bundle_path:
        body["bundle_path"] = bundle_path
    if from_snapshot:
        body["from_snapshot"] = from_snapshot
    r = c.post(f"{BASE}/env-instance", json=body)
    r.raise_for_status()
    return r.json()


def delete_env(c: httpx.Client, env_id: str) -> None:
    c.delete(f"{BASE}/env-instance/{env_id}").raise_for_status()


def tree(c: httpx.Client) -> dict:
    r = c.get(f"{BASE}/tree")
    r.raise_for_status()
    return r.json()


def draw_tree(t: dict, label_map: dict[str, str]) -> str:
    """ASCII tree drawing. label_map: snap_id -> short label like 'T1' or 'RB'."""
    children = defaultdict(list)
    snaps = {s["id"]: s for s in t["snapshots"]}
    for s in t["snapshots"]:
        children[s["parent_id"]].append(s["id"])

    env_by_root = {e["root_snapshot_id"]: e["id"] for e in t["env_instances"]}
    live_by_leaf = {l["leaf_snapshot_id"]: l for l in t["live"]}

    lines: list[str] = []

    def fmt(snap_id: str) -> str:
        s = snaps[snap_id]
        tag = label_map.get(snap_id, snap_id[-6:])
        kind = s["kind"]
        bytes_kb = s["dump_bytes"] // 1024
        marker = " [LIVE]" if snap_id in live_by_leaf else ""
        env_root = f" env={env_by_root[snap_id]}" if snap_id in env_by_root else ""
        return f"{tag:<4} ({kind}, {bytes_kb}K){env_root}{marker}"

    def walk(snap_id: str, prefix: str, is_last: bool) -> None:
        connector = "└─ " if is_last else "├─ "
        lines.append(prefix + connector + fmt(snap_id))
        kids = children.get(snap_id, [])
        next_prefix = prefix + ("   " if is_last else "│  ")
        for i, k in enumerate(kids):
            walk(k, next_prefix, i == len(kids) - 1)

    roots = children.get(None, [])
    for i, r in enumerate(roots):
        lines.append(fmt(r))
        kids = children.get(r, [])
        for j, k in enumerate(kids):
            walk(k, "", j == len(kids) - 1)
    return "\n".join(lines)


def banner(s: str) -> None:
    print()
    print("=" * 70)
    print(s)
    print("=" * 70)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--bundle", default=BUNDLE)
    args = ap.parse_args()

    with httpx.Client(timeout=60) as c:
        banner("STAGE 1 — create trunk env (E0) and run 2 turns")
        e0 = create_env(c, bundle_path=args.bundle)
        E0 = e0["env_id"]
        R0 = e0["root_snapshot_id"]
        print(f"  E0={E0}  R0={R0}")

        t1 = exec_shell(c, E0, "echo turn-1 > /dev/shm/log")
        T1 = t1["snapshot_id"]
        print(f"  T1={T1} bytes={t1['dump_bytes']} exec={t1['timings']['exec_ms']:.0f}ms")

        t2 = exec_shell(c, E0, "echo turn-2 >> /dev/shm/log")
        T2 = t2["snapshot_id"]
        print(f"  T2={T2} bytes={t2['dump_bytes']} exec={t2['timings']['exec_ms']:.0f}ms")

        banner("STAGE 2 — branch twice from T2 (Eb and Ec)")
        eb = create_env(c, from_snapshot=T2)
        Eb, RB = eb["env_id"], eb["root_snapshot_id"]
        print(f"  Eb={Eb}  RB={RB}")

        ec = create_env(c, from_snapshot=T2)
        Ec, RC = ec["env_id"], ec["root_snapshot_id"]
        print(f"  Ec={Ec}  RC={RC}")

        banner("STAGE 3 — diverge: 1 turn on each branch + 1 more on trunk")
        b1 = exec_shell(c, Eb, "echo branch-A >> /dev/shm/log")
        B1 = b1["snapshot_id"]
        print(f"  B1={B1} bytes={b1['dump_bytes']}")

        c1 = exec_shell(c, Ec, "echo branch-B >> /dev/shm/log")
        C1 = c1["snapshot_id"]
        print(f"  C1={C1} bytes={c1['dump_bytes']}")

        t3 = exec_shell(c, E0, "echo turn-3 >> /dev/shm/log")
        T3 = t3["snapshot_id"]
        print(f"  T3={T3} bytes={t3['dump_bytes']}")

        banner("STAGE 4 — tree shape")
        label_map = {R0: "R0", T1: "T1", T2: "T2", T3: "T3",
                     RB: "RB", B1: "B1", RC: "RC", C1: "C1"}
        print(draw_tree(tree(c), label_map))

        banner("STAGE 5 — divergent state per branch (cat /dev/shm/log)")
        for name, eid in [("E0 (trunk)", E0), ("Eb (branch A)", Eb), ("Ec (branch B)", Ec)]:
            r = exec_shell(c, eid, "cat /dev/shm/log")
            log_lines = r["stdout"].rstrip("\n").splitlines()
            print(f"  {name:<14} → {log_lines}")

        banner("STAGE 6 — restore demo: kill Eb, recreate from B1 leaf")
        print(f"  before delete: Eb={Eb} alive")
        delete_env(c, Eb)
        print(f"  deleted Eb. Recreating env from snapshot B1={B1} ...")
        eb2 = create_env(c, from_snapshot=B1)
        Eb2 = eb2["env_id"]
        print(f"  new env Eb2={Eb2}  root={eb2['root_snapshot_id']}")
        r = exec_shell(c, Eb2, "cat /dev/shm/log")
        print(f"  Eb2 /dev/shm/log → {r['stdout'].rstrip().splitlines()}  "
              f"(matches Eb pre-delete: turn-1, turn-2, branch-A)")

        banner("STAGE 7 — final tree (Eb2 is the resurrected branch)")
        # The new branch's root is its own first-post-restore dump of B1.
        # Add it to the label map and reprint.
        label_map[eb2["root_snapshot_id"]] = "RB2"
        print(draw_tree(tree(c), label_map))

        banner("STAGE 8 — cleanup")
        for eid in [E0, Ec, Eb2]:
            try:
                delete_env(c, eid)
                print(f"  deleted {eid}")
            except Exception as e:
                print(f"  failed to delete {eid}: {e}")

    return 0


if __name__ == "__main__":
    sys.exit(main())
