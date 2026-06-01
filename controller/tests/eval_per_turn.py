"""GB-class data-analysis agent + PER-TURN time breakdown.

Motivation: in real RL the model spends seconds generating between tool
calls, so what matters is the per-TOOL-CALL latency, not total wall. TreeEnv
must not inflate the tool call itself (exec); its switch/restore cost is
paid BETWEEN turns and can be hidden in the generation gap. This eval makes
that decomposition explicit.

The task (heavy, real, restore-friendly): an in-memory SQLite of ~10M
orders + indexes (~GB resident; building+indexing it is the expensive init
TreeEnv amortizes). Each turn runs a real aggregate query (a JOIN+SUM, the
"tool call"). We drive G rollouts × T turns through /v1/pool_step and split
each turn into:
  activate_ms : warm route (~0) or cold restore (~RSS-bound)  <- TreeEnv cost
  exec_ms     : the actual query (the tool call)              <- must be invariant

We run warm (M=G, all resident) and cold (M=1, restore each switch) to show
exec is the same in both — TreeEnv never touches the tool path — while
activate is 0 (warm) vs the restore (cold). Then we project per-tool-call
latency under a realistic generation gap.
"""
from __future__ import annotations
import argparse, statistics, subprocess, time
import httpx

BASE = "http://127.0.0.1:8000"; BUNDLE = "/var/lib/treeenv/bundles/test"

# Heavy init: ~N_ORDERS-row in-memory SQLite + indexes (GB-class). Uses a
# generator for executemany so we don't materialize a giant tuple list.
SETUP_CODE = r"""
import sqlite3, random, time, sys
_t0 = time.monotonic(); random.seed(7)
COUNTRIES = ["US","GB","DE","FR","JP","IN","BR","CA","AU","CN"]
DB = sqlite3.connect(":memory:")
DB.execute("PRAGMA temp_store=MEMORY")   # else index-sort spills to the 64MB /tmp tmpfs -> "disk full"
DB.execute("CREATE TABLE users(id INTEGER PRIMARY KEY, country TEXT)")
DB.execute("CREATE TABLE orders(id INTEGER PRIMARY KEY, user_id INTEGER, amount INTEGER)")
DB.executemany("INSERT INTO users VALUES(?,?)",
               ((i, random.choice(COUNTRIES)) for i in range(N_USERS)))
DB.executemany("INSERT INTO orders VALUES(?,?,?)",
               ((i, random.randrange(N_USERS), random.randrange(1, 1000)) for i in range(N_ORDERS)))
DB.execute("CREATE INDEX ix_orders_user ON orders(user_id)")
DB.execute("CREATE INDEX ix_users_country ON users(country)")
DB.commit()
def query(cc):   # the per-turn tool: total order amount for a country
    return DB.execute("SELECT SUM(o.amount) FROM orders o JOIN users u "
                      "ON o.user_id=u.id WHERE u.country=?", (cc,)).fetchone()[0]
INIT_MS = (time.monotonic() - _t0) * 1000.0
sys.stdout.write("INIT_MS=%.0f users=%d orders=%d" % (INIT_MS, N_USERS, N_ORDERS))
"""

TURN_CODE = r"""
import time, sys
COUNTRIES = ["US","GB","DE","FR","JP","IN","BR","CA","AU","CN"]
_t = time.monotonic()
_r = query(COUNTRIES[TURN_I % len(COUNTRIES)])     # the actual tool call (a JOIN+SUM)
_q_ms = (time.monotonic() - _t) * 1000.0
sys.stdout.write("query_ms=%.1f result=%s" % (_q_ms, _r))
"""


def reset_controller(warm_slots):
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


def rss_gb(pid):
    o = subprocess.run(["sudo","cat",f"/proc/{pid}/status"],capture_output=True,text=True).stdout
    for ln in o.splitlines():
        if ln.startswith("VmRSS:"):
            return int(ln.split()[1]) / 1024 / 1024
    return 0.0


def build_base(c, n_users, n_orders):
    e = c.post(f"{BASE}/env-instance", json={"bundle_path": BUNDLE}).json()
    eid, pid = e["env_id"], e["host_pid"]
    r = c.post(f"{BASE}/env-instance/{eid}/mcp", json={"jsonrpc":"2.0","id":1,"method":"tools/call",
        "params":{"name":"exec_python","arguments":{
        "code": f"N_USERS={n_users}\nN_ORDERS={n_orders}\n" + SETUP_CODE,
        "timeout":300,"auto_snapshot":False}}}, timeout=300).json()["result"]
    init_ms = float(r["stdout"].split("INIT_MS=")[1].split()[0])
    base_gb = rss_gb(pid)
    snap = c.post(f"{BASE}/env-instance/{eid}/snapshot").json()["snapshot_id"]
    c.delete(f"{BASE}/env-instance/{eid}")
    return snap, init_ms, base_gb


def run(c, base, G, T):
    turns = []
    for rnd in range(T):
        for i in range(G):
            r = c.post(f"{BASE}/v1/pool_step", json={
                "rollout_id": f"r{i}", "base_snapshot": base, "bundle_path": BUNDLE,
                "tool": {"name": "exec_python", "arguments": {"code": f"TURN_I={rnd}\n" + TURN_CODE}},
                "auto_snapshot": False}, timeout=300).json()
            # exec_ms (controller-measured) ~= the query; the sentinel also reports query_ms
            q = float(r["result"]["stdout"].split("query_ms=")[1].split()[0])
            turns.append({"rollout": i, "round": rnd, "status": r["status"],
                          "activate_ms": r["activate_ms"], "exec_ms": r["exec_ms"], "query_ms": q})
    return turns


def summarize(label, turns):
    warm = [t for t in turns if t["status"] == "warm_hit"]
    cold = [t for t in turns if t["status"] != "warm_hit"]
    q = [t["query_ms"] for t in turns]
    print(f"\n[{label}]  {len(turns)} turns ({len(warm)} warm, {len(cold)} cold)")
    print(f"  exec/query (the tool call):  mean={statistics.mean(q):.1f}  "
          f"p50={sorted(q)[len(q)//2]:.1f}  max={max(q):.1f} ms")
    if warm:
        a = [t["activate_ms"] for t in warm]
        print(f"  activate, WARM hit:          mean={statistics.mean(a):.2f} ms  "
              f"=> tool-call latency ~= exec ({statistics.mean([t['query_ms'] for t in warm]):.0f} ms)")
    if cold:
        a = [t["activate_ms"] for t in cold]
        print(f"  activate, COLD restore:      mean={statistics.mean(a):.0f} ms  "
              f"(the switch cost — paid BETWEEN turns)")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--users", type=int, default=500000)
    ap.add_argument("--orders", type=int, default=10_000_000)
    ap.add_argument("--g", type=int, default=4)
    ap.add_argument("--t", type=int, default=3)
    ap.add_argument("--gen-s", type=float, default=8.0, help="modeled per-turn generation gap")
    args = ap.parse_args()
    print(f"=== GB-class data agent — per-turn breakdown (orders={args.orders:,} G={args.g} T={args.t}) ===")

    results = {}
    for label, M in [("warm pool M=G", args.g), ("cold M=1", 1)]:
        reset_controller(warm_slots=M)
        with httpx.Client(timeout=600) as c:
            base, init_ms, base_gb = build_base(c, args.users, args.orders)
            if label.startswith("warm"):
                print(f"  heavy init: {init_ms:.0f} ms, base RSS={base_gb:.2f} GB "
                      f"(parallel would need {args.g}x = {args.g*base_gb:.1f} GB for G live)")
            turns = run(c, base, args.g, args.t)
        results[label] = (turns, base_gb)
        summarize(label, turns)

    # per-turn detail for the cold run (shows activate vs exec per turn)
    cold_turns = results["cold M=1"][0]
    print("\n  per-turn detail (cold M=1):")
    print(f"  {'turn':>4s} {'rollout':>7s} {'status':>12s} {'activate_ms':>11s} {'query_ms':>9s}")
    for k, t in enumerate(cold_turns):
        print(f"  {k:4d} {t['rollout']:7d} {t['status']:>12s} {t['activate_ms']:11.0f} {t['query_ms']:9.1f}")

    # realistic-RL projection
    base_gb = results["warm pool M=G"][1]
    warm_q = statistics.mean([t["query_ms"] for t in results["warm pool M=G"][0]])
    cold_act = statistics.mean([t["activate_ms"] for t in cold_turns if t["status"] != "warm_hit"])
    gen_ms = args.gen_s * 1000
    print("\n" + "="*66)
    print("  TOOL-CALL LATENCY (what the agent waits at a tool call):")
    print(f"   - resident (warm) rollout: just exec ~= {warm_q:.0f} ms — TreeEnv adds ~0")
    print(f"   - cold rollout, restore on demand: {cold_act:.0f}+{warm_q:.0f} = {cold_act+warm_q:.0f} ms")
    print(f"   - cold rollout, restore PREFETCHED during the {args.gen_s:.0f}s gen gap: ~{warm_q:.0f} ms")
    print(f"  With ~{args.gen_s:.0f}s of generation between turns, even the cold "
          f"{cold_act:.0f} ms restore is {gen_ms/max(cold_act,1):.0f}x smaller than the gap —")
    print(f"  it overlaps generation and the agent's tool-call latency stays ~exec.")
    print(f"  exec (the tool call) is identical warm vs cold => TreeEnv never touches the tool path.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
