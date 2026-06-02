"""Parse the AxT-dev SWE-agent-LM-32B (ctx131072) trajectory head and extract
the per-turn signals TreeEnv cares about:

  Q1 horizon       : steps per trajectory (do long horizons exist? -> the
                     per-turn re-restore penalty compounds over T turns).
  Q2 the GAP       : per-turn LLM generation time (llm_exec_time) and
                     completion tokens -> is the restore (~0.3-0.9s) small
                     vs the gap? what is the gap distribution?
  Q3 locality      : within-rollout lag-1 autocorrelation of turn duration
                     (does a long/short turn predict the next? -> recency
                     would then predict re-access -> smart eviction could win)
                     and tool-call sequence.

Also dumps per-step rows to CSV so the warm-pool replay simulator can drive a
realistic staggered-arrival schedule off the empirical gap distribution.
"""
from __future__ import annotations
import json, re, statistics, csv

SRC = "/tmp/axt_head.jsonl"
OUT_CSV = "/tmp/axt_steps.csv"
FUNC_RE = re.compile(r"<function=([a-zA-Z0-9_]+)")


def pct(xs, p):
    xs = sorted(xs)
    if not xs:
        return 0.0
    k = (len(xs) - 1) * p
    f = int(k)
    return xs[f] if f + 1 >= len(xs) else xs[f] + (xs[f+1]-xs[f]) * (k-f)


def describe(name, xs, unit=""):
    if not xs:
        print(f"  {name}: (none)"); return
    print(f"  {name}: n={len(xs)} min={min(xs):.3g} p10={pct(xs,.1):.3g} "
          f"p50={pct(xs,.5):.3g} mean={statistics.mean(xs):.3g} "
          f"p90={pct(xs,.9):.3g} p99={pct(xs,.99):.3g} max={max(xs):.3g} {unit}")


def main():
    raw = open(SRC, "rb").read()
    lines = raw.split(b"\n")
    # drop last (truncated by the range request); keep complete lines
    lines = lines[:-1]
    trajs = []
    bad = 0
    for ln in lines:
        if not ln.strip():
            continue
        try:
            trajs.append(json.loads(ln))
        except Exception:
            bad += 1
    print(f"=== AxT-dev ctx131072 head: {len(trajs)} complete trajectories "
          f"({bad} undecodable), {len(raw)//(1024*1024)} MB ===\n")

    horizons, comp_toks, llm_t, env_t, step_t = [], [], [], [], []
    lag1_pairs = []          # (llm_t[i], llm_t[i+1]) within a rollout
    tool_counts = {}
    rewards = []
    rows = []
    for ti, tr in enumerate(trajs):
        steps = tr.get("trajectory_steps") or []
        if not steps:
            continue
        horizons.append(len(steps))
        if "reward" in tr:
            try: rewards.append(float(tr["reward"]))
            except Exception: pass
        seq_llm = []
        for s in steps:
            ct = s.get("token_usage_completion")
            lt = s.get("llm_exec_time")
            et = s.get("env_exec_time")
            tt = s.get("total_step_time")
            action = s.get("action") or ""
            m = FUNC_RE.search(action)
            tool = m.group(1) if m else "(none)"
            tool_counts[tool] = tool_counts.get(tool, 0) + 1
            if isinstance(ct, (int, float)): comp_toks.append(ct)
            if isinstance(lt, (int, float)): llm_t.append(lt); seq_llm.append(lt)
            if isinstance(et, (int, float)): env_t.append(et)
            if isinstance(tt, (int, float)): step_t.append(tt)
            rows.append([ti, s.get("step_idx"), ct, lt, et, tt, tool])
        for a, b in zip(seq_llm, seq_llm[1:]):
            lag1_pairs.append((a, b))

    print("Q1 HORIZON (agent steps per trajectory):")
    describe("steps/traj", horizons, "steps")
    n_ge10 = sum(1 for h in horizons if h >= 10)
    n_ge20 = sum(1 for h in horizons if h >= 20)
    print(f"     >=10 steps: {n_ge10}/{len(horizons)} ({100*n_ge10/len(horizons):.0f}%)   "
          f">=20 steps: {n_ge20}/{len(horizons)} ({100*n_ge20/len(horizons):.0f}%)")

    print("\nQ2 THE GAP (per-turn generation cost a restore could overlap):")
    describe("llm_exec_time", llm_t, "s   <- the generation gap")
    describe("completion_tokens", comp_toks, "tok")
    describe("env_exec_time", env_t, "s   <- the tool-call exec")
    describe("total_step_time", step_t, "s")
    # how does a ~0.5s restore compare to the gap?
    for r in (0.3, 0.6, 0.9):
        frac = sum(1 for g in llm_t if g >= r) / max(len(llm_t), 1)
        print(f"     fraction of turns whose gen-gap >= {r:.1f}s restore: {100*frac:.0f}%")

    print("\nQ3 LOCALITY (is turn duration autocorrelated within a rollout?):")
    if len(lag1_pairs) > 2:
        xs = [a for a, _ in lag1_pairs]; ys = [b for _, b in lag1_pairs]
        mx, my = statistics.mean(xs), statistics.mean(ys)
        cov = sum((a-mx)*(b-my) for a, b in lag1_pairs) / len(lag1_pairs)
        sx = statistics.pstdev(xs); sy = statistics.pstdev(ys)
        r = cov / (sx*sy) if sx and sy else 0.0
        print(f"  lag-1 autocorrelation of llm_exec_time: r={r:.3f}  (n={len(lag1_pairs)} pairs)")
        print(f"     (|r|~0 => turn durations memoryless within a rollout => arrivals")
        print(f"      drift to random => only #slots M helps, not smart eviction;")
        print(f"      r>>0 => bursty => recency predicts re-access => eviction policy matters)")
    print(f"  tool-call mix: " + ", ".join(f"{k}={v}" for k, v in
          sorted(tool_counts.items(), key=lambda x: -x[1])))
    if rewards:
        print(f"  trajectory reward: mean={statistics.mean(rewards):.2f} "
              f"resolved(>0)={sum(1 for x in rewards if x>0)}/{len(rewards)}")

    with open(OUT_CSV, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["traj", "step_idx", "completion_tokens", "llm_exec_time",
                    "env_exec_time", "total_step_time", "tool"])
        w.writerows(rows)
    print(f"\n  wrote {len(rows)} per-step rows -> {OUT_CSV}")


if __name__ == "__main__":
    main()
