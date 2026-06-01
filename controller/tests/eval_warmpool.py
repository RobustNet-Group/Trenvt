"""Warm-pool end-to-end throughput: how the resident-rollout pool turns
disk restores into ~1ms routes, as a function of warm_slots M and the
tool-call schedule's locality.

G rollouts each take T tool calls; calls are interleaved by a schedule:
  - round_robin: r0..r(G-1) cycled  -> working set = G (LRU-pessimal when M<G)
  - hot_set:     a small hot subset gets most calls -> warm pool wins at small M

For each (schedule, M) we reset the controller with TREEENV_WARM_SLOTS=M,
drive the schedule through /v1/pool_step, and report warm-hit rate, wall,
and throughput (calls/s). A warm hit skips the RSS-bound restore.

Honest by design: round_robin with M<G thrashes (every item evicted before
reuse) -> ~no benefit; the win shows where locality exists.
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


def build_base(c):
    e = c.post(f"{BASE}/env-instance", json={"bundle_path": BUNDLE}).json()["env_id"]
    # ~80 MB resident so a cold restore is clearly RSS-bound (~80ms); per-call
    # work is trivial (a counter) — we're measuring activate, not exec.
    c.post(f"{BASE}/env-instance/{e}/mcp", json={"jsonrpc":"2.0","id":1,"method":"tools/call",
        "params":{"name":"exec_python","arguments":{"code":
        "W=bytearray(80*1024*1024)\nfor o in range(0,len(W),4096): W[o]=o&0xFF\nN=0",
        "auto_snapshot":False}}})
    snap = c.post(f"{BASE}/env-instance/{e}/snapshot").json()["snapshot_id"]
    c.delete(f"{BASE}/env-instance/{e}")
    return snap


def pool_step(c, rid, base):
    return c.post(f"{BASE}/v1/pool_step", json={
        "rollout_id": rid, "base_snapshot": base, "bundle_path": BUNDLE,
        "tool": {"name": "exec_python", "arguments": {"code": "N+=1"}},
        "auto_snapshot": False}, timeout=120).json()


def schedule(kind, G, T, rng):
    rids = [f"r{i}" for i in range(G)]
    if kind == "round_robin":
        return [rids[i % G] for i in range(G * T)]
    if kind == "hot_set":
        hot = rids[:max(1, G // 3)]                 # ~1/3 of rollouts are hot
        seq = []
        for _ in range(G * T):
            seq.append(rng.choice(hot) if rng.random() < 0.7 else rng.choice(rids))
        return seq
    raise ValueError(kind)


def run(c, base, sched):
    statuses, act, t0 = [], [], time.monotonic()
    for rid in sched:
        r = pool_step(c, rid, base)
        statuses.append(r["status"]); act.append(r["activate_ms"])
    wall = time.monotonic() - t0
    hits = statuses.count("warm_hit")
    return {"wall": wall, "hits": hits, "n": len(sched),
            "hit_rate": hits / len(sched), "thru": len(sched) / wall,
            "act_mean": statistics.mean(act)}


def main() -> int:
    import random
    ap = argparse.ArgumentParser()
    ap.add_argument("--g", type=int, default=6)
    ap.add_argument("--t", type=int, default=6)
    args = ap.parse_args()
    G, T = args.g, args.t
    Ms = sorted(set([1, max(2, G // 2), G]))
    print(f"=== warm-pool throughput: G={G} rollouts, T={T} calls each "
          f"({G*T} calls), 80MB base ===")
    print(f"    (M=1 ~= cold/no pool; M=G = all resident)\n")

    rows = []
    for kind in ("round_robin", "hot_set"):
        for M in Ms:
            reset_controller(M)
            with httpx.Client(timeout=300) as c:
                base = build_base(c)
                rng = random.Random(7)
                res = run(c, base, schedule(kind, G, T, rng))
            rows.append((kind, M, res))
            print(f"  {kind:11s} M={M}: hit_rate={res['hit_rate']*100:5.1f}%  "
                  f"wall={res['wall']:5.2f}s  thru={res['thru']:5.1f} calls/s  "
                  f"activate_mean={res['act_mean']:5.1f}ms")

    print("\n  takeaways:")
    rr = {M: r for k, M, r in rows if k == "round_robin"}
    hs = {M: r for k, M, r in rows if k == "hot_set"}
    if G in rr and 1 in rr:
        print(f"   - round_robin: M=G vs M=1 -> {rr[G]['thru']/rr[1]['thru']:.1f}x throughput "
              f"(all resident eliminates restores); M<G thrashes (LRU).")
    hot_M = max(2, G // 2)
    if hot_M in hs and 1 in hs:
        print(f"   - hot_set: even M={hot_M} (< G) -> {hs[hot_M]['thru']/hs[1]['thru']:.1f}x "
              f"(the hot subset stays resident).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
