"""Multi-sample random-walk benchmark on AEnv-style envs — multiple task
types.

Compares cold-start whole-process create/restore against TreeEnv's
incremental snapshot+branch model on two different AEnv-style task
shapes:

  TASK 'shell' — mini-terminal style:
      Heavy setup builds a 30 MB corpus and indexes. Per-turn uses the
      `execute_command` tool against the persistent /bin/sh subprocess
      inside the env. Per-sample state lives in shell variables
      (`SAMPLE_ID`) and per-sample log files — both preserved by CRIU
      restore because the bash subprocess is part of the dumped process
      tree.

  TASK 'python' — stateful-heap style:
      Heavy setup imports hashlib + json, builds a 50 000-entry dict
      and a 5 MB bytearray inside the sentinel's Python interpreter.
      Per-turn uses `exec_python` to mutate that in-memory state. State
      lives in the Python heap; CRIU preserves the interpreter mid-
      execution, so closures, dicts, object identity all survive restore.

Both tasks use the AEnv-style sentinel runtime (`@register_tool` in
`/root/env/main.py` for the shell task; built-in `exec_python` for the
Python task). For each task we measure cold_start vs treeenv on K
samples × T turns with random switching across samples in treeenv mode,
then verify each sample's final snapshot has the expected per-sample
state.
"""

from __future__ import annotations

import argparse
import base64
import json
import random
import subprocess
import sys
import time
from dataclasses import dataclass, field, asdict
from typing import Any, Callable, Protocol

import httpx

BASE = "http://127.0.0.1:8000"
BUNDLE_DEFAULT = "/var/lib/treeenv/bundles/test"


# ============== task protocol ===========================================

class Task(Protocol):
    """An AEnv-style task definition for the benchmark."""
    name: str
    lazy_restore: bool

    def run_setup(self, c: httpx.Client, env_id: str) -> float: ...
    def run_turn(self, c: httpx.Client, env_id: str,
                 sample_id: str, turn_idx: int) -> tuple[float, str]: ...
    def run_turn_no_snap(self, c: httpx.Client, env_id: str,
                         sample_id: str, turn_idx: int) -> tuple[float, str]: ...
    def verify(self, c: httpx.Client, env_id: str,
               sample_id: str, expected_t: int) -> dict: ...


# ============== HTTP/MCP plumbing =======================================

def rpc(c: httpx.Client, env_id: str, method: str, params: dict | None = None) -> dict:
    body = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}}
    r = c.post(f"{BASE}/env-instance/{env_id}/mcp", json=body, timeout=300)
    r.raise_for_status()
    out = r.json()
    if "error" in out:
        raise RuntimeError(f"rpc error: {out['error']}")
    return out["result"]


def call_tool(c, env_id, name, **args) -> dict:
    return rpc(c, env_id, "tools/call",
               {"name": name, "arguments": args})


def create_env(c, *, bundle: str | None = None,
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


def delete_env(c, env_id: str) -> None:
    c.delete(f"{BASE}/env-instance/{env_id}", timeout=30)


def snapshot_now(c, env_id: str) -> dict:
    r = c.post(f"{BASE}/env-instance/{env_id}/snapshot", timeout=120)
    r.raise_for_status()
    return r.json()


def nodes_dir_size_bytes() -> int:
    r = subprocess.run(["du", "-sb", "/var/lib/treeenv/nodes"],
                       capture_output=True, text=True)
    if r.returncode != 0:
        return -1
    return int(r.stdout.split()[0])


def fmt_bytes(n: int) -> str:
    if n < 0:
        return "?"
    f = float(n)
    for unit in ("B", "K", "M", "G"):
        if f < 1024:
            return f"{f:.0f}{unit}"
        f /= 1024
    return f"{f:.1f}T"


# ============== shell task ==============================================

SHELL_SETUP = r"""
set -e
mkdir -p /work
head -c 30000000 /dev/urandom | base64 -w 64 > /work/corpus.txt
tr -s '[:space:]' '\n' < /work/corpus.txt \
  | cut -c1-2 | sort | uniq -c | sort -rn > /work/freq.txt
md5sum /work/corpus.txt /work/freq.txt > /work/manifest.txt
sha256sum /work/corpus.txt >> /work/manifest.txt
seq 1 100000 | awk '{print $1, $1*$1}' > /work/squares.txt
export TASK_NAME=mini-terminal-bench
echo setup-done
"""


def shell_turn_cmd(sample_id: str, turn_idx: int) -> str:
    if turn_idx == 1:
        return (
            f"export SAMPLE_ID={sample_id} && "
            f"mkdir -p /work/sample-{sample_id} && "
            f"echo \"sample {sample_id} init\" > /work/sample-{sample_id}/log.txt && "
            f"echo \"turn=${{SAMPLE_ID}}.{turn_idx}\" >> /work/sample-${{SAMPLE_ID}}/log.txt && "
            f"wc -l < /work/sample-${{SAMPLE_ID}}/log.txt"
        )
    return (
        f"echo \"turn=${{SAMPLE_ID}}.{turn_idx}\" >> /work/sample-${{SAMPLE_ID}}/log.txt && "
        f"wc -l < /work/sample-${{SAMPLE_ID}}/log.txt"
    )


class ShellTask:
    name = "shell"
    lazy_restore = False

    def run_setup(self, c, env_id) -> float:
        t0 = time.monotonic()
        call_tool(c, env_id, "execute_command",
                  command=SHELL_SETUP, timeout=30.0)
        return (time.monotonic() - t0) * 1000

    def run_turn(self, c, env_id, sample_id, turn_idx) -> tuple[float, str]:
        t0 = time.monotonic()
        r = call_tool(c, env_id, "execute_command",
                      command=shell_turn_cmd(sample_id, turn_idx), timeout=15.0)
        return (time.monotonic() - t0) * 1000, r["snapshot_id"]

    def run_turn_no_snap(self, c, env_id, sample_id, turn_idx) -> tuple[float, str]:
        t0 = time.monotonic()
        r = call_tool(c, env_id, "execute_command",
                      command=shell_turn_cmd(sample_id, turn_idx), timeout=15.0,
                      auto_snapshot=False)
        return (time.monotonic() - t0) * 1000, r["snapshot_id"]

    def verify(self, c, env_id, sample_id, expected_t) -> dict:
        # 1. Persistent shell var
        r = call_tool(c, env_id, "execute_command",
                      command="echo $SAMPLE_ID", timeout=5.0)
        sid_actual = r["result"]["stdout"].strip()
        # 2. Log line count + content
        r = call_tool(c, env_id, "execute_command",
                      command=f"wc -l < /work/sample-{sample_id}/log.txt",
                      timeout=5.0)
        n_lines = int(r["result"]["stdout"].strip() or 0)
        r = call_tool(c, env_id, "execute_command",
                      command=f"cat /work/sample-{sample_id}/log.txt",
                      timeout=5.0)
        log = r["result"]["stdout"]
        expected = list(range(1, expected_t + 1))
        got = []
        bad = False
        for line in log.splitlines():
            if line.startswith(f"turn={sample_id}."):
                try:
                    got.append(int(line.split(".")[-1]))
                except ValueError:
                    bad = True
            elif line.startswith("turn="):
                bad = True  # cross-sample marker
        return {
            "sample": sample_id,
            "ok_sample_id": sid_actual == sample_id,
            "ok_count": n_lines == expected_t + 1,
            "ok_turn_set": sorted(got) == expected,
            "ok_isolation": not bad,
            "got_n_lines": n_lines, "expected_n_lines": expected_t + 1,
            "got_turns": sorted(got), "expected_turns": expected,
            "ok": (sid_actual == sample_id and n_lines == expected_t + 1
                   and sorted(got) == expected and not bad),
        }


# ============== python task =============================================

PY_SETUP = """
import hashlib, gc
# Heavy CPU work at setup time: ~3-4 s of sha256 to simulate the kind
# of one-time index/tokenizer build that an RL prompt setup might do.
# We derive a 64-bit fingerprint from the work and DROP the working
# memory — this is the realistic shape: model load + derived state,
# then the bulk of the temporary buffers are released so per-turn
# memory deltas stay small.
_tmp_sha = {hashlib.sha256(str(i).encode()).hexdigest(): i
            for i in range(1_000_000)}
fingerprint_sha = sum(len(k) for k in _tmp_sha) & 0xFFFFFFFFFFFFFFFF
del _tmp_sha
_tmp_sha512 = {hashlib.sha512(str(i).encode()).hexdigest(): i
               for i in range(200_000)}
fingerprint_sha512 = sum(len(k) for k in _tmp_sha512) & 0xFFFFFFFFFFFFFFFF
del _tmp_sha512
gc.collect()
gc.disable()
# Persistent (small) heap state.
sample_id = None
history = []
last_hash = None
manifest = {"task": "python-kv",
            "fingerprint_sha": fingerprint_sha,
            "fingerprint_sha512": fingerprint_sha512}
"""


def py_turn_code(sample_id: str, turn_idx: int) -> str:
    if turn_idx == 1:
        return (
            f"sample_id = {sample_id!r}\n"
            f"history = [{sample_id!r}]\n"
            f"key = hashlib.sha256(f'{{sample_id}}-{turn_idx}'.encode()).hexdigest()\n"
            f"history.append(('turn', {turn_idx}, key))\n"
            f"last_hash = key\n"
        )
    return (
        f"key = hashlib.sha256(f'{{sample_id}}-{turn_idx}'.encode()).hexdigest()\n"
        f"history.append(('turn', {turn_idx}, key))\n"
        f"last_hash = key\n"
    )


class PythonTask:
    name = "python"
    # The Python task builds a multi-MB heap during setup. Lazy-pages
    # restore avoids eagerly populating that heap on every branch/switch
    # — pages get demand-faulted in only when the agent's turn actually
    # touches them. Big win on tasks with large unused RSS.
    lazy_restore = True

    def run_setup(self, c, env_id) -> float:
        t0 = time.monotonic()
        rpc(c, env_id, "tools/call",
            {"name": "exec_python",
             "arguments": {"code": PY_SETUP, "timeout": 30.0}})
        return (time.monotonic() - t0) * 1000

    def run_turn(self, c, env_id, sample_id, turn_idx) -> tuple[float, str]:
        t0 = time.monotonic()
        r = rpc(c, env_id, "tools/call",
                {"name": "exec_python",
                 "arguments": {"code": py_turn_code(sample_id, turn_idx),
                               "timeout": 15.0}})
        return (time.monotonic() - t0) * 1000, r["snapshot_id"]

    def run_turn_no_snap(self, c, env_id, sample_id, turn_idx) -> tuple[float, str]:
        t0 = time.monotonic()
        r = rpc(c, env_id, "tools/call",
                {"name": "exec_python",
                 "arguments": {"code": py_turn_code(sample_id, turn_idx),
                               "timeout": 15.0, "auto_snapshot": False}})
        return (time.monotonic() - t0) * 1000, r["snapshot_id"]

    def verify(self, c, env_id, sample_id, expected_t) -> dict:
        # Empty exec returns vars
        r = rpc(c, env_id, "tools/call",
                {"name": "exec_python",
                 "arguments": {"code": "", "timeout": 5.0}})
        v = r["vars"]
        # history should be [<sample_id>, ('turn', 1, hash1), ('turn', 2, hash2), ...]
        sid_got = v.get("sample_id")
        hist_repr = v.get("history", "")
        # Count tuples
        import re as _re
        turns_in_hist = _re.findall(r"\('turn',\s*(\d+),", hist_repr)
        turns_in_hist = sorted(int(x) for x in turns_in_hist)
        expected = list(range(1, expected_t + 1))
        return {
            "sample": sample_id,
            "ok_sample_id": sid_got == repr(sample_id),
            "ok_turn_set": turns_in_hist == expected,
            "got_sample_id": sid_got,
            "got_turns": turns_in_hist,
            "expected_turns": expected,
            "ok": sid_got == repr(sample_id) and turns_in_hist == expected,
        }


# ============== records =================================================

@dataclass
class ModeResult:
    task: str
    mode: str
    k: int
    t: int
    wall_ms: float
    setup_total_ms: float = 0.0
    branch_ms: list[float] = field(default_factory=list)
    switch_ms: list[float] = field(default_factory=list)
    tool_ms: list[float] = field(default_factory=list)
    delete_ms: list[float] = field(default_factory=list)
    leaf_snaps: dict[str, str] = field(default_factory=dict)
    on_disk_bytes: int = 0
    verifications: list[dict] = field(default_factory=list)
    all_verified: bool = False


# ============== runners =================================================

def run_cold_start(c, task: Task, bundle: str, k: int, t: int) -> ModeResult:
    r = ModeResult(task=task.name, mode="cold_start", k=k, t=t, wall_ms=0)
    wall0 = time.monotonic()
    for s in range(1, k + 1):
        sid = f"S{s}"
        env = create_env(c, bundle=bundle)
        env_id = env["env_id"]
        r.setup_total_ms += task.run_setup(c, env_id)
        last_snap = ""
        for ti in range(1, t + 1):
            ms, last_snap = task.run_turn(c, env_id, sid, ti)
            r.tool_ms.append(ms)
        r.leaf_snaps[sid] = last_snap
        t_del0 = time.monotonic()
        delete_env(c, env_id)
        r.delete_ms.append((time.monotonic() - t_del0) * 1000)
    r.wall_ms = (time.monotonic() - wall0) * 1000
    r.on_disk_bytes = nodes_dir_size_bytes()
    return r


def run_treeenv(c, task: Task, bundle: str, k: int, t: int,
                rng: random.Random) -> ModeResult:
    """One shared setup. Keep a single env-instance live at a time. The
    random walk uses /v1/switch (parallel dump_old || restore_new) to
    move to a different branch, and runs turns in *leader mode*
    (auto_snapshot=False) — so consecutive turns on the same sample don't
    pay a per-turn CRIU dump."""
    r = ModeResult(task=task.name, mode="treeenv", k=k, t=t, wall_ms=0)
    wall0 = time.monotonic()

    base = create_env(c, bundle=bundle)
    base_id = base["env_id"]
    r.setup_total_ms += task.run_setup(c, base_id)
    setup_snap = snapshot_now(c, base_id)["snapshot_id"]
    delete_env(c, base_id)

    leaves: dict[str, str] = {f"S{s}": setup_snap for s in range(1, k + 1)}
    next_turn: dict[str, int] = {f"S{s}": 1 for s in range(1, k + 1)}

    pending = [sid for sid, n in next_turn.items() if n <= t]
    if not pending:
        r.leaf_snaps = leaves
        r.wall_ms = (time.monotonic() - wall0) * 1000
        r.on_disk_bytes = nodes_dir_size_bytes()
        return r

    # First sample: just branch.
    first_sid = rng.choice(pending)
    t_b0 = time.monotonic()
    env = create_env(c, from_snap=leaves[first_sid], lazy=task.lazy_restore)
    r.branch_ms.append((time.monotonic() - t_b0) * 1000)
    cur_env = env["env_id"]
    cur_sid = first_sid

    while pending:
        # Turn on cur sample in leader mode (no auto-snapshot).
        ms, _ = task.run_turn_no_snap(c, cur_env, cur_sid, next_turn[cur_sid])
        r.tool_ms.append(ms)
        next_turn[cur_sid] += 1
        pending = [sid for sid, n in next_turn.items() if n <= t]
        if not pending:
            # Final dump — switch to a phantom snap doesn't apply; just
            # take an explicit snapshot on the cur env.
            snap = snapshot_now(c, cur_env)
            leaves[cur_sid] = snap["snapshot_id"]
            t_del0 = time.monotonic()
            delete_env(c, cur_env)
            r.delete_ms.append((time.monotonic() - t_del0) * 1000)
            break
        # Pick next sample, maybe same.
        next_sid = rng.choice(pending)
        if next_sid == cur_sid:
            continue  # no switch needed
        # Switch: dump_old || restore_new (in parallel).
        t_sw0 = time.monotonic()
        sw = c.post(f"{BASE}/v1/switch", json={
            "from_env_id": cur_env,
            "to_snapshot": leaves[next_sid],
            "lazy_pages": task.lazy_restore,
        }, timeout=60).json()
        r.switch_ms.append((time.monotonic() - t_sw0) * 1000)
        leaves[cur_sid] = sw["old_leaf_snapshot_id"]
        cur_env = sw["new_env_id"]
        cur_sid = next_sid

    r.leaf_snaps = leaves
    r.wall_ms = (time.monotonic() - wall0) * 1000
    r.on_disk_bytes = nodes_dir_size_bytes()
    return r


def verify_leaves(c, task: Task, result: ModeResult) -> None:
    for sid, snap in sorted(result.leaf_snaps.items()):
        env = create_env(c, from_snap=snap)
        eid = env["env_id"]
        v = task.verify(c, eid, sid, result.t)
        v["snap"] = snap
        result.verifications.append(v)
        delete_env(c, eid)
    result.all_verified = all(v["ok"] for v in result.verifications)


# ============== rendering ===============================================

def stats(xs: list[float]) -> str:
    if not xs:
        return "—"
    xs2 = sorted(xs)
    return (f"n={len(xs2)} min={min(xs2):.0f} p50={xs2[len(xs2)//2]:.0f} "
            f"max={max(xs2):.0f} mean={sum(xs2)/len(xs2):.0f}")


def render_mode(r: ModeResult) -> None:
    print(f"\n  [{r.task} / {r.mode}]  wall={r.wall_ms/1000:.2f}s  "
          f"on-disk={fmt_bytes(r.on_disk_bytes)}")
    print(f"    setup total          {r.setup_total_ms:.0f} ms")
    if r.branch_ms:
        print(f"    branch (restore)     {stats(r.branch_ms)}")
    if r.switch_ms:
        print(f"    switch (restore)     {stats(r.switch_ms)}")
    print(f"    per-turn tool call   {stats(r.tool_ms)}")
    print(f"    delete env-instance  {stats(r.delete_ms)}")
    n_ok = sum(1 for v in r.verifications if v["ok"])
    print(f"    verifications        {n_ok}/{r.k} "
          f"{'PASS' if r.all_verified else 'FAIL'}")


def render_pair(cs: ModeResult, te: ModeResult) -> None:
    speedup = cs.wall_ms / te.wall_ms if te.wall_ms else float("inf")
    disk_ratio = cs.on_disk_bytes / max(te.on_disk_bytes, 1)
    saved = cs.setup_total_ms - te.setup_total_ms
    print()
    print(f"  TASK '{cs.task}':  speedup {speedup:.2f}×   "
          f"disk {disk_ratio:.2f}×   setup saved {saved/1000:.2f}s")


def reset_controller() -> None:
    try:
        c = httpx.Client(timeout=5)
        envs = c.get(f"{BASE}/tree").json().get("env_instances", [])
        for e in envs:
            try:
                c.delete(f"{BASE}/env-instance/{e['id']}")
            except Exception:
                pass
        c.close()
    except Exception:
        pass
    subprocess.run(["sudo", "pkill", "-9", "-f", "python -m treeenv.main"],
                   check=False)
    subprocess.run(["sudo", "rm", "-rf",
                    "/var/lib/treeenv/nodes",
                    "/var/lib/treeenv/sockets",
                    "/var/lib/treeenv/treeenv.db",
                    "/var/lib/treeenv/treeenv.db-wal",
                    "/var/lib/treeenv/treeenv.db-shm",
                    "/tmp/treeenv-server.log"], check=False)
    subprocess.run(["sudo", "mkdir", "-p",
                    "/var/lib/treeenv/nodes",
                    "/var/lib/treeenv/sockets"], check=True)
    time.sleep(0.5)
    subprocess.Popen(
        ["sudo", "bash", "-c",
         "source /home/ubuntu/.venv/bin/activate && cd /workspace/controller && "
         "nohup python -m treeenv.main > /tmp/treeenv-server.log 2>&1 < /dev/null &"],
    )
    for _ in range(60):
        try:
            httpx.get(f"{BASE}/tree", timeout=1).raise_for_status()
            return
        except Exception:
            time.sleep(0.1)
    raise RuntimeError("controller failed to come up")


# ============== main ====================================================

def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--bundle", default=BUNDLE_DEFAULT)
    ap.add_argument("--k", type=int, default=8)
    ap.add_argument("--t", type=int, default=4)
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--tasks", default="shell,python",
                    help="comma-separated subset of {shell,python}")
    ap.add_argument("--json-out", default=None)
    args = ap.parse_args()

    rng = random.Random(args.seed)
    tasks_by_name = {"shell": ShellTask(), "python": PythonTask()}
    tasks = [tasks_by_name[n.strip()] for n in args.tasks.split(",") if n.strip()]

    all_results: dict[str, dict[str, ModeResult]] = {}
    with httpx.Client(timeout=300) as c:
        for task in tasks:
            print(f"\n====== TASK: {task.name}  (K={args.k}  T={args.t}) ======")
            print("-- cold_start --")
            reset_controller()
            cs = run_cold_start(c, task, args.bundle, args.k, args.t)
            verify_leaves(c, task, cs)
            render_mode(cs)

            print("-- treeenv (random switching) --")
            reset_controller()
            te = run_treeenv(c, task, args.bundle, args.k, args.t, rng)
            verify_leaves(c, task, te)
            render_mode(te)

            render_pair(cs, te)
            all_results[task.name] = {"cold_start": cs, "treeenv": te}

    # Final summary
    print()
    print("=" * 72)
    print(f"  TreeEnv vs cold-start whole-process c/r — K={args.k} T={args.t}")
    print("=" * 72)
    print(f"  {'task':<10} {'cold_start':>12} {'treeenv':>12} "
          f"{'speedup':>9} {'disk cold':>10} {'disk te':>10} {'disk ratio':>11}")
    all_pass = True
    for name, modes in all_results.items():
        cs, te = modes["cold_start"], modes["treeenv"]
        all_pass &= cs.all_verified and te.all_verified
        sp = cs.wall_ms / te.wall_ms if te.wall_ms else float("inf")
        dr = cs.on_disk_bytes / max(te.on_disk_bytes, 1)
        print(f"  {name:<10} {cs.wall_ms/1000:>10.2f}s  {te.wall_ms/1000:>10.2f}s   "
              f"{sp:>7.2f}× {fmt_bytes(cs.on_disk_bytes):>10} "
              f"{fmt_bytes(te.on_disk_bytes):>10} {dr:>9.2f}×")
    print("=" * 72)
    print(f"  verdict: {'PASS' if all_pass else 'FAIL'}")

    if args.json_out:
        with open(args.json_out, "w") as f:
            json.dump({n: {m: asdict(r) for m, r in v.items()}
                       for n, v in all_results.items()}, f, indent=2)

    return 0 if all_pass else 1


if __name__ == "__main__":
    sys.exit(main())
