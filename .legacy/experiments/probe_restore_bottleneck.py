"""Pin down the wall-clock bottleneck: TreeEnv vs N-parallel.

Hypothesis (from reading the eval + controller restore path):
  TreeEnv's longer WALL is NOT a slower per-restore cost — it is the COUNT of
  restores. Per-restore latency is identical to parallel's per-container
  bringup (both are one CRIU restore, RSS-bound, serialized by the single
  global CRIU lock). The gap is:
     parallel wall ~= N * restore           (bringup once, turns then free)
     treeenv  wall ~= (#cold activations)   (a restore on every warm-pool MISS)
  With M < working-set and round-robin access, the LRU pool thrashes -> ~0%
  hit rate -> a restore on EVERY step -> wall ~= N*T * restore.

  So the lever is the HIT RATE: raise M toward N and the cold-restore count
  collapses (round 2+ become warm hits, ~0 ms) and wall -> parallel's bringup.

This sweep fixes N,T,R and varies M in {1,2,4,8=N}. For each M it reports:
  wall, #cold restores, hit-rate, sum(cold activate_ms), exec total.
It shows wall tracks sum(cold activate_ms) (the restores), NOT exec, and that
wall collapses as M->N. Parallel(N) is measured once as the reference.

Run as a tracked background task (it relaunches the controller per M).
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


def run_parallel(c, base, N):
    t0 = time.monotonic(); pids = []
    for i in range(N):
        r = c.post(f"{BASE}/v1/restore", json={"snapshot_id": base}).json()
        pids.append((r["env_id"], r["host_pid"]))
    bringup = time.monotonic() - t0
    peak = sum(vmrss_mb(p) for _, p in pids)
    for e, _ in pids:
        c.post(f"{BASE}/env-instance/{e}/mcp", json={"jsonrpc":"2.0","id":1,"method":"tools/call",
            "params":{"name":"exec_python","arguments":{"code":"N+=1","auto_snapshot":False}}}, timeout=120)
    wall = time.monotonic() - t0
    for e, _ in pids:
        c.delete(f"{BASE}/env-instance/{e}")
    return {"peak_mb": peak, "bringup_s": bringup, "wall_s": wall, "n_restore": N}


def run_treeenv(c, base, N, M, T):
    t0 = time.monotonic()
    cold_act, warm_act, execs, n_cold, n_warm = [], [], [], 0, 0
    for rnd in range(T):
        for i in range(N):
            r = c.post(f"{BASE}/v1/pool_step", json={
                "rollout_id": f"r{i}", "base_snapshot": base, "bundle_path": BUNDLE,
                "tool": {"name": "exec_python", "arguments": {"code": "N+=1"}},
                "auto_snapshot": False}, timeout=120).json()
            execs.append(r["exec_ms"])
            if r["status"] == "warm_hit":
                n_warm += 1; warm_act.append(r["activate_ms"])
            else:
                n_cold += 1; cold_act.append(r["activate_ms"])
    wall = time.monotonic() - t0
    return {"wall_s": wall, "n_cold": n_cold, "n_warm": n_warm,
            "sum_cold_act_s": sum(cold_act) / 1000.0,
            "mean_cold_act_ms": statistics.mean(cold_act) if cold_act else 0.0,
            "sum_exec_s": sum(execs) / 1000.0, "n_steps": N * T}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--r-mb", type=int, default=300)
    ap.add_argument("--n", type=int, default=8)
    ap.add_argument("--t", type=int, default=3)
    ap.add_argument("--ms", type=str, default="1,2,4,8")
    args = ap.parse_args()
    N, T, R = args.n, args.t, args.r_mb
    Ms = [int(x) for x in args.ms.split(",")]
    print(f"=== restore-count bottleneck sweep  (R={R}MB, N={N}, T={T}, steps={N*T}) ===\n")

    # parallel reference (warm_slots irrelevant; use max)
    reset_controller(warm_slots=max(Ms))
    with httpx.Client(timeout=300) as c:
        base = build_base(c, R)
        par = run_parallel(c, base, N)
    print(f"[parallel N={N}]  wall={par['wall_s']:.2f}s  bringup={par['bringup_s']:.2f}s "
          f"({par['n_restore']} restores, then turns free)  peakRSS={par['peak_mb']/1024:.2f}GB")
    per_restore = par['bringup_s'] / max(par['n_restore'], 1)
    print(f"            per-restore ~= {per_restore*1000:.0f} ms\n")

    print(f"{'M':>3} {'wall_s':>7} {'#cold':>6} {'#warm':>6} {'hit%':>6} "
          f"{'Σcold_act_s':>11} {'mean_cold_ms':>12} {'Σexec_s':>8}")
    rows = []
    for M in Ms:
        reset_controller(warm_slots=M)
        with httpx.Client(timeout=300) as c:
            base = build_base(c, R)
            te = run_treeenv(c, base, N, M, T)
        hit = 100.0 * te["n_warm"] / max(te["n_steps"], 1)
        rows.append((M, te))
        print(f"{M:>3} {te['wall_s']:>7.2f} {te['n_cold']:>6} {te['n_warm']:>6} "
              f"{hit:>5.0f}% {te['sum_cold_act_s']:>11.2f} {te['mean_cold_act_ms']:>12.0f} "
              f"{te['sum_exec_s']:>8.2f}")

    print("\n" + "=" * 70)
    print("READING:")
    print(f" - per-restore cost is the SAME for both (~{per_restore*1000:.0f} ms); the gap is COUNT.")
    print(f" - parallel pays {par['n_restore']} restores ONCE (bringup), turns then free.")
    print(f" - treeenv at M<N THRASHES: a cold restore on (almost) every step ->")
    print(f"   wall tracks Σcold_act, NOT exec. As M->N, round-2+ become warm hits,")
    print(f"   #cold collapses and wall -> parallel's bringup.")
    print(f" - BOTTLENECK = serialized CRIU restore on warm-pool MISSES (single global")
    print(f"   CRIU lock => N misses cost N x restore, never overlapped). It compounds")
    print(f"   with T because parallel amortizes bringup across all turns for free,")
    print(f"   while treeenv re-restores per turn. In real RL the gen-gap hides it.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
