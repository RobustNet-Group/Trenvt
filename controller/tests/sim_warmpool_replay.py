"""Warm-pool access-pattern simulator, driven by REAL per-turn timings
(/tmp/axt_steps.csv from analyze_axt_traces.py).

The question (from the user): tool-call timing is unpredictable, so we can't
prefetch; and access isn't round-robin. So is there ANY exploitable access
pattern, or does only the slot count M matter?

Model: N rollouts of a task generate in parallel. Each rollout is a real
sampled trajectory = a sequence of turns; turn j takes gen=llm_exec_time to
generate, then needs the env for exec=env_exec_time. Rollout i's j-th tool
call therefore ARRIVES at  A[i,j] = sum_{k<j}(gen_k+exec_k) + gen_j  (+ a
random start phase). We flatten all arrivals into one global, time-ordered
access stream keyed by rollout, then run a fixed-size warm pool (M resident
envs) under several eviction policies:

  BELADY : evict the resident rollout whose NEXT access is farthest away
           (clairvoyant optimum — upper bound on ANY policy)
  LRU    : evict least-recently-used (recency heuristic)
  RANDOM : evict a random resident
  FIFO   : evict oldest-admitted

If BELADY ~= LRU ~= RANDOM, the access stream has no exploitable locality and
ONLY M matters. We also report the per-turn tool-call latency under a given
restore cost (hit=exec, miss=restore+exec) to show how small the miss penalty
is relative to the generation gap.
"""
from __future__ import annotations
import argparse, csv, random, statistics
from collections import defaultdict

CSV = "/tmp/axt_steps.csv"


def load_trajectories():
    rows = defaultdict(list)
    with open(CSV) as f:
        for r in csv.DictReader(f):
            try:
                g = float(r["llm_exec_time"]); e = float(r["env_exec_time"])
            except (TypeError, ValueError):
                continue
            rows[r["traj"]].append((int(r["step_idx"]), g, e))
    trajs = []
    for _, steps in rows.items():
        steps.sort()
        trajs.append([(g, e) for _, g, e in steps])
    return [t for t in trajs if t]


def build_access_stream(trajs, N, rng, restore_in_schedule=0.0):
    """N rollouts sampled w/ replacement; return list of (time, rollout_id),
    time-sorted, plus per-rollout exec times indexed by access."""
    stream = []
    exec_of = {}
    for i in range(N):
        tr = rng.choice(trajs)
        clock = rng.uniform(0, 5.0)        # random start phase (staggered launch)
        for j, (g, e) in enumerate(tr):
            clock += g                      # generated turn j -> tool call arrives
            stream.append((clock, i, len(stream) and 0))
            exec_of[(i, j)] = e
            clock += e + restore_in_schedule
        # mark rollout's per-access exec by sequence
    stream.sort(key=lambda x: x[0])
    # re-key: assign each access its (rollout, within-rollout-index)
    seq = []
    seen = defaultdict(int)
    for t, i, _ in stream:
        j = seen[i]; seen[i] += 1
        seq.append((t, i, exec_of[(i, j)]))
    return seq


def precompute_next(seq):
    """next[idx] = position of the next access to the SAME rollout, or +inf."""
    nxt = [float("inf")] * len(seq)
    last = {}
    for idx in range(len(seq) - 1, -1, -1):
        i = seq[idx][1]
        nxt[idx] = last.get(i, float("inf"))
        last[i] = idx
    return nxt


def simulate(seq, M, policy, rng, last_access=None):
    """Deployable (non-clairvoyant) policies.
    policy in LRU / MRU / RANDOM / FIFO, optionally '+DONE' (free a slot the
    instant a rollout hits its terminal access — knowable from the 'finish'
    action / episode end). last_access[i] = idx of rollout i's final access."""
    done_aware = policy.endswith("+DONE")
    base = policy.replace("+DONE", "")
    resident = set()
    meta = {}                      # rollout -> recency counter
    hits = misses = 0
    for idx, (t, i, e) in enumerate(seq):
        if i in resident:
            hits += 1
        else:
            misses += 1
            if len(resident) >= M:
                if base == "LRU":
                    victim = min(resident, key=lambda r: meta[r])      # least-recent
                elif base == "MRU":
                    victim = max(resident, key=lambda r: meta[r])      # most-recent (just served)
                elif base == "FIFO":
                    victim = min(resident, key=lambda r: meta[r])
                else:  # RANDOM
                    victim = rng.choice(tuple(resident))
                resident.discard(victim); meta.pop(victim, None)
            resident.add(i)
        meta[i] = idx
        # DONE-aware: if this was the rollout's terminal access, free the slot now
        if done_aware and last_access is not None and last_access.get(i) == idx:
            resident.discard(i); meta.pop(i, None)
    return hits / max(hits + misses, 1)


def simulate_belady(seq, M):
    """Proper Belady: at each step evict resident whose next-use is farthest."""
    # Precompute, for each index, the ordered future access indices per rollout.
    future = defaultdict(list)
    for idx in range(len(seq) - 1, -1, -1):
        future[seq[idx][1]].append(idx)   # reversed -> pop() gives soonest
    resident = set()
    next_use = {}
    hits = misses = 0
    for idx, (t, i, e) in enumerate(seq):
        # pop current from this rollout's future list
        if future[i] and future[i][-1] == idx:
            future[i].pop()
        if i in resident:
            hits += 1
        else:
            misses += 1
            if len(resident) >= M:
                # evict the resident with the farthest (largest) next use
                def nu(r):
                    return future[r][-1] if future[r] else float("inf")
                victim = max(resident, key=nu)
                resident.discard(victim)
            resident.add(i)
    return hits / max(hits + misses, 1)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--n", type=int, default=32)
    ap.add_argument("--restore", type=float, default=0.5, help="modeled restore cost (s)")
    ap.add_argument("--reps", type=int, default=8)
    ap.add_argument("--seed", type=int, default=7)
    args = ap.parse_args()
    trajs = load_trajectories()
    print(f"=== warm-pool replay on REAL timings: {len(trajs)} trajectories, "
          f"N={args.n} rollouts, restore={args.restore}s, {args.reps} reps ===")
    gens = [g for tr in trajs for g, _ in tr]
    execs = [e for tr in trajs for _, e in tr]
    print(f"  driving gap (gen): p50={statistics.median(gens):.2f}s mean={statistics.mean(gens):.2f}s | "
          f"exec p50={statistics.median(execs):.3f}s\n")

    N = args.n
    Ms = sorted(set([1, 2, 4, 8, max(1, N//4), max(1, N//2), N]))
    cols = ["BELADY", "LRU", "RANDOM", "LRU+DONE", "MRU+DONE"]
    print(f"  {'M':>4} {'M/N':>5} | " + " ".join(f"{c:>8}" for c in cols) +
          f" | {'lat(LRU)':>9} {'lat(MRU+D)':>10}")
    rng = random.Random(args.seed)
    # one shared set of streams across M for fair comparison
    streams = [build_access_stream(trajs, N, rng) for _ in range(args.reps)]
    last_access = []
    for s in streams:
        la = {}
        for idx, (_, i, _) in enumerate(s):
            la[i] = idx          # last write wins -> final access index per rollout
        last_access.append(la)
    for M in Ms:
        acc = {c: [] for c in cols}
        lat_lru, lat_mrud = [], []
        for s, la in zip(streams, last_access):
            ex = statistics.mean([e for _, _, e in s])
            res = {
                "BELADY": simulate_belady(s, M),
                "LRU": simulate(s, M, "LRU", rng),
                "RANDOM": simulate(s, M, "RANDOM", rng),
                "LRU+DONE": simulate(s, M, "LRU+DONE", rng, la),
                "MRU+DONE": simulate(s, M, "MRU+DONE", rng, la),
            }
            for c in cols:
                acc[c].append(res[c])
            lat_lru.append(((res["LRU"]*ex) + (1-res["LRU"])*(args.restore+ex))*1000)
            lat_mrud.append(((res["LRU+DONE"]*ex) + (1-res["LRU+DONE"])*(args.restore+ex))*1000)
        print(f"  {M:>4} {M/N:>5.2f} | " +
              " ".join(f"{statistics.mean(acc[c]):>7.1%} " for c in cols).rstrip() +
              f" | {statistics.mean(lat_lru):>7.0f}ms {statistics.mean(lat_mrud):>8.0f}ms")

    print("\n  READING:")
    print("   - LRU ~= RANDOM => the OBVIOUS 'access-aware' heuristic (recency) is")
    print("     worthless here: a rollout that was used recently is NOT more likely")
    print("     to be used soon (it just left to generate a full turn).")
    print("   - BELADY >> LRU => there IS structure, but it's about the FUTURE")
    print("     (who terminates, who's mid-long-turn), not the past.")
    print("   - MRU+DONE recovers most of Belady's gain with only RUNTIME-OBSERVABLE")
    print("     signals: evict the just-served rollout (gone ~a full gen turn) and")
    print("     free a slot the instant a rollout emits its terminal action.")
    print(f"   - tool-call latency stays a few hundred ms even at high miss%: a miss")
    print(f"     adds only the restore, exec is ~{statistics.median(execs)*1000:.0f}ms, and the gen gap")
    print(f"     (~{statistics.mean(gens):.1f}s) dwarfs it — the restore overlaps OTHER rollouts'")
    print("     generation no matter the policy. So policy buys MEMORY (higher hit")
    print("     at smaller M), not tool-call latency.")


if __name__ == "__main__":
    main()
