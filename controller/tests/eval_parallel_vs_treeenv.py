"""The honest comparison: TreeEnv (multiplex N rollouts on M live workers)
vs the real production baseline — N concurrently-live containers.

The point (which the simple tasks hid): for a LIGHT per-rollout footprint,
N live containers fit in RAM and run with zero switch cost — TreeEnv adds
nothing and even costs switch latency. TreeEnv's real value is MEMORY: it
serves N >> M trajectories in M·R resident bytes, where N-parallel needs
N·R. So the honest metric is PEAK RESIDENT MEMORY (and rollouts-served-per-
GB), not wall-clock.

Each rollout holds R MB resident (stands in for a real heavy working set: a
loaded model, a big retrieval index, a large heap). We measure:
  parallel(N): bring up N live envs (restored from one base), sum their RSS
               -> peak = ~N·R ; this is what an all-live deployment costs.
  treeenv(N,M): drive N rollouts through the warm pool (<= M live) -> peak
               = ~M·R, the rest live as on-disk snapshots.

Then the crossover: within a RAM budget B, parallel serves floor(B/R)
rollouts; TreeEnv serves any N at M·R (paying restore latency on misses).

Run as a tracked background task (it relaunches the controller).
"""
from __future__ import annotations
import argparse, statistics, subprocess, time
import httpx

BASE = "http://127.0.0.1:8000"; BUNDLE = "/var/lib/treeenv/bundles/test"


def reset_controller(warm_slots: int):
    subprocess.run(["sudo", "pkill", "-9", "-f", "python -m treeenv.main"], check=False)
    subprocess.run(["sudo", "rm", "-rf", "/var/lib/treeenv/nodes",
                    "/var/lib/treeenv/treeenv.db", "/var/lib/treeenv/treeenv.db-wal",
                    "/var/lib/treeenv/treeenv.db-shm", "/tmp/treeenv-server.log"], check=False)
    subprocess.run(["sudo", "mkdir", "-p", "/var/lib/treeenv/nodes"], check=True)
    time.sleep(0.6)
    subprocess.Popen(["sudo", "bash", "-c",
        f"source /home/ubuntu/.venv/bin/activate && cd /workspace/controller && "
        f"TREEENV_WARM_SLOTS={warm_slots} nohup python -m treeenv.main "
        f"> /tmp/treeenv-server.log 2>&1 < /dev/null &"])
    for _ in range(80):
        try:
            httpx.get(f"{BASE}/tree", timeout=1).raise_for_status(); return
        except Exception:
            time.sleep(0.1)
    raise RuntimeError("controller did not come up")


def vmrss_mb(pid):
    try:
        out = subprocess.run(["sudo", "cat", f"/proc/{pid}/status"],
                             capture_output=True, text=True).stdout
        for ln in out.splitlines():
            if ln.startswith("VmRSS:"):
                return int(ln.split()[1]) / 1024
    except Exception:
        pass
    return 0.0


def build_base(c, r_mb):
    e = c.post(f"{BASE}/env-instance", json={"bundle_path": BUNDLE}).json()["env_id"]
    c.post(f"{BASE}/env-instance/{e}/mcp", json={"jsonrpc":"2.0","id":1,"method":"tools/call",
        "params":{"name":"exec_python","arguments":{"code":
        f"W=bytearray({r_mb}*1024*1024)\nfor o in range(0,len(W),4096): W[o]=o&0xFF\nN=0",
        "auto_snapshot":False}}})
    snap = c.post(f"{BASE}/env-instance/{e}/snapshot").json()["snapshot_id"]
    c.delete(f"{BASE}/env-instance/{e}")
    return snap


def work(c, env):  # the per-turn agentic work (trivial here; we measure memory)
    c.post(f"{BASE}/env-instance/{env}/mcp", json={"jsonrpc":"2.0","id":1,"method":"tools/call",
        "params":{"name":"exec_python","arguments":{"code":"N+=1","auto_snapshot":False}}}, timeout=120)


def run_parallel(c, base, N):
    """Bring up N live containers (the all-live baseline); measure peak RSS."""
    t0 = time.monotonic(); pids = []
    for i in range(N):
        r = c.post(f"{BASE}/v1/restore", json={"snapshot_id": base}).json()
        pids.append((r["env_id"], r["host_pid"]))
    bringup = time.monotonic() - t0
    peak = sum(vmrss_mb(p) for _, p in pids)        # all N resident at once
    for e, _ in pids:
        work(c, e)
    wall = time.monotonic() - t0
    for e, _ in pids:
        c.delete(f"{BASE}/env-instance/{e}")
    return {"peak_mb": peak, "bringup_s": bringup, "wall_s": wall, "live": N}


def run_treeenv(c, base, N, M, T):
    """Drive N rollouts through the warm pool (<= M live); measure peak RSS."""
    t0 = time.monotonic(); peak = 0.0
    for rnd in range(T):
        for i in range(N):
            r = c.post(f"{BASE}/v1/pool_step", json={
                "rollout_id": f"r{i}", "base_snapshot": base, "bundle_path": BUNDLE,
                "tool": {"name": "exec_python", "arguments": {"code": "N+=1"}},
                "auto_snapshot": False}, timeout=120).json()
        # sample resident set after this round: sum RSS of currently-live envs
        live = httpx.get(f"{BASE}/tree", timeout=10).json().get("live", [])
        peak = max(peak, sum(vmrss_mb(l["host_pid"]) for l in live))
    wall = time.monotonic() - t0
    return {"peak_mb": peak, "wall_s": wall, "live_cap": M}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--r-mb", type=int, default=400, help="per-rollout resident MB")
    ap.add_argument("--n", type=int, default=12, help="rollouts")
    ap.add_argument("--m", type=int, default=3, help="TreeEnv warm slots")
    ap.add_argument("--t", type=int, default=2, help="turns/rollout (treeenv)")
    ap.add_argument("--budget-gb", type=float, default=14.0)
    args = ap.parse_args()
    R, N, M = args.r_mb, args.n, args.m
    print(f"=== TreeEnv vs N parallel containers  (R={R}MB/rollout, N={N}, M={M}) ===\n")

    reset_controller(warm_slots=M)
    with httpx.Client(timeout=300) as c:
        base = build_base(c, R)
        print("-- baseline: N live containers in parallel (all resident) --")
        par = run_parallel(c, base, N)
        print(f"   live={par['live']}  PEAK RSS={par['peak_mb']/1024:.2f} GB  "
              f"bringup={par['bringup_s']:.2f}s  wall={par['wall_s']:.2f}s")
        print("-- treeenv: warm pool, <= M live, rest on disk --")
        te = run_treeenv(c, base, N, M, args.t)
        print(f"   live<= {M}  PEAK RSS={te['peak_mb']/1024:.2f} GB  wall={te['wall_s']:.2f}s")

    B = args.budget_gb * 1024
    par_max = int(B / R)
    print("\n" + "="*64)
    print(f"  PEAK MEMORY: parallel {par['peak_mb']/1024:.2f} GB ({N}xR) "
          f"vs treeenv {te['peak_mb']/1024:.2f} GB ({M}xR) "
          f"-> {par['peak_mb']/max(te['peak_mb'],1):.1f}x less")
    print(f"  In a {args.budget_gb:.0f} GB budget @ {R}MB/rollout:")
    print(f"    N-parallel serves at most ~{par_max} rollouts live (then OOM);")
    print(f"    TreeEnv serves ANY N at ~{M*R/1024:.1f} GB resident (rest as snapshots),")
    print(f"    paying a restore (~RSS-bound) only on a warm-pool miss.")
    print(f"  => For LIGHT R, N-parallel fits and is free (TreeEnv adds switch cost, no win).")
    print(f"     For HEAVY R, N-parallel hits the RAM wall; TreeEnv is the only way to serve N>>M.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
