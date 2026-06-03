"""Real agentic-training SIMULATION on TreeEnv (Terminal-Bench shaped).

Drives 50 task prompts x K samples (rollouts) through the warm pool, replaying a
per-sample trace. Models batched decode: per step the generation wait =
response_tokens * TPOT (default 200 ms); BATCH (256) sets how many samples decode
concurrently. Samples of one prompt share that prompt's base snapshot; identical
bases are deduped. For every sample we log, per step: the agent command, the
observation, the filesystem state, the switch (activate) latency and the
execution latency. A per-sample state oracle (a journal file + step counter that
lives in the sample's own branch) lets us verify the multiplexing is correct —
each sample must always resume ITS OWN accumulated state across CRIU switches.

Generation time is VIRTUAL (a clock that orders tool-call arrivals); switch and
exec latencies are MEASURED for real on the live controller. Actually sleeping
tokens*TPOT across 250 samples would take hours and tells us nothing extra.

Build the real dataset first with prep_tbench_data.py (or pass --source synthetic).
  python eval_terminal_bench.py --prompts 50 --samples 5 --m 32 --source /tmp/tbench_dataset.json
"""
from __future__ import annotations
import argparse, json, os, random, shutil, statistics, subprocess, time
import httpx

BASE = "http://127.0.0.1:8000"; BUNDLE = "/var/lib/treeenv/bundles/test"

# ---- the env-side code: a persistent /bin/sh + a do_step() that runs the agent
#      command, appends to the per-sample journal (state oracle), and captures
#      the /work filesystem state. Lives in USER_NS so CRIU restores it. ----
BASE_SETUP = r'''
import subprocess, os, select, time, json
def _spawn():
    global SH
    SH = subprocess.Popen(["/bin/sh"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          stderr=subprocess.STDOUT, bufsize=0)
if "SH" not in globals():
    _spawn()
    RESPAWNS = 0
    def _run(cmd, timeout=4.0):
        # Self-healing: real agent commands can kill or hang /bin/sh. The journal
        # lives on the FS (survives respawn + CRIU), so state continuity holds.
        global SH, RESPAWNS
        if SH.poll() is not None:
            _spawn(); RESPAWNS += 1
        data = (cmd + "\necho __DONE__$?__\n").encode()
        try:
            SH.stdin.write(data); SH.stdin.flush()
        except (BrokenPipeError, OSError):
            _spawn(); RESPAWNS += 1
            try:
                SH.stdin.write(data); SH.stdin.flush()
            except Exception:
                return "", "ERR"
        buf = b""; end = time.time() + timeout
        while time.time() < end:
            r, _, _ = select.select([SH.stdout], [], [], 0.2)
            if r:
                try:
                    c = os.read(SH.stdout.fileno(), 65536)
                except OSError:
                    break
                if not c: break
                buf += c
                if b"__DONE__" in buf: break
        txt = buf.decode(errors="replace")
        if b"__DONE__" not in buf:          # hung command -> kill + respawn for a clean next step
            try: SH.kill()
            except Exception: pass
            _spawn(); RESPAWNS += 1
            return txt[-1200:], "TIMEOUT"
        i = txt.find("__DONE__")
        return txt[:i], txt[i+8:].split("__", 1)[0]
    def do_step(cmd, n):
        out, code = _run(cmd)
        _run("mkdir -p /work")
        safe = cmd.replace("'", "").replace("\n", " ")[:70]
        _run("echo " + repr("step " + str(n) + " : " + safe) + " >> /work/journal")
        # track the agent's working area (/app) + our journal area (/work)
        fs, _ = _run("find /app /work -type f 2>/dev/null | sort")
        jl, _ = _run("wc -l < /work/journal 2>/dev/null")
        files = [x for x in fs.strip().split("\n") if x]
        return json.dumps({"out": out.strip()[-1200:], "exit": str(code).strip(),
                           "files": files, "journal_lines": jl.strip(), "sh_respawns": RESPAWNS})
    _run("mkdir -p /work /app")      # /app is the TB-2 task working dir; create it so file ops land
print("BASE_READY")
'''


def reset_controller(m):
    subprocess.run(["sudo", "pkill", "-9", "-f", "python -m treeenv.main"], check=False)
    subprocess.run(["sudo", "rm", "-rf", "/var/lib/treeenv/nodes", "/var/lib/treeenv/treeenv.db",
                    "/var/lib/treeenv/treeenv.db-wal", "/var/lib/treeenv/treeenv.db-shm",
                    "/tmp/treeenv-server.log"], check=False)
    subprocess.run(["sudo", "mkdir", "-p", "/var/lib/treeenv/nodes"], check=True)
    time.sleep(0.6)
    subprocess.Popen(["sudo", "bash", "-c",
        f"source /home/ubuntu/.venv/bin/activate && cd /workspace/controller && "
        f"TREEENV_WARM_SLOTS={m} nohup python -m treeenv.main "
        f"> /tmp/treeenv-server.log 2>&1 < /dev/null &"])
    for _ in range(100):
        try:
            httpx.get(f"{BASE}/tree", timeout=1).raise_for_status(); return
        except Exception:
            time.sleep(0.1)
    raise RuntimeError("controller did not come up")


# ---------------- data model ----------------
# A "dataset" is a list of prompts; each prompt: {id, base_key, instruction,
# samples: [ [ {cmd, resp_tokens}, ... ]  (one list of steps per sample) ] }

def load_synthetic(n_prompts, k, seed):
    rng = random.Random(seed)
    VERBS = ["ls -la /work", "mkdir -p /work/d{n}", "echo hello{n} > /work/f{n}.txt",
             "cat /work/f{n}.txt", "pwd", "echo val{n}", "touch /work/mark{n}",
             "rm -f /work/f{n}.txt", "find /work -type f", "wc -l /work/journal"]
    prompts = []
    for p in range(n_prompts):
        base_key = "py-sh"        # all share one base here (one bundle)
        samples = []
        for s in range(k):
            n_steps = rng.randint(4, 9)
            steps = []
            for j in range(n_steps):
                cmd = rng.choice(VERBS).format(n=f"{p}_{s}_{j}")
                steps.append({"cmd": cmd, "resp_tokens": rng.randint(30, 600)})
            samples.append(steps)
        prompts.append({"id": f"task{p:02d}", "base_key": base_key,
                        "instruction": f"synthetic terminal task {p}", "samples": samples})
    return prompts


def load_file(path, n_prompts, k):
    with open(path) as f:
        data = json.load(f)
    return data[:n_prompts]      # already in the data model; trim to n_prompts


# ---------------- controller helpers ----------------
def exec_py(c, eid, code, timeout=60):
    r = c.post(f"{BASE}/env-instance/{eid}/mcp", json={"jsonrpc":"2.0","id":1,
        "method":"tools/call","params":{"name":"exec_python","arguments":{
        "code": code, "auto_snapshot": False}}}, timeout=timeout).json()
    return r.get("result", {})


def provision_bases(c, prompts):
    """One base snapshot per unique base_key (dedup). Returns {base_key: snap}."""
    snaps = {}
    for bk in sorted({p["base_key"] for p in prompts}):
        e = c.post(f"{BASE}/env-instance", json={"bundle_path": BUNDLE}).json()
        eid = e["env_id"]
        res = exec_py(c, eid, BASE_SETUP)
        assert "BASE_READY" in (res.get("stdout") or ""), f"base setup failed: {res}"
        snaps[bk] = c.post(f"{BASE}/env-instance/{eid}/snapshot").json()["snapshot_id"]
        c.delete(f"{BASE}/env-instance/{eid}")
    return snaps


def build_schedule(prompts, tpot, batch):
    """Flatten all (arrival_virtual_s, prompt_idx, sample_idx, step_idx) and sort
    by arrival. Arrival = cumulative generation wait of that sample's steps. All
    samples in a wave (<=batch) start at t=0; waves beyond batch start later."""
    events = []
    flat_samples = []
    for pi, p in enumerate(prompts):
        for si, steps in enumerate(p["samples"]):
            flat_samples.append((pi, si, steps))
    for idx, (pi, si, steps) in enumerate(flat_samples):
        wave = idx // batch
        clock = wave * 0.0            # waves modeled as starting together here; refine if needed
        for j, st in enumerate(steps):
            clock += st["resp_tokens"] * tpot     # generate, then the tool call arrives
            events.append({"t": clock, "pi": pi, "si": si, "j": j,
                           "cmd": st["cmd"], "resp_tokens": st["resp_tokens"]})
    events.sort(key=lambda e: e["t"])
    return events, len(flat_samples)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--prompts", type=int, default=50)
    ap.add_argument("--samples", type=int, default=5)
    ap.add_argument("--m", type=int, default=16, help="warm slots")
    ap.add_argument("--tpot", type=float, default=0.2, help="time per output token (s)")
    ap.add_argument("--batch", type=int, default=256)
    ap.add_argument("--source", default="synthetic", help="'synthetic' or a dataset JSON file")
    ap.add_argument("--out", default="/tmp/tbench_sim")
    ap.add_argument("--seed", type=int, default=13)
    args = ap.parse_args()

    prompts = (load_synthetic(args.prompts, args.samples, args.seed)
               if args.source == "synthetic" else load_file(args.source, args.prompts, args.samples))
    out = args.out
    if os.path.isdir(out): shutil.rmtree(out)
    os.makedirs(out, exist_ok=True)

    reset_controller(args.m)
    print(f"=== TreeEnv terminal-bench sim: {len(prompts)} prompts x up to {args.samples} samples, "
          f"M={args.m}, TPOT={args.tpot}s, batch={args.batch} ===")

    with httpx.Client(timeout=120) as c:
        bases = provision_bases(c, prompts)
        print(f"  provisioned {len(bases)} unique base snapshot(s): {list(bases)}")
        events, n_samples = build_schedule(prompts, args.tpot, args.batch)
        print(f"  {n_samples} samples, {len(events)} total steps; driving in arrival order ...")

        # per-sample running record
        rec = {}   # (pi,si) -> {steps:[...], prev_files:[...]}
        switch_ms, exec_ms, gen_ms = [], [], []
        statuses = {"warm_hit": 0, "cold_restore": 0, "cold_new": 0}
        oracle_fail = 0
        t0 = time.monotonic()
        for k, e in enumerate(events):
            pi, si, j = e["pi"], e["si"], e["j"]
            p = prompts[pi]; rid = f"{p['id']}_s{si}"
            code = ("import sys, json\n"
                    "sys.stdout.write(do_step(%r, %d))\n" % (e["cmd"], j))
            r = c.post(f"{BASE}/v1/pool_step", json={
                "rollout_id": rid, "base_snapshot": bases[p["base_key"]], "bundle_path": BUNDLE,
                "tool": {"name": "exec_python", "arguments": {"code": code}},
                "auto_snapshot": False}, timeout=120).json()
            st = r.get("status", "?"); statuses[st] = statuses.get(st, 0) + 1
            sw = r.get("activate_ms", 0.0); ex = r.get("exec_ms", 0.0)
            try:
                payload = json.loads(r["result"]["stdout"])
            except Exception:
                payload = {"out": str(r.get("result", {}))[:300], "exit": "?",
                           "files": [], "journal_lines": "?"}
            switch_ms.append(sw); exec_ms.append(ex); gen_ms.append(e["resp_tokens"]*args.tpot*1000)
            # ORACLE: after j+1 steps for this sample, the journal must have j+1 lines
            jl = payload.get("journal_lines", "?")
            ok = (str(jl) == str(j + 1))
            if not ok: oracle_fail += 1
            slot = rec.setdefault((pi, si), {"steps": [], "prev": []})
            files = payload.get("files", [])
            added = sorted(set(files) - set(slot["prev"]))
            removed = sorted(set(slot["prev"]) - set(files))
            slot["prev"] = files
            slot["steps"].append({
                "step": j, "arrival_s": round(e["t"], 3), "cmd": e["cmd"],
                "resp_tokens": e["resp_tokens"], "gen_wait_ms": round(e["resp_tokens"]*args.tpot*1000, 1),
                "switch_ms": round(sw, 2), "exec_ms": round(ex, 2), "status": st,
                "exit": payload.get("exit"), "observation": payload.get("out", "")[:800],
                "fs_added": added, "fs_removed": removed, "fs_total": len(files),
                "journal_lines": jl, "oracle_ok": ok})

        wall = time.monotonic() - t0

        # write per-sample logs
        for (pi, si), slot in rec.items():
            p = prompts[pi]
            d = os.path.join(out, p["id"], f"sample_{si}")
            os.makedirs(d, exist_ok=True)
            with open(os.path.join(d, "trace.json"), "w") as f:
                json.dump({"prompt_id": p["id"], "instruction": p["instruction"],
                           "base_key": p["base_key"], "sample": si, "steps": slot["steps"]}, f, indent=2)
        summary = {
            "prompts": len(prompts), "samples": n_samples, "steps": len(events),
            "warm_slots_M": args.m, "tpot_s": args.tpot, "batch": args.batch,
            "wall_s": round(wall, 2), "status_counts": statuses,
            "switch_ms": {"p50": round(statistics.median(switch_ms), 1),
                          "mean": round(statistics.mean(switch_ms), 1), "max": round(max(switch_ms), 1)},
            "exec_ms": {"p50": round(statistics.median(exec_ms), 1),
                        "mean": round(statistics.mean(exec_ms), 1), "max": round(max(exec_ms), 1)},
            "gen_wait_ms": {"p50": round(statistics.median(gen_ms), 1),
                            "mean": round(statistics.mean(gen_ms), 1)},
            "switch_hidden_in_gap_pct": round(100*sum(1 for s, g in zip(switch_ms, gen_ms) if s <= g)/len(events), 1),
            "warm_hit_pct": round(100*statuses.get("warm_hit", 0)/len(events), 1),
            "oracle_failures": oracle_fail, "oracle": "PASS" if oracle_fail == 0 else "FAIL",
        }
        with open(os.path.join(out, "summary.json"), "w") as f:
            json.dump(summary, f, indent=2)
        print(json.dumps(summary, indent=2))
        print(f"  per-sample logs -> {out}/<task>/sample_<k>/trace.json")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
