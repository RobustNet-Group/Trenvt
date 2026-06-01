"""A SkyRL-style text2sql agent env on TreeEnv vs naive baseline.

A third gym shape (after retrieval/QA and code-editing): the agent emits
SQL, the env runs it against a DB and returns rows; the final answer is
scored by comparing its result set to the gold query's (SkyRL's frozenset
compare). To make it a TreeEnv showcase the DB is **in-memory** (sqlite3
:memory:) so it must be BUILT each fresh process — building + indexing a
large DB is the expensive init TreeEnv amortizes (a file DB would open in
microseconds, nothing to amortize).

This also stress-tests CRIU on a C-extension's internal state: the entire
in-memory SQLite (its B-trees, page cache) lives in the sentinel's heap, so
a correct restore must bring the queryable DB back — we verify that.

Pure stdlib + offline (sqlite3). Tool: sql(query)->rows. Reward: result-set
match vs gold (1.0 / 0.0), SkyRL-style.
"""
from __future__ import annotations
import argparse, statistics, subprocess, time
import httpx

BASE = "http://127.0.0.1:8000"; BUNDLE_DEFAULT = "/var/lib/treeenv/bundles/test"

# Heavy init: build + index an in-memory SQLite (users + orders).
SETUP_CODE = r"""
import sqlite3, random, time, sys
_t0 = time.monotonic(); random.seed(7)
COUNTRIES = ["US","GB","DE","FR","JP","IN","BR","CA","AU","CN"]
DB = sqlite3.connect(":memory:")
DB.execute("CREATE TABLE users(id INTEGER PRIMARY KEY, name TEXT, country TEXT)")
DB.execute("CREATE TABLE orders(id INTEGER PRIMARY KEY, user_id INTEGER, amount INTEGER)")
DB.executemany("INSERT INTO users VALUES(?,?,?)",
               [(i, "u%d" % i, random.choice(COUNTRIES)) for i in range(N_USERS)])
DB.executemany("INSERT INTO orders VALUES(?,?,?)",
               [(i, random.randrange(N_USERS), random.randrange(1, 1000)) for i in range(N_ORDERS)])
DB.execute("CREATE INDEX ix_orders_user ON orders(user_id)")
DB.execute("CREATE INDEX ix_users_country ON users(country)")
DB.commit()

def run_sql(q):
    try:
        return [tuple(r) for r in DB.execute(q).fetchall()]
    except Exception as e:
        return [("ERROR", str(e))]

INIT_MS = (time.monotonic() - _t0) * 1000.0
sys.stdout.write("INIT_MS=%.0f users=%d orders=%d" % (INIT_MS, N_USERS, N_ORDERS))
"""

# One SkyRL-style turn: policy emits <sql>..</sql>; env runs it; the final
# <solution> is scored by result-set equality vs the gold query. (The policy
# is scripted — we measure env machinery + amortization, not text2sql skill.)
TURN_CODE = r"""
import sys
_c = COUNTRIES[TURN_I % len(COUNTRIES)]
# gold question: total order amount by users from country _c
_gold = "SELECT SUM(o.amount) FROM orders o JOIN users u ON o.user_id=u.id WHERE u.country='%s'" % _c
_pred = "<sql>%s</sql>" % _gold     # scripted policy emits the gold query
import re
_q = re.search(r"<sql>(.*?)</sql>", _pred, re.S).group(1)
_pred_rows = run_sql(_q)
_gold_rows = run_sql(_gold)
LAST_REWARD = 1.0 if frozenset(_pred_rows) == frozenset(_gold_rows) else 0.0
sys.stdout.write("turn=%d country=%s reward=%.0f rows=%s" % (TURN_I, _c, LAST_REWARD, _pred_rows[:1]))
"""

VERIFY_CODE = r"""
import sys
# DB must have survived restore and still be queryable
n = run_sql("SELECT COUNT(*) FROM orders")[0][0]
ok = (n == N_ORDERS) and (LAST_REWARD == 1.0) and ('run_sql' in dir())
sys.stdout.write("verify sid=%s orders=%s last_reward=%.0f ok=%d" % (SAMPLE_ID, n, LAST_REWARD, int(bool(ok))))
"""


def mcp(c, env, code, auto=False):
    return c.post(f"{BASE}/env-instance/{env}/mcp", json={"jsonrpc": "2.0", "id": 1,
        "method": "tools/call", "params": {"name": "exec_python",
        "arguments": {"code": code, "timeout": 180, "auto_snapshot": auto}}}).json()["result"]


def create(c, bundle=None, from_snap=None):
    body = {"from_snapshot": from_snap} if from_snap else {"bundle_path": bundle}
    return c.post(f"{BASE}/env-instance", json=body).json()


def reset_controller():
    subprocess.run(["sudo", "pkill", "-9", "-f", "python -m treeenv.main"], check=False)
    subprocess.run(["sudo", "rm", "-rf", "/var/lib/treeenv/nodes",
                    "/var/lib/treeenv/treeenv.db", "/var/lib/treeenv/treeenv.db-wal",
                    "/var/lib/treeenv/treeenv.db-shm", "/tmp/treeenv-server.log"], check=False)
    subprocess.run(["sudo", "mkdir", "-p", "/var/lib/treeenv/nodes"], check=True)
    time.sleep(0.5)
    subprocess.Popen(["sudo", "bash", "-c",
        "source /home/ubuntu/.venv/bin/activate && cd /workspace/controller && "
        "nohup python -m treeenv.main > /tmp/treeenv-server.log 2>&1 < /dev/null &"])
    for _ in range(60):
        try:
            httpx.get(f"{BASE}/tree", timeout=1).raise_for_status(); return
        except Exception:
            time.sleep(0.1)
    raise RuntimeError("controller did not come up")


def schedule_code(sid, t):
    return (f"SAMPLE_ID={sid!r}\nTURN_I=0\nLAST_REWARD=0.0")


def episode(c, env, t):
    rewards = []
    for ti in range(t):
        out = mcp(c, env, f"TURN_I={ti}\n" + TURN_CODE)["stdout"]
        rewards.append(float(out.split("reward=")[1].split()[0]))
    v = mcp(c, env, VERIFY_CODE)["stdout"]
    return rewards, int("ok=1" in v)


def run_naive(c, n_users, n_orders, k, t):
    wall0 = time.monotonic(); setup_ms, rew, verified = [], [], 0
    for s in range(k):
        env = create(c, bundle=BUNDLE_DEFAULT)["env_id"]
        r = mcp(c, env, f"N_USERS={n_users}\nN_ORDERS={n_orders}\n" + SETUP_CODE)  # build DB EVERY episode
        setup_ms.append(float(r["stdout"].split("INIT_MS=")[1].split()[0]))
        mcp(c, env, schedule_code(f"S{s}", t))
        rs, ok = episode(c, env, t); rew += rs; verified += ok
        c.delete(f"{BASE}/env-instance/{env}")
    return {"wall_s": time.monotonic()-wall0, "setup_ms": setup_ms, "reward": rew, "verified": verified}


def run_treeenv(c, n_users, n_orders, k, t):
    wall0 = time.monotonic()
    be = create(c, bundle=BUNDLE_DEFAULT)["env_id"]
    r = mcp(c, be, f"N_USERS={n_users}\nN_ORDERS={n_orders}\n" + SETUP_CODE)  # build DB ONCE
    base_init = float(r["stdout"].split("INIT_MS=")[1].split()[0])
    base = c.post(f"{BASE}/env-instance/{be}/snapshot").json()["snapshot_id"]
    c.delete(f"{BASE}/env-instance/{be}")
    branch_ms, rew, verified = [], [], 0
    for s in range(k):
        t0 = time.monotonic()
        env = create(c, from_snap=base)["env_id"]                    # branch: restore the warm DB, NO rebuild
        branch_ms.append((time.monotonic()-t0)*1000)
        mcp(c, env, schedule_code(f"S{s}", t))
        rs, ok = episode(c, env, t); rew += rs; verified += ok
        c.delete(f"{BASE}/env-instance/{env}")
    return {"wall_s": time.monotonic()-wall0, "base_init": base_init,
            "branch_ms": branch_ms, "reward": rew, "verified": verified}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--users", type=int, default=50000)
    ap.add_argument("--orders", type=int, default=600000)
    ap.add_argument("--k", type=int, default=8)
    ap.add_argument("--t", type=int, default=3)
    args = ap.parse_args()
    print(f"=== text2sql env: TreeEnv vs naive  (users={args.users} orders={args.orders} K={args.k} T={args.t}) ===")
    with httpx.Client(timeout=600) as c:
        print("\n-- naive (build+index in-memory DB per episode) --")
        reset_controller()
        nai = run_naive(c, args.users, args.orders, args.k, args.t)
        print(f"  wall={nai['wall_s']:.2f}s  DB build/episode mean={statistics.mean(nai['setup_ms']):.0f} ms"
              f"  reward={statistics.mean(nai['reward']):.2f}  verified={nai['verified']}/{args.k}")
        print("\n-- treeenv (build DB once, branch per sample) --")
        reset_controller()
        te = run_treeenv(c, args.users, args.orders, args.k, args.t)
        print(f"  wall={te['wall_s']:.2f}s  DB build ONCE={te['base_init']:.0f} ms"
              f"  branch(restore) mean={statistics.mean(te['branch_ms']):.0f} ms"
              f"  reward={statistics.mean(te['reward']):.2f}  verified={te['verified']}/{args.k}")
        sp = nai["wall_s"]/te["wall_s"] if te["wall_s"] else float("inf")
        ok = (nai["verified"]==args.k and te["verified"]==args.k)
        print("\n" + "="*60)
        print(f"  wall: naive {nai['wall_s']:.2f}s vs treeenv {te['wall_s']:.2f}s => {sp:.2f}x")
        print(f"  DB build paid: naive {args.k}x vs treeenv 1x; "
              f"in-memory SQLite survived CRIU restore (verified={te['verified']}/{args.k})")
        print(f"  correctness -> {'PASS' if ok else 'FAIL'}")
        return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
