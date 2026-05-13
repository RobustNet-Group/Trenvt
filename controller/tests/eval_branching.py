"""Common eval test for the branching env controller — Mode 2 version.

Simulates two RL samples from a shared base env. Each env-instance has a
long-running Python interpreter sentinel as PID 1; we drive it via the
exec_python MCP tool. CRIU checkpoints the live interpreter (not pickled
state in tmpfs); restoring brings the interpreter back with its in-memory
namespace intact.

Tree shape (same as before):

    R   = root env (sentinel python3 just bound /tmp/repl.sock, no user code yet)
    │
    A   = turn 1:  history=['T1'], counter=1, blob='x'*1024
    │
    B   = turn 2:  history=['T1','T2'], counter=2, blob='x'*2048
    │
    C   = turn 3:  history=['T1','T2','T3'], counter=3, digest=md5(history)

  rollback to A, sample-2:

    A
    └── B'  = w=100, branch_note='diverged at A'
        └── C'  = v=w*2, finalize_hash=sha1(...)

Verifications spin up a fresh env from each of A, B, C, C' and inspect
`vars` returned by an empty exec_python (which just dumps the current
namespace).

Exits 0 on PASS, 1 on FAIL.

Usage:
    python tests/eval_branching.py [--bundle PATH] [--lazy] [--json-out FILE]
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
import time
from dataclasses import dataclass, asdict
from typing import Any

import httpx

BASE = "http://127.0.0.1:8000"
BUNDLE_DEFAULT = "/var/lib/treeenv/bundles/test"


# ============== fixture: workload per turn ==============================

TURN_A = "history = ['T1']\ncounter = 1\nblob = 'x' * 1024\n"
TURN_B = "history.append('T2')\ncounter += 1\nblob = blob + 'x' * 1024\n"
TURN_C = (
    "import hashlib\n"
    "history.append('T3')\n"
    "counter += 1\n"
    "digest = hashlib.md5(''.join(history).encode()).hexdigest()\n"
)
TURN_Bp = "w = 100\nbranch_note = 'diverged at A'\n"
TURN_Cp = (
    "import hashlib\n"
    "v = w * 2\n"
    "finalize_hash = hashlib.sha1(f'{w}-{v}-{branch_note}'.encode()).hexdigest()\n"
)

# Expected `vars` dict — the sentinel returns `repr(v)` per variable, so
# we compare against repr'd strings (which is what Python's repr produces
# for built-in types). Compute the hashes ahead of time.
_md5 = hashlib.md5(b"T1T2T3").hexdigest()
_sha1 = hashlib.sha1(b"100-200-diverged at A").hexdigest()

EXPECT_A = {
    "history": "['T1']", "counter": "1", "blob": repr("x" * 1024),
}
EXPECT_B = {
    "history": "['T1', 'T2']", "counter": "2", "blob": repr("x" * 2048),
}
EXPECT_C = {
    "history": "['T1', 'T2', 'T3']", "counter": "3",
    "blob": repr("x" * 2048),
    "digest": repr(_md5),
}
EXPECT_Bp = {
    "history": "['T1']", "counter": "1", "blob": repr("x" * 1024),
    "w": "100", "branch_note": "'diverged at A'",
}
EXPECT_Cp = {
    "history": "['T1']", "counter": "1", "blob": repr("x" * 1024),
    "w": "100", "branch_note": "'diverged at A'",
    "v": "200", "finalize_hash": repr(_sha1),
}


# ============== HTTP/MCP client =========================================

def rpc(c: httpx.Client, env_id: str, method: str, params: dict | None = None) -> dict:
    body = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}}
    r = c.post(f"{BASE}/env-instance/{env_id}/mcp", json=body, timeout=120)
    r.raise_for_status()
    out = r.json()
    if "error" in out:
        raise RuntimeError(f"rpc error: {out['error']}")
    return out["result"]


def py_turn(c: httpx.Client, env_id: str, code: str) -> tuple[dict, float]:
    t0 = time.monotonic()
    r = rpc(c, env_id, "tools/call",
            {"name": "exec_python", "arguments": {"code": code, "timeout": 30}})
    return r, (time.monotonic() - t0) * 1000


def create_env(c: httpx.Client, *, bundle: str | None = None,
               from_snap: str | None = None, lazy: bool = False) -> tuple[dict, float]:
    body: dict[str, Any] = {}
    if bundle:
        body["bundle_path"] = bundle
    if from_snap:
        body["from_snapshot"] = from_snap
    if lazy:
        body["lazy_pages"] = True
    t0 = time.monotonic()
    r = c.post(f"{BASE}/env-instance", json=body, timeout=120)
    r.raise_for_status()
    return r.json(), (time.monotonic() - t0) * 1000


def delete_env(c: httpx.Client, env_id: str) -> None:
    c.delete(f"{BASE}/env-instance/{env_id}", timeout=30)


# ============== timing record ===========================================

@dataclass
class StepRecord:
    name: str
    kind: str
    wall_ms: float
    restore_ms: float | None = None
    exec_ms: float | None = None
    checkpoint_ms: float | None = None
    dump_bytes: int | None = None
    snapshot_id: str | None = None
    expected: dict | None = None
    got: dict | None = None
    ok: bool | None = None


# ============== eval body ===============================================

def run_eval(c: httpx.Client, bundle: str, lazy: bool) -> tuple[list[StepRecord], bool]:
    records: list[StepRecord] = []

    e0, e0_wall = create_env(c, bundle=bundle, lazy=lazy)
    E0, R = e0["env_id"], e0["root_snapshot_id"]
    records.append(StepRecord("create_root_R", "create_root", e0_wall,
                              restore_ms=e0.get("restore_ms"),
                              checkpoint_ms=e0.get("checkpoint_ms"),
                              snapshot_id=R))

    for label, code in [("A", TURN_A), ("B", TURN_B), ("C", TURN_C)]:
        r, wall = py_turn(c, E0, code)
        records.append(StepRecord(
            f"turn_{label}", "turn", wall,
            exec_ms=r["timings"]["exec_ms"],
            checkpoint_ms=r["timings"]["checkpoint_ms"],
            dump_bytes=r["dump_bytes"], snapshot_id=r["snapshot_id"],
        ))
    A = records[1].snapshot_id
    B = records[2].snapshot_id
    C = records[3].snapshot_id

    eb, eb_wall = create_env(c, from_snap=A, lazy=lazy)
    EB = eb["env_id"]
    records.append(StepRecord("rollback_to_A", "restore", eb_wall,
                              restore_ms=eb.get("restore_ms"),
                              checkpoint_ms=eb.get("checkpoint_ms"),
                              snapshot_id=eb["root_snapshot_id"]))

    for label, code in [("B'", TURN_Bp), ("C'", TURN_Cp)]:
        r, wall = py_turn(c, EB, code)
        records.append(StepRecord(
            f"turn_{label}", "turn", wall,
            exec_ms=r["timings"]["exec_ms"],
            checkpoint_ms=r["timings"]["checkpoint_ms"],
            dump_bytes=r["dump_bytes"], snapshot_id=r["snapshot_id"],
        ))
    Bp = records[5].snapshot_id
    Cp = records[6].snapshot_id

    delete_env(c, E0)
    delete_env(c, EB)

    cases = [
        ("verify_A",  A,  EXPECT_A),
        ("verify_C",  C,  EXPECT_C),
        ("verify_B",  B,  EXPECT_B),
        ("verify_Cp", Cp, EXPECT_Cp),
    ]
    all_ok = True
    for name, snap, expected in cases:
        env, wall = create_env(c, from_snap=snap, lazy=lazy)
        eid = env["env_id"]
        # Empty code → sentinel returns its current namespace.
        r, _ = py_turn(c, eid, "")
        seen = r["vars"]
        # We only care that the expected keys/values are present (the
        # namespace may include extras like `hashlib`).
        ok = all(seen.get(k) == v for k, v in expected.items())
        all_ok &= ok
        records.append(StepRecord(
            name, "verify", wall,
            restore_ms=env.get("restore_ms"),
            checkpoint_ms=r["timings"]["checkpoint_ms"],
            expected=expected, got={k: seen.get(k) for k in expected},
            ok=ok,
        ))
        delete_env(c, eid)

    return records, all_ok


# ============== rendering ===============================================

def render(records: list[StepRecord], all_ok: bool, lazy: bool) -> None:
    print()
    print(f"{'step':<22} {'kind':<13} {'wall':>8} {'restore':>9} "
          f"{'exec':>7} {'ckpt':>7} {'bytes':>9} {'result'}")
    print("-" * 100)
    for r in records:
        wall = f"{r.wall_ms:>6.0f}ms"
        restore = f"{r.restore_ms:>6.0f}ms" if r.restore_ms is not None else "      -"
        exec_ = f"{r.exec_ms:>5.0f}ms" if r.exec_ms is not None else "    -"
        ckpt = f"{r.checkpoint_ms:>5.0f}ms" if r.checkpoint_ms is not None else "    -"
        bytes_ = f"{r.dump_bytes:>9}" if r.dump_bytes is not None else "        -"
        result = ""
        if r.ok is True:
            result = "OK"
        elif r.ok is False:
            result = f"MISMATCH (expected {r.expected}, got {r.got})"
        print(f"{r.name:<22} {r.kind:<13} {wall:>8} {restore:>9} "
              f"{exec_:>7} {ckpt:>7} {bytes_:>9} {result}")
    print("-" * 100)
    mode = "LAZY" if lazy else "EAGER"
    verdict = "PASS" if all_ok else "FAIL"
    print(f"\nmode = {mode}    verdict = {verdict}")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--bundle", default=BUNDLE_DEFAULT)
    ap.add_argument("--lazy", action="store_true",
                    help="request lazy-pages restore via API flag")
    ap.add_argument("--json-out", default=None,
                    help="optional path to write per-step records as JSON")
    args = ap.parse_args()

    with httpx.Client(timeout=120) as c:
        records, ok = run_eval(c, args.bundle, args.lazy)
        render(records, ok, args.lazy)
        if args.json_out:
            with open(args.json_out, "w") as f:
                json.dump({
                    "lazy": args.lazy, "pass": ok,
                    "records": [asdict(r) for r in records],
                }, f, indent=2)
        return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
