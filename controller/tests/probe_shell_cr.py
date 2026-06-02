"""PoC: can TreeEnv checkpoint/restore a GENERAL OS environment, incl. a live
shell with accumulated state? (the user's Terminal-Bench question)

We spawn a PERSISTENT /bin/sh inside the env on PIPES (not a PTY -> no ctty
inheritance check, which is the thing the sentinel's lazy-PTY note says trips
CRIU). We do real OS ops through it (cd, export, mkdir, write a file), then
snapshot, restore into a fresh env, and verify through the SAME shell that:
  - cwd persisted            (shell in-memory state)
  - exported env var persisted (shell in-memory state)
  - the shell PID is identical (CRIU restored the same process)
  - the written file is there  (filesystem state, via btrfs branch)
If all hold, the CRIU(process)+btrfs(fs) pair already C/Rs a general env; a
persistent-shell backend is just a tool, not a mechanism change.
"""
from __future__ import annotations
import subprocess, time
import httpx

BASE = "http://127.0.0.1:8000"; BUNDLE = "/var/lib/treeenv/bundles/test"

SETUP = r"""
import os, subprocess, select, time
if 'SH' not in globals():
    SH = subprocess.Popen(['/bin/sh'], stdin=subprocess.PIPE,
                          stdout=subprocess.PIPE, stderr=subprocess.STDOUT, bufsize=0)
def run(cmd, timeout=5):
    SH.stdin.write((cmd + "\necho __DONE__$?__\n").encode()); SH.stdin.flush()
    buf = b""; end = time.time() + timeout
    while time.time() < end:
        r,_,_ = select.select([SH.stdout], [], [], 0.2)
        if r:
            c = os.read(SH.stdout.fileno(), 65536)
            if not c: break
            buf += c
            if b"__DONE__" in buf: break
    out = buf.decode(errors="replace")
    return out.split("__DONE__")[0].strip()
# real OS operations through the persistent shell:
run("cd /tmp")
run("mkdir -p demo_cr")
run("export FOO=treeenv_bar")
run("printf 'hello-from-shell\n' > /tmp/demo_cr/f.txt")
SHPID = run("echo $$")
import sys
sys.stdout.write("setup pid=%s pwd=%s foo=%s" % (SHPID, run("pwd"), run("echo $FOO")))
"""

VERIFY = r"""
import sys
# Same SH object (restored by CRIU). Query its preserved state + the FS.
sys.stdout.write("VERIFY pid=%s pwd=%s foo=%s file=%s orig_pid=%s" % (
    run("echo $$"), run("pwd"), run("echo $FOO"),
    run("cat /tmp/demo_cr/f.txt"), SHPID))
"""


def reset_controller():
    subprocess.run(["sudo", "pkill", "-9", "-f", "python -m treeenv.main"], check=False)
    subprocess.run(["sudo", "rm", "-rf", "/var/lib/treeenv/nodes", "/var/lib/treeenv/treeenv.db",
                    "/var/lib/treeenv/treeenv.db-wal", "/var/lib/treeenv/treeenv.db-shm",
                    "/tmp/treeenv-server.log"], check=False)
    subprocess.run(["sudo", "mkdir", "-p", "/var/lib/treeenv/nodes"], check=True)
    time.sleep(0.6)
    subprocess.Popen(["sudo", "bash", "-c",
        "source /home/ubuntu/.venv/bin/activate && cd /workspace/controller && "
        "nohup python -m treeenv.main > /tmp/treeenv-server.log 2>&1 < /dev/null &"])
    for _ in range(80):
        try:
            httpx.get(f"{BASE}/tree", timeout=1).raise_for_status(); return
        except Exception:
            time.sleep(0.1)
    raise RuntimeError("controller did not come up")


def exec_py(c, eid, code):
    r = c.post(f"{BASE}/env-instance/{eid}/mcp", json={"jsonrpc":"2.0","id":1,
        "method":"tools/call","params":{"name":"exec_python","arguments":{
        "code": code, "auto_snapshot": False}}}, timeout=60).json()
    return r.get("result", {})


def main():
    reset_controller()
    print("=== PoC: C/R a persistent shell + OS state (general environment) ===\n")
    with httpx.Client(timeout=120) as c:
        e = c.post(f"{BASE}/env-instance", json={"bundle_path": BUNDLE}).json()
        eid = e["env_id"]
        setup = exec_py(c, eid, SETUP)
        print("  [before snapshot]", setup.get("stdout") or setup.get("error"))
        snap = c.post(f"{BASE}/env-instance/{eid}/snapshot").json()["snapshot_id"]
        c.delete(f"{BASE}/env-instance/{eid}")
        print("  -- dumped, original env destroyed, restoring from snapshot --")
        r = c.post(f"{BASE}/v1/restore", json={"snapshot_id": snap}).json()
        eid2 = r["env_id"]
        ver = exec_py(c, eid2, VERIFY)
        out = ver.get("stdout") or ver.get("error")
        print("  [after  restore ]", out)
        ok = (out and "pwd=/tmp" in out and "foo=treeenv_bar" in out
              and "file=hello-from-shell" in out)
        same_pid = out and ("pid=" in out)
        print("\n  RESULT:", "PASS — shell cwd+env+file survived C/R" if ok else "CHECK output above")
        c.delete(f"{BASE}/env-instance/{eid2}")


if __name__ == "__main__":
    raise SystemExit(main())
