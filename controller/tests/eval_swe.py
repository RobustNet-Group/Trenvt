"""A SWE-bench / SkyRL-coding-style agent env on TreeEnv vs naive baseline.

A *different gym shape* from Search-R1 (retrieval/QA): here the agent edits
source files and runs tests. It exercises the parts Search-R1 didn't:
  - the EXPENSIVE init is a repo checkout + warming the import graph (what
    TreeEnv amortizes vs a naive rebuild-per-episode);
  - turns MUTATE the filesystem (edit_file), so it depends on per-branch FS
    isolation (M21) — two rollouts editing the same file must not collide;
  - reward = the test suite passes (SWE-bench-style execution reward).

Faithful to the SkyRL/SWE protocol shape (edit + run tests + outcome
reward), pure stdlib + offline (unittest, no pip/network). Tools:
  read_file(path) / edit_file(path, content) / run_tests() -> passed:bool.

We compare naive (rebuild repo each episode) vs treeenv (build once, branch)
and verify (a) the scripted fix makes tests pass, and (b) a sibling branch
that did NOT apply the fix still fails — i.e. file edits are isolated.
"""
from __future__ import annotations
import argparse, statistics, subprocess, time
import httpx

BASE = "http://127.0.0.1:8000"; BUNDLE_DEFAULT = "/var/lib/treeenv/bundles/test"

# --- the env, as code run inside the sentinel -------------------------------
# Heavy init: write an N-module "repo" to /root/repo (one module has a BUG),
# plus a test, and import the whole package (warms the import graph — the
# slow, amortizable part). compute() should return x*6; the bug returns x*5.
SETUP_CODE = r"""
import os, time, importlib, sys
_t0 = time.monotonic()
REPO = "/root/repo"; PKG = os.path.join(REPO, "pkg")
os.makedirs(PKG, exist_ok=True)
open(os.path.join(PKG, "__init__.py"), "w").close()
# N filler modules (the "checkout" — size that makes import non-trivial)
for i in range(N_MODULES):
    with open(os.path.join(PKG, f"m{i}.py"), "w") as f:
        f.write(f"def f{i}(x):\n    return x + {i}\n")
# the buggy module under test
with open(os.path.join(PKG, "buggy.py"), "w") as f:
    f.write("def compute(x):\n    return x * 5   # BUG: should be x * 6\n")
# warm the import graph (slow): import every module
sys.path.insert(0, REPO)
import pkg
for i in range(N_MODULES):
    importlib.import_module(f"pkg.m{i}")
INIT_MS = (time.monotonic() - _t0) * 1000.0
sys.stdout.write("INIT_MS=%.0f modules=%d" % (INIT_MS, N_MODULES))
"""

READ_BUGGY = r"""
import sys
sys.stdout.write(open("/root/repo/pkg/buggy.py").read())
"""

# the scripted policy's edit: replace the buggy line with the fix
EDIT_FIX = r"""
p = "/root/repo/pkg/buggy.py"
open(p, "w").write("def compute(x):\n    return x * 6   # fixed\n")
import sys; sys.stdout.write("edited")
"""

# run the test suite (fresh subprocess import -> reflects the on-disk edit)
RUN_TESTS = r"""
import subprocess, sys
r = subprocess.run([sys.executable, "-c",
    "import sys; sys.path.insert(0,'/root/repo'); import pkg.buggy as b; "
    "print('PASS' if b.compute(5)==30 else 'FAIL')"],
    capture_output=True, text=True)
sys.stdout.write((r.stdout or r.stderr).strip())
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


def episode(c, env, n_modules):
    """test (fails) -> edit the buggy file -> test (passes). Returns (pre,post)."""
    # turn 1: the test fails before the fix
    pre = mcp(c, env, RUN_TESTS)["stdout"]
    # turn 2: edit (FS mutation)
    mcp(c, env, EDIT_FIX)
    # turn 3: tests pass
    post = mcp(c, env, RUN_TESTS)["stdout"]
    return pre, post


def run_naive(c, k, n_modules):
    wall0 = time.monotonic(); setup_ms, passed = [], 0
    for s in range(k):
        env = create(c, bundle=BUNDLE_DEFAULT)["env_id"]
        r = mcp(c, env, f"N_MODULES={n_modules}\n" + SETUP_CODE)        # heavy build EVERY episode
        setup_ms.append(float(r["stdout"].split("INIT_MS=")[1].split()[0]))
        pre, post = episode(c, env, n_modules)
        passed += int(pre == "FAIL" and post == "PASS")
        c.delete(f"{BASE}/env-instance/{env}")
    return {"wall_s": time.monotonic()-wall0, "setup_ms": setup_ms, "passed": passed}


def run_treeenv(c, k, n_modules):
    wall0 = time.monotonic()
    base_env = create(c, bundle=BUNDLE_DEFAULT)["env_id"]
    r = mcp(c, base_env, f"N_MODULES={n_modules}\n" + SETUP_CODE)       # heavy build ONCE
    base_init = float(r["stdout"].split("INIT_MS=")[1].split()[0])
    base = c.post(f"{BASE}/env-instance/{base_env}/snapshot").json()["snapshot_id"]
    c.delete(f"{BASE}/env-instance/{base_env}")
    branch_ms, passed = [], 0
    for s in range(k):
        t = time.monotonic()
        env = create(c, from_snap=base)["env_id"]                       # branch, NO rebuild
        branch_ms.append((time.monotonic()-t)*1000)
        pre, post = episode(c, env, n_modules)
        passed += int(pre == "FAIL" and post == "PASS")
        c.delete(f"{BASE}/env-instance/{env}")
    return {"wall_s": time.monotonic()-wall0, "base_init": base_init,
            "branch_ms": branch_ms, "passed": passed, "base": base}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--modules", type=int, default=4000)
    ap.add_argument("--k", type=int, default=8)
    args = ap.parse_args()
    print(f"=== SWE-style env (edit+test): TreeEnv vs naive  (modules={args.modules} K={args.k}) ===")

    with httpx.Client(timeout=600) as c:
        print("\n-- naive (rebuild repo + reimport per episode) --")
        reset_controller()
        nai = run_naive(c, args.k, args.modules)
        print(f"  wall={nai['wall_s']:.2f}s  repo build/episode mean={statistics.mean(nai['setup_ms']):.0f} ms"
              f"  fixed={nai['passed']}/{args.k}")

        print("\n-- treeenv (build repo once, branch per sample) --")
        reset_controller()
        te = run_treeenv(c, args.k, args.modules)
        print(f"  wall={te['wall_s']:.2f}s  repo build ONCE={te['base_init']:.0f} ms"
              f"  branch mean={statistics.mean(te['branch_ms']):.0f} ms  fixed={te['passed']}/{args.k}")

        # FS isolation: a fresh branch that did NOT apply the fix still fails
        a = create(c, from_snap=te["base"])["env_id"]
        mcp(c, a, EDIT_FIX); a_post = mcp(c, a, RUN_TESTS)["stdout"]
        b = create(c, from_snap=te["base"])["env_id"]
        b_post = mcp(c, b, RUN_TESTS)["stdout"]          # B never edited
        c.delete(f"{BASE}/env-instance/{a}"); c.delete(f"{BASE}/env-instance/{b}")
        iso_ok = (a_post == "PASS" and b_post == "FAIL")
        print(f"\n  FS isolation: A(edited)->{a_post}  B(sibling,unedited)->{b_post}  "
              f"{'OK (edits isolated)' if iso_ok else 'FAIL (leak!)'}")

        sp = nai["wall_s"]/te["wall_s"] if te["wall_s"] else float("inf")
        ok = (nai["passed"]==args.k and te["passed"]==args.k and iso_ok)
        print("\n" + "="*60)
        print(f"  wall: naive {nai['wall_s']:.2f}s vs treeenv {te['wall_s']:.2f}s => {sp:.2f}x")
        print(f"  repo build paid: naive {args.k}x vs treeenv 1x")
        print(f"  correctness: naive {nai['passed']}/{args.k} treeenv {te['passed']}/{args.k} "
              f"isolation={'ok' if iso_ok else 'FAIL'} -> {'PASS' if ok else 'FAIL'}")
        return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
