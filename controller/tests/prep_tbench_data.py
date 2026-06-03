"""Build a real Terminal-Bench-2 dataset for sim_terminal_bench.py.

Source: harborframework/terminal-bench-2-leaderboard (HF) — real agent trajectories.
We draw the first 50 tasks (alphabetical) x up to K samples, pulling each sample
from a different Terminus2 leaderboard run (job). Per agent step we take the
literal shell command (tool_calls[].arguments.keystrokes) and the response length
in tokens (metrics.completion_tokens, or len(message+reasoning)/4 for local runs).
Prompts + base images come from the terminal-bench-2 repo (best-effort).

Output: a JSON list in sim_terminal_bench.py's data model ->
  [{id, base_key, instruction, samples: [[{cmd, resp_tokens}, ...], ...]}]
"""
from __future__ import annotations
import argparse, json, time, urllib.parse, urllib.request

HF = "https://huggingface.co"
DS = "datasets/harborframework/terminal-bench-2-leaderboard"
ROOT = f"submissions/terminal-bench/2.0"
# Terminus2 runs to draw samples from (API-served first -> real token counts).
SUBS = ["Terminus2__Claude-Opus-4.6", "Terminus2__GPT-5.3-Codex", "Terminus2__Kimi-k2.5",
        "Terminus2__Minimax-m2.5", "Terminus2__DeepSeek-V3.2", "Terminus2__GLM-5",
        "Terminus2__GLM-4.7"]
REPOS = ["harbor-framework/terminal-bench-2", "laude-institute/terminal-bench-2"]


def _get(url, timeout=40):
    for _ in range(3):
        try:
            with urllib.request.urlopen(url, timeout=timeout) as r:
                return r.read()
        except Exception:
            time.sleep(0.5)
    return None


def tree(path, recursive=False):
    url = (f"{HF}/api/{DS}/tree/main/{urllib.parse.quote(path)}"
           f"?recursive={'true' if recursive else 'false'}&expand=false")
    b = _get(url)
    if not b:
        return []
    try:
        return json.loads(b)
    except Exception:
        return []


def list_dirs(path):
    return sorted(x["path"] for x in tree(path) if x.get("type") == "directory")


def fetch_file(path):
    return _get(f"{HF}/{DS}/resolve/main/{urllib.parse.quote(path)}")


def parse_traj(raw, max_steps):
    try:
        j = json.loads(raw)
    except Exception:
        return []
    steps = j.get("steps") or j.get("trajectory") or []
    out = []
    for s in steps:
        if s.get("source") not in ("agent", None):
            continue
        cmd = None
        for tc in (s.get("tool_calls") or []):
            args = tc.get("arguments") or {}
            if isinstance(args, str):
                try: args = json.loads(args)
                except Exception: args = {}
            ks = args.get("keystrokes") or args.get("command")
            if ks:
                cmd = ks; break
        if not cmd or not cmd.strip():
            continue
        m = s.get("metrics") or {}
        ct = m.get("completion_tokens") or 0
        if not ct:
            txt = (s.get("message") or "") + (s.get("reasoning_content") or "")
            ct = max(1, len(txt) // 4)
        out.append({"cmd": cmd, "resp_tokens": int(ct)})
        if len(out) >= max_steps:
            break
    return out


def repo_files(task):
    """(instruction, base_key) best-effort from the TB-2 repo."""
    instr, base = f"terminal-bench-2 task: {task}", "tb2-default"
    for repo in REPOS:
        b = _get(f"https://raw.githubusercontent.com/{repo}/main/{task}/instruction.md")
        if b:
            instr = b.decode(errors="replace")[:600].strip(); break
    for repo in REPOS:
        for p in (f"{task}/environment/Dockerfile", f"{task}/Dockerfile"):
            b = _get(f"https://raw.githubusercontent.com/{repo}/main/{p}")
            if b:
                for ln in b.decode(errors="replace").splitlines():
                    if ln.strip().upper().startswith("FROM "):
                        base = ln.split(None, 1)[1].strip(); break
                break
        if base != "tb2-default":
            break
    return instr, base


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--tasks", type=int, default=50)
    ap.add_argument("--samples", type=int, default=5)
    ap.add_argument("--max-steps", type=int, default=8)
    ap.add_argument("--out", default="/tmp/tbench_dataset.json")
    args = ap.parse_args()

    # 1. collect (sub, job, {task: trialpath}) runs in order
    runs = []
    for sub in SUBS:
        for jobp in list_dirs(f"{ROOT}/{sub}"):
            trials = {}
            for tp in list_dirs(jobp):
                name = tp.split("/")[-1]
                task = name.rsplit("__", 1)[0]
                trials[task] = tp
            if trials:
                runs.append((sub, jobp.split("/")[-1], trials))
                print(f"  run: {sub}/{jobp.split('/')[-1]}  ({len(trials)} trials)")
    if not runs:
        raise SystemExit("no runs found")

    # 2. first N tasks alphabetically (union across runs)
    all_tasks = sorted({t for _, _, tr in runs for t in tr})
    tasks = all_tasks[:args.tasks]
    print(f"  {len(all_tasks)} distinct tasks; using first {len(tasks)}")

    # 3. per task, gather up to K samples from runs in order
    dataset = []
    for ti, task in enumerate(tasks):
        samples = []
        for sub, job, trials in runs:
            if len(samples) >= args.samples:
                break
            tp = trials.get(task)
            if not tp:
                continue
            raw = fetch_file(f"{tp}/agent/trajectory.json")
            time.sleep(0.15)
            if not raw or len(raw) < 20:
                continue
            steps = parse_traj(raw, args.max_steps)
            if steps:
                samples.append(steps)
        if not samples:
            continue
        instr, base = repo_files(task)
        time.sleep(0.1)
        dataset.append({"id": task, "base_key": base, "instruction": instr, "samples": samples})
        ns = [len(s) for s in samples]
        print(f"  [{ti+1}/{len(tasks)}] {task}: {len(samples)} samples, steps={ns}, base={base[:40]}")

    with open(args.out, "w") as f:
        json.dump(dataset, f)
    tot_samples = sum(len(p["samples"]) for p in dataset)
    tot_steps = sum(len(s) for p in dataset for s in p["samples"])
    print(f"\n  wrote {len(dataset)} tasks, {tot_samples} samples, {tot_steps} steps -> {args.out}")


if __name__ == "__main__":
    raise SystemExit(main())
