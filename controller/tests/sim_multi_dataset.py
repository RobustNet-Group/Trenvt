"""Generalize the warm-pool access-pattern test across MANY datasets, using the
user's insight: assume constant per-token time, so the inter-tool-call GAP is
proportional to the assistant RESPONSE LENGTH, and the tool-call ARRIVAL ORDER
across rollouts is just the cumulative response length. That frees us from the
one dataset with real timing (M32) and lets us test whether M32's conclusions
(memoryless arrivals; LRU~=RANDOM; DONE-eviction is the only deployable win;
generation-bound so policy is 2nd-order) hold across models/domains.

For each dataset we pull a sample of trajectories via the HF datasets-server
/rows API (clean JSON, no GB downloads), extract per-rollout sequences of
assistant-response lengths (token proxy), then replay N sampled rollouts
through an M-slot warm pool under several eviction policies. Hit rate depends
ONLY on arrival ORDER, which the response lengths give us.
"""
from __future__ import annotations
import argparse, json, random, statistics, time, urllib.parse, urllib.request
from collections import defaultdict

DSS = "https://datasets-server.huggingface.co/rows"


def fetch_rows(ds, cfg, split, total, page=10):
    rows = []
    off = 0
    while len(rows) < total:
        n = min(page, total - len(rows))
        url = f"{DSS}?dataset={urllib.parse.quote(ds)}&config={cfg}&split={split}&offset={off}&length={n}"
        try:
            with urllib.request.urlopen(url, timeout=60) as r:
                d = json.load(r)
        except Exception as e:
            print(f"    fetch err @off={off}: {e}"); break
        batch = d.get("rows", [])
        if not batch:
            break
        rows.extend(x["row"] for x in batch)
        off += len(batch)
        time.sleep(0.3)               # throttle to avoid datasets-server 429
    return rows


def tok(s):
    return max(1, len(s) // 4)        # ~4 chars/token; monotonic in length (order-preserving)


def extract_swe_agent(rows):
    """trajectory = list of {role: system/ai/user, text}; 'ai' = assistant turn."""
    seqs = []
    for r in rows:
        seq = [tok(m.get("text") or "") for m in (r.get("trajectory") or [])
               if m.get("role") == "ai"]
        if len(seq) >= 2:
            seqs.append(seq)
    return seqs


def extract_openhands(rows):
    """trajectory = messages; assistant msgs with tool_calls = env-touching turns.
    Generated tokens = reasoning content + the tool-call arguments (the code/edit
    payload is generated too — must be counted or we understate the gap)."""
    seqs = []
    for r in rows:
        seq = []
        for m in (r.get("trajectory") or []):
            if m.get("role") == "assistant" and m.get("tool_calls"):
                n = len(m.get("content") or "")
                for tc in (m.get("tool_calls") or []):
                    fn = (tc.get("function") or {}) if isinstance(tc, dict) else {}
                    n += len(str(fn.get("arguments") or "")) + len(str(fn.get("name") or ""))
                seq.append(max(1, n // 4))
        if len(seq) >= 2:
            seqs.append(seq)
    return seqs


def extract_nnetnav(rows):
    """per-step rows; group by id into ordered trajectories. Use len(output) =
    the GENERATED action/reasoning. (NOT n_tokens: that's prompt+output, and the
    web prompt grows each step, which would fake an upward trend / autocorr.)"""
    by = defaultdict(list)
    order = []
    for r in rows:
        i = r.get("id") or r.get("task_name")
        if i not in by:
            order.append(i)
        by[i].append(tok(r.get("output") or ""))
    return [by[i] for i in order if len(by[i]) >= 2]


# ---- warm-pool replay (hit rate depends only on arrival ORDER) ----
def build_stream(seqs, N, rng):
    stream = []
    for i in range(N):
        s = rng.choice(seqs)
        clock = rng.uniform(0, 50.0)          # small random start phase (token units)
        for g in s:
            clock += g
            stream.append((clock, i))
            clock += 1                         # nominal exec (tiny vs gap)
    stream.sort(key=lambda x: x[0])
    return [i for _, i in stream]


def sim(seq, M, policy, rng, last_access=None):
    done = policy.endswith("+DONE"); base = policy.replace("+DONE", "")
    resident, meta, hits, miss = set(), {}, 0, 0
    for idx, i in enumerate(seq):
        if i in resident:
            hits += 1
        else:
            miss += 1
            if len(resident) >= M:
                if base == "LRU":   v = min(resident, key=lambda r: meta[r])
                elif base == "MRU": v = max(resident, key=lambda r: meta[r])
                else:               v = rng.choice(tuple(resident))
                resident.discard(v); meta.pop(v, None)
            resident.add(i)
        meta[i] = idx
        if done and last_access and last_access.get(i) == idx:
            resident.discard(i); meta.pop(i, None)
    return hits / max(hits + miss, 1)


def sim_belady(seq, M):
    future = defaultdict(list)
    for idx in range(len(seq) - 1, -1, -1):
        future[seq[idx]].append(idx)
    resident, hits, miss = set(), 0, 0
    for idx, i in enumerate(seq):
        if future[i] and future[i][-1] == idx:
            future[i].pop()
        if i in resident:
            hits += 1
        else:
            miss += 1
            if len(resident) >= M:
                v = max(resident, key=lambda r: (future[r][-1] if future[r] else 1e18))
                resident.discard(v)
            resident.add(i)
    return hits / max(hits + miss, 1)


def lag1(seqs):
    pairs = [(a, b) for s in seqs for a, b in zip(s, s[1:])]
    if len(pairs) < 3:
        return 0.0
    xs = [a for a, _ in pairs]; ys = [b for _, b in pairs]
    mx, my = statistics.mean(xs), statistics.mean(ys)
    sx, sy = statistics.pstdev(xs), statistics.pstdev(ys)
    if not sx or not sy:
        return 0.0
    return sum((a-mx)*(b-my) for a, b in pairs) / len(pairs) / (sx*sy)


def analyze(name, seqs, N, reps, seed):
    if len(seqs) < 5:
        print(f"\n## {name}: only {len(seqs)} usable trajectories — skipping"); return
    hor = [len(s) for s in seqs]
    print(f"\n## {name}  ({len(seqs)} trajs sampled)")
    print(f"   horizon (turns/traj): p50={int(statistics.median(hor))} mean={statistics.mean(hor):.1f} "
          f"max={max(hor)} | >=10: {100*sum(h>=10 for h in hor)/len(hor):.0f}%   "
          f"resp-len lag-1 autocorr={lag1(seqs):+.3f}")
    cols = ["BELADY", "LRU", "RANDOM", "LRU+DONE", "MRU+DONE"]
    print(f"   {'M':>4} {'M/N':>5} | " + " ".join(f"{c:>8}" for c in cols))
    rng = random.Random(seed)
    streams = [build_stream(seqs, N, rng) for _ in range(reps)]
    las = []
    for s in streams:
        la = {}
        for idx, i in enumerate(s):
            la[i] = idx
        las.append(la)
    for M in sorted(set([2, 4, 8, max(1, N//4), max(1, N//2), N])):
        acc = {c: [] for c in cols}
        for s, la in zip(streams, las):
            acc["BELADY"].append(sim_belady(s, M))
            acc["LRU"].append(sim(s, M, "LRU", rng))
            acc["RANDOM"].append(sim(s, M, "RANDOM", rng))
            acc["LRU+DONE"].append(sim(s, M, "LRU+DONE", rng, la))
            acc["MRU+DONE"].append(sim(s, M, "MRU+DONE", rng, la))
        print(f"   {M:>4} {M/N:>5.2f} | " +
              " ".join(f"{statistics.mean(acc[c]):>7.1%} " for c in cols).rstrip())


def load_axt_csv(path="/tmp/axt_steps.csv"):
    """AxT-dev (M32) from the local CSV, using completion_tokens as the gap, so
    it sits in the SAME response-length framework as the HF datasets."""
    import csv
    by = defaultdict(list)
    try:
        with open(path) as f:
            for r in csv.DictReader(f):
                try:
                    by[r["traj"]].append((int(r["step_idx"]), int(float(r["completion_tokens"]))))
                except (TypeError, ValueError):
                    pass
    except FileNotFoundError:
        return []
    out = []
    for steps in by.values():
        steps.sort()
        seq = [max(1, t) for _, t in steps]
        if len(seq) >= 2:
            out.append(seq)
    return out


DATASETS = [
    ("SWE-agent / llama-70b+ (coding)", "nebius/SWE-agent-trajectories", "default", "train", extract_swe_agent),
    ("OpenHands / Qwen3-480B (coding)", "nebius/SWE-rebench-openhands-trajectories", "default", "train", extract_openhands),
    ("AxT SWE-agent-LM-32B (coding,M32)", "__local_axt__", "", "", None),
    ("NNetNav / llama-8b (web)", "stanfordnlp/nnetnav-wa", "default", "train", extract_nnetnav),
]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--n", type=int, default=32)
    ap.add_argument("--rows", type=int, default=80, help="trajectories (or steps for nnetnav) to pull")
    ap.add_argument("--reps", type=int, default=8)
    ap.add_argument("--seed", type=int, default=7)
    args = ap.parse_args()
    print(f"=== cross-dataset warm-pool replay (arrival order from response length) "
          f"N={args.n} ===")
    for name, ds, cfg, split, extract in DATASETS:
        if ds == "__local_axt__":
            seqs = load_axt_csv()
        else:
            is_step = "nnetnav" in ds                        # nnetnav rows are per-step
            npull = (args.rows * 10) if is_step else args.rows
            rows = fetch_rows(ds, cfg, split, npull, page=(100 if is_step else 10))
            seqs = extract(rows)
        analyze(name, seqs, args.n, args.reps, args.seed)


if __name__ == "__main__":
    main()
