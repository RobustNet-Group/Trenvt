"""Complete TreeEnv benchmark: cold-start vs branch-from-snapshot.

Models a small RL-style batch: one "prompt" with K samples, each running T
turns. Compares two modes against the same controller:

  cold_start
      For each of K samples:
          create_env from bundle      (fresh interpreter)
          run SETUP                   (expensive: regex + dict + 5MB alloc)
          run T turns                 (cheap per-sample state mutation)
          delete env
      Total setup cost paid K times.

  treeenv
      create_env from bundle          (once)
      run SETUP                       (once)
      snapshot                        (call this `S_setup`)
      For each of K samples:
          create_env from_snapshot=S_setup   (CRIU restore — the setup is *free*)
          run T turns
          delete env
      Setup cost paid exactly once. Subsequent samples branch off S_setup
      via CRIU restore.

At the end we verify all K final leaves: spin each up fresh and assert
that its in-memory Python state matches what was alive at dump time.

Outputs a comparison table with total wall-clock, per-sample average,
on-disk bytes, and (cold_start_time / treeenv_time) speedup.

Usage:
    python tests/eval_full.py [--k K] [--t T] [--lazy] [--json-out FILE]
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
import time
from dataclasses import dataclass, field, asdict
from typing import Any

import httpx

BASE = "http://127.0.0.1:8000"
BUNDLE_DEFAULT = "/var/lib/treeenv/bundles/test"


# ============== workload =================================================

# Setup runs once per env (cold_start) or once per prompt (treeenv).
# Builds:
#   - `patterns`: a list of compiled regexes (memory + setup cost)
#   - `lookup`: dict of 5000 sha256 hashes (~500KB Python objects)
#   - `big`: 5 MB bytearray (anonymous RSS bump — lazy-pages-relevant)
#   - `tag`: a sentinel string we use to confirm setup ran
# Takes ~150-300ms on this machine.
SETUP = """
import re, hashlib
patterns = []
for word in 'alpha beta gamma delta epsilon zeta eta theta iota kappa lambda mu nu xi omicron pi rho sigma tau upsilon phi chi psi omega'.split() * 5:
    patterns.append(re.compile(rf'\\b{word}\\b'))
lookup = {}
for i in range(5000):
    lookup[hashlib.sha256(str(i).encode()).hexdigest()] = i
big = bytearray(5_000_000)
big[0] = 0xAA
tag = 'setup-complete'
history = []
"""

# One turn: light per-sample state mutation.
TURN_TMPL = """
import hashlib
key = hashlib.sha256(f'{sample_id}-{turn_idx}'.encode()).hexdigest()
hit = lookup.get(key, -1)
history.append((sample_id, turn_idx, hit))
last_key = key
turn_counter = len(history)
"""


def expected_history(sample_id: str, t: int) -> list:
    out = []
    for i in range(1, t + 1):
        key = hashlib.sha256(f"{sample_id}-{i}".encode()).hexdigest()
        # The hit value: we don't actually need to reproduce it; we know it's
        # either an int (if key happens to be in the lookup) or -1 (almost
        # always). For our 5000-entry lookup with hex keys it'll always miss.
        out.append((sample_id, i, -1))
    return out


# ============== HTTP/MCP client ==========================================

def rpc(c: httpx.Client, env_id: str, method: str, params: dict | None = None) -> dict:
    body = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}}
    r = c.post(f"{BASE}/env-instance/{env_id}/mcp", json=body, timeout=300)
    r.raise_for_status()
    out = r.json()
    if "error" in out:
        raise RuntimeError(f"rpc error: {out['error']}")
    return out["result"]


def py_turn(c: httpx.Client, env_id: str, code: str) -> dict:
    return rpc(c, env_id, "tools/call",
               {"name": "exec_python", "arguments": {"code": code, "timeout": 60}})


def create_env(c: httpx.Client, *, bundle: str | None = None,
               from_snap: str | None = None, lazy: bool = False) -> dict:
    body: dict[str, Any] = {}
    if bundle:
        body["bundle_path"] = bundle
    if from_snap:
        body["from_snapshot"] = from_snap
    if lazy:
        body["lazy_pages"] = True
    r = c.post(f"{BASE}/env-instance", json=body, timeout=120)
    r.raise_for_status()
    return r.json()


def delete_env(c: httpx.Client, env_id: str) -> None:
    c.delete(f"{BASE}/env-instance/{env_id}", timeout=30)


def snapshot_now(c: httpx.Client, env_id: str) -> dict:
    r = c.post(f"{BASE}/env-instance/{env_id}/snapshot", timeout=120)
    r.raise_for_status()
    return r.json()


# ============== helpers ==================================================

def nodes_dir_size_bytes() -> int:
    """How many bytes the controller has accumulated on disk under
    /var/lib/treeenv/nodes/, summed via `du`."""
    r = subprocess.run(["sudo", "du", "-sb", "/var/lib/treeenv/nodes"],
                       capture_output=True, text=True)
    if r.returncode != 0:
        return -1
    return int(r.stdout.split()[0])


def fmt_bytes(n: int) -> str:
    if n < 0: return "?"
    for unit in ("B", "K", "M", "G"):
        if n < 1024:
            return f"{n:.0f}{unit}"
        n /= 1024
    return f"{n:.1f}T"


def fmt_ms(ms: float) -> str:
    if ms >= 1000:
        return f"{ms/1000:.2f}s"
    return f"{ms:.0f}ms"


# ============== records ==================================================

@dataclass
class ModeResult:
    mode: str
    k: int
    t: int
    wall_ms: float
    setup_ms_per_sample: list[float] = field(default_factory=list)
    branch_ms_per_sample: list[float] = field(default_factory=list)
    turn_ms_per_turn: list[float] = field(default_factory=list)
    delete_ms_per_sample: list[float] = field(default_factory=list)
    leaf_snaps: list[str] = field(default_factory=list)
    on_disk_bytes: int = 0
    verifications: list[dict] = field(default_factory=list)
    all_verified: bool = False


# ============== mode runners ============================================

def run_cold_start(c: httpx.Client, bundle: str, k: int, t: int,
                   lazy: bool) -> ModeResult:
    r = ModeResult(mode="cold_start", k=k, t=t, wall_ms=0)
    wall0 = time.monotonic()
    for s in range(1, k + 1):
        sid = f"sample-{s}"
        # 1. fresh env
        e = create_env(c, bundle=bundle, lazy=lazy)
        env_id = e["env_id"]
        # 2. setup (paid once per sample)
        t0 = time.monotonic()
        py_turn(c, env_id, SETUP)
        r.setup_ms_per_sample.append((time.monotonic() - t0) * 1000)
        # 3. T turns
        for ti in range(1, t + 1):
            t0 = time.monotonic()
            code = f"sample_id={sid!r}; turn_idx={ti}\n" + TURN_TMPL
            res = py_turn(c, env_id, code)
            r.turn_ms_per_turn.append((time.monotonic() - t0) * 1000)
        # capture leaf
        r.leaf_snaps.append(res["snapshot_id"])
        # 4. delete
        t0 = time.monotonic()
        delete_env(c, env_id)
        r.delete_ms_per_sample.append((time.monotonic() - t0) * 1000)
    r.wall_ms = (time.monotonic() - wall0) * 1000
    r.on_disk_bytes = nodes_dir_size_bytes()
    return r


def run_treeenv(c: httpx.Client, bundle: str, k: int, t: int,
                lazy: bool) -> ModeResult:
    r = ModeResult(mode="treeenv", k=k, t=t, wall_ms=0)
    wall0 = time.monotonic()
    # 1. one env, one setup, one snapshot.
    e = create_env(c, bundle=bundle, lazy=lazy)
    base_env = e["env_id"]
    t0 = time.monotonic()
    py_turn(c, base_env, SETUP)
    r.setup_ms_per_sample.append((time.monotonic() - t0) * 1000)
    s_setup = snapshot_now(c, base_env)["snapshot_id"]
    # Tear down the base env — we only needed the snapshot.
    delete_env(c, base_env)

    # 2. for each sample, branch from s_setup and run T turns.
    for s in range(1, k + 1):
        sid = f"sample-{s}"
        t0 = time.monotonic()
        e = create_env(c, from_snap=s_setup, lazy=lazy)
        env_id = e["env_id"]
        r.branch_ms_per_sample.append((time.monotonic() - t0) * 1000)
        for ti in range(1, t + 1):
            t0 = time.monotonic()
            code = f"sample_id={sid!r}; turn_idx={ti}\n" + TURN_TMPL
            res = py_turn(c, env_id, code)
            r.turn_ms_per_turn.append((time.monotonic() - t0) * 1000)
        r.leaf_snaps.append(res["snapshot_id"])
        t0 = time.monotonic()
        delete_env(c, env_id)
        r.delete_ms_per_sample.append((time.monotonic() - t0) * 1000)
    r.wall_ms = (time.monotonic() - wall0) * 1000
    r.on_disk_bytes = nodes_dir_size_bytes()
    return r


# ============== verification ============================================

def verify_leaves(c: httpx.Client, result: ModeResult, lazy: bool) -> None:
    """Spin up each leaf and confirm history / counter / tag are intact."""
    for i, snap in enumerate(result.leaf_snaps, start=1):
        sid = f"sample-{i}"
        env = create_env(c, from_snap=snap, lazy=lazy)
        eid = env["env_id"]
        # Ask the sentinel for the key facts.
        res = py_turn(c, eid, "")
        v = res["vars"]
        ok_tag      = v.get("tag") == "'setup-complete'"
        ok_history  = v.get("history") == repr(expected_history(sid, result.t))
        ok_counter  = v.get("turn_counter") == str(result.t)
        ok = ok_tag and ok_history and ok_counter
        result.verifications.append({
            "sample": sid, "snap": snap, "ok": ok,
            "ok_tag": ok_tag, "ok_history": ok_history, "ok_counter": ok_counter,
        })
        delete_env(c, eid)
    result.all_verified = all(v["ok"] for v in result.verifications)


# ============== rendering ===============================================

def stats(xs: list[float]) -> str:
    if not xs:
        return "—"
    xs2 = sorted(xs)
    p50 = xs2[len(xs2)//2]
    return f"n={len(xs2)} min={min(xs2):.0f} p50={p50:.0f} max={max(xs2):.0f} mean={sum(xs2)/len(xs2):.0f}"


def render_mode(r: ModeResult) -> None:
    print(f"\n  [{r.mode}]  wall={fmt_ms(r.wall_ms)}  on-disk={fmt_bytes(r.on_disk_bytes)}  "
          f"per-sample={fmt_ms(r.wall_ms/r.k)}")
    if r.setup_ms_per_sample:
        print(f"    setup ms    {stats(r.setup_ms_per_sample)}")
    if r.branch_ms_per_sample:
        print(f"    branch ms   {stats(r.branch_ms_per_sample)}")
    print(f"    turn ms     {stats(r.turn_ms_per_turn)}")
    print(f"    delete ms   {stats(r.delete_ms_per_sample)}")
    verdict = "PASS" if r.all_verified else "FAIL"
    print(f"    verifications: {sum(1 for v in r.verifications if v['ok'])}/{r.k} {verdict}")


def render_summary(cs: ModeResult, te: ModeResult) -> None:
    speedup = cs.wall_ms / te.wall_ms if te.wall_ms else float('inf')
    saved_per_sample = (cs.wall_ms - te.wall_ms) / cs.k
    setup_saved = sum(cs.setup_ms_per_sample) - sum(te.setup_ms_per_sample)
    print()
    print("=" * 70)
    print(f"  SPEEDUP cold_start / treeenv = {speedup:.2f}×   "
          f"(saved {fmt_ms(cs.wall_ms - te.wall_ms)} over {cs.k} samples)")
    print(f"  Setup work saved: {fmt_ms(setup_saved)} "
          f"({cs.k - 1} extra setups avoided in treeenv)")
    print(f"  Disk: cold_start={fmt_bytes(cs.on_disk_bytes)}  "
          f"treeenv={fmt_bytes(te.on_disk_bytes)}")
    print("=" * 70)


# ============== main ====================================================

def reset_state() -> None:
    """Best-effort cleanup of previous-run state on the controller side.
    Each mode wants a clean nodes/ for a fair on-disk comparison."""
    # Delete any envs a previous mode may have leaked. The server may not be
    # up yet on the very first invocation — tolerate that.
    try:
        c = httpx.Client(timeout=5)
        try:
            envs = c.get(f"{BASE}/tree").json().get("env_instances", [])
            for e in envs:
                try:
                    c.delete(f"{BASE}/env-instance/{e['id']}")
                except Exception:
                    pass
        finally:
            c.close()
    except Exception:
        pass
    # Wipe nodes and the sqlite so each mode starts clean.
    subprocess.run(["sudo", "rm", "-rf",
                    "/var/lib/treeenv/nodes", "/var/lib/treeenv/treeenv.db"],
                   check=False)
    subprocess.run(["sudo", "mkdir", "-p", "/var/lib/treeenv/nodes"], check=True)
    subprocess.run(["sudo", "chown", "ubuntu:ubuntu", "/var/lib/treeenv/nodes"],
                   check=True)
    # Bounce the controller so it forgets its in-memory state and reopens DB.
    # Launch as root (via sudo) so the in-process REPL + no-sudo subprocess
    # paths in Mechanism engage. Path matters for benchmark numbers.
    subprocess.run(["sudo", "pkill", "-9", "-f", "python -m treeenv.main"],
                   check=False)
    subprocess.run(["sudo", "rm", "-f", "/tmp/treeenv-server.log"], check=False)
    time.sleep(0.5)
    subprocess.Popen(
        ["sudo", "bash", "-c",
         "source /home/ubuntu/.venv/bin/activate && "
         "cd /workspace/controller && "
         "nohup python -m treeenv.main "
         "> /tmp/treeenv-server.log 2>&1 < /dev/null &"],
    )
    # Wait for it to be up.
    for _ in range(60):
        try:
            httpx.get(f"{BASE}/tree", timeout=1).raise_for_status()
            return
        except Exception:
            time.sleep(0.1)
    raise RuntimeError("controller failed to come up")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--bundle", default=BUNDLE_DEFAULT)
    ap.add_argument("--k", type=int, default=8,
                    help="number of samples (default: 8)")
    ap.add_argument("--t", type=int, default=4,
                    help="turns per sample (default: 4)")
    ap.add_argument("--lazy", action="store_true",
                    help="request --lazy-pages restore on create_env")
    ap.add_argument("--json-out", default=None)
    args = ap.parse_args()

    print(f"=== eval_full  K={args.k} samples × T={args.t} turns "
          f"  lazy={args.lazy} ===")

    with httpx.Client(timeout=300) as c:
        print("\n-- cold_start mode --")
        reset_state()
        cs = run_cold_start(c, args.bundle, args.k, args.t, args.lazy)
        verify_leaves(c, cs, args.lazy)
        render_mode(cs)

        print("\n-- treeenv mode --")
        reset_state()
        te = run_treeenv(c, args.bundle, args.k, args.t, args.lazy)
        verify_leaves(c, te, args.lazy)
        render_mode(te)

        render_summary(cs, te)

        if args.json_out:
            with open(args.json_out, "w") as f:
                json.dump({"cold_start": asdict(cs), "treeenv": asdict(te)},
                          f, indent=2)

    pass_ = cs.all_verified and te.all_verified
    print(f"\nverdict: {'PASS' if pass_ else 'FAIL'}")
    return 0 if pass_ else 1


if __name__ == "__main__":
    sys.exit(main())
