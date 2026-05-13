"""Demo: simulate two RL "samples" from a shared base env, with branching,
rollback, and verification of Python interpreter state across CRIU restores.

Scenario (per user spec):

    R  ─ root env (Python interpreter alive, no user code run yet)
    │
    A  ─ "turn 1": x = 10
    │
    B  ─ "turn 2": y = 20
    │
    C  ─ "turn 3": z = x + y

  …rollback to A, branch off:

    A
    └── B'  ─ different turn 2: w = 100
        └── C'  ─ turn 3 on branch: v = w * 2

Then verify by spinning up a fresh env from each of A, C, B, C' and reading
the variables back. Records exec/checkpoint/restore time per turn.
"""

from __future__ import annotations

import argparse
import base64
import re
import time

import httpx

BASE = "http://127.0.0.1:8000"
BUNDLE = "/var/lib/treeenv/bundles/test"


def banner(s: str) -> None:
    print()
    print("=" * 70)
    print(s)
    print("=" * 70)


def rpc(c: httpx.Client, env_id: str, method: str, params: dict | None = None) -> dict:
    body = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}}
    r = c.post(f"{BASE}/env-instance/{env_id}/mcp", json=body, timeout=120)
    r.raise_for_status()
    out = r.json()
    if "error" in out:
        raise RuntimeError(f"rpc error: {out['error']}")
    return out["result"]


def py_turn(c: httpx.Client, env_id: str, code: str) -> dict:
    """Exec a python code fragment inside the env's interpreter wrapper."""
    b64 = base64.b64encode(code.encode()).decode()
    cmd = f"/usr/bin/python3 /root/runturn.py {b64}"
    return rpc(c, env_id, "tools/call", {"name": "exec_shell",
                                         "arguments": {"command": cmd,
                                                       "timeout": 30}})


def create_env(c: httpx.Client, bundle: str | None = None,
               from_snap: str | None = None) -> tuple[dict, float]:
    body: dict = {}
    if bundle:
        body["bundle_path"] = bundle
    if from_snap:
        body["from_snapshot"] = from_snap
    t0 = time.monotonic()
    r = c.post(f"{BASE}/env-instance", json=body, timeout=120)
    r.raise_for_status()
    elapsed_ms = (time.monotonic() - t0) * 1000
    return r.json(), elapsed_ms


def delete_env(c: httpx.Client, env_id: str) -> None:
    c.delete(f"{BASE}/env-instance/{env_id}", timeout=30)


VARS_RE = re.compile(r"^VARS:\s*(\{.*\})\s*$", re.MULTILINE)


def parse_vars(stdout: str) -> dict | None:
    m = VARS_RE.search(stdout)
    return eval(m.group(1)) if m else None


def fmt_t(turn_result: dict) -> str:
    t = turn_result["timings"]
    return (f"exec={t['exec_ms']:>6.0f}ms  "
            f"ckpt={t['checkpoint_ms']:>6.0f}ms  "
            f"bytes={turn_result['dump_bytes']:>6}")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--bundle", default=BUNDLE)
    args = ap.parse_args()

    timings: list[tuple[str, str]] = []

    with httpx.Client(timeout=120) as c:

        banner("STAGE 1 — create root env (Python interpreter ready)")
        e0, e0_ms = create_env(c, bundle=args.bundle)
        E0, R = e0["env_id"], e0["root_snapshot_id"]
        print(f"  R = {R}")
        print(f"  trunk env-instance E0 = {E0}")
        print(f"  create_env (runc run + initial dump) = {e0_ms:>6.0f}ms")
        timings.append(("create root R", f"{e0_ms:.0f}ms"))

        banner("STAGE 2 — sample-1 trajectory:  R → A → B → C")
        t = py_turn(c, E0, "x = 10")
        A = t["snapshot_id"]
        print(f"  A: turn 'x = 10'        {fmt_t(t)}   vars={parse_vars(t['stdout'])}")
        timings.append(("turn 1 → A  (x = 10)",
                        f"{t['timings']['exec_ms']:.0f} + {t['timings']['checkpoint_ms']:.0f} ms"))

        t = py_turn(c, E0, "y = 20")
        B = t["snapshot_id"]
        print(f"  B: turn 'y = 20'        {fmt_t(t)}   vars={parse_vars(t['stdout'])}")
        timings.append(("turn 2 → B  (y = 20)",
                        f"{t['timings']['exec_ms']:.0f} + {t['timings']['checkpoint_ms']:.0f} ms"))

        t = py_turn(c, E0, "z = x + y")
        C = t["snapshot_id"]
        print(f"  C: turn 'z = x + y'     {fmt_t(t)}   vars={parse_vars(t['stdout'])}")
        timings.append(("turn 3 → C  (z = x+y)",
                        f"{t['timings']['exec_ms']:.0f} + {t['timings']['checkpoint_ms']:.0f} ms"))

        banner("STAGE 3 — rollback to A, sample-2 trajectory:  A → B' → C'")
        eb, eb_ms = create_env(c, from_snap=A)
        EB, RB = eb["env_id"], eb["root_snapshot_id"]
        print(f"  rollback to A: created env EB = {EB}")
        print(f"  POST /env-instance from A  = {eb_ms:>6.0f}ms  (CRIU restore + first dump)")
        timings.append(("rollback to A (restore + first dump)", f"{eb_ms:.0f}ms"))

        t = py_turn(c, EB, "w = 100")
        Bp = t["snapshot_id"]
        print(f"  B': turn 'w = 100'      {fmt_t(t)}   vars={parse_vars(t['stdout'])}")
        timings.append(("turn → B' (w = 100)",
                        f"{t['timings']['exec_ms']:.0f} + {t['timings']['checkpoint_ms']:.0f} ms"))

        t = py_turn(c, EB, "v = w * 2")
        Cp = t["snapshot_id"]
        print(f"  C': turn 'v = w * 2'    {fmt_t(t)}   vars={parse_vars(t['stdout'])}")
        timings.append(("turn → C' (v = w*2)",
                        f"{t['timings']['exec_ms']:.0f} + {t['timings']['checkpoint_ms']:.0f} ms"))

        # Clean up live envs before verification — every restore below is fresh.
        delete_env(c, E0)
        delete_env(c, EB)

        banner("STAGE 4 — verification: restore from each snapshot, check vars")
        checks = [
            ("A",  A,  {"x": 10}),
            ("C",  C,  {"x": 10, "y": 20, "z": 30}),
            ("B",  B,  {"x": 10, "y": 20}),
            ("C'", Cp, {"x": 10, "w": 100, "v": 200}),
        ]
        all_ok = True
        for label, snap, expected in checks:
            env, ms = create_env(c, from_snap=snap)
            env_id = env["env_id"]
            # Empty exec so runturn.py just prints the loaded namespace.
            t = py_turn(c, env_id, "")
            seen = parse_vars(t["stdout"])
            ok = (seen == expected)
            all_ok &= ok
            print(f"  restore {label:<3} = {ms:>6.0f}ms  "
                  f"first-dump = {t['timings']['checkpoint_ms']:>6.0f}ms  "
                  f"expected={expected}  got={seen}  {'OK' if ok else 'MISMATCH'}")
            timings.append((f"restore {label}", f"{ms:.0f}ms"))
            delete_env(c, env_id)

        banner("STAGE 5 — final tree")
        t_resp = c.get(f"{BASE}/tree").json()
        # Quick text rendering.
        from collections import defaultdict
        kids = defaultdict(list)
        snaps = {s["id"]: s for s in t_resp["snapshots"]}
        for s in t_resp["snapshots"]:
            kids[s["parent_id"]].append(s["id"])
        labels = {R: "R", A: "A", B: "B", C: "C", RB: "RB",
                  Bp: "B'", Cp: "C'"}

        def show(node, prefix, last):
            connector = "└── " if last else "├── "
            label = labels.get(node, f"…{node[-6:]}")
            s = snaps[node]
            kind = s["kind"]
            kb = s["dump_bytes"] // 1024
            print(prefix + connector + f"{label:<5} ({kind}, {kb}K)")
            children = sorted(kids.get(node, []), key=lambda x: snaps[x]["created_at"])
            np = prefix + ("    " if last else "│   ")
            for i, c2 in enumerate(children):
                show(c2, np, i == len(children) - 1)

        roots = sorted(kids.get(None, []), key=lambda x: snaps[x]["created_at"])
        for r in roots:
            label = labels.get(r, f"…{r[-6:]}")
            kb = snaps[r]["dump_bytes"] // 1024
            print(f"{label:<5} ({snaps[r]['kind']}, {kb}K)")
            children = sorted(kids.get(r, []), key=lambda x: snaps[x]["created_at"])
            for i, c2 in enumerate(children):
                show(c2, "", i == len(children) - 1)

        banner("STAGE 6 — timing summary")
        for label, val in timings:
            print(f"  {label:<42} {val}")

        print()
        print("=" * 70)
        print("RESULT:", "PASS — all 4 restores returned the expected variables"
              if all_ok else "FAIL — at least one mismatch")
        print("=" * 70)

    return 0 if all_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
