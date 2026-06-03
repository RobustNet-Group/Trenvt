# TreeEnv — findings (organized by topic)

A topic-indexed map of what we learned and the evidence behind it. The
chronological dev log is `smoke_progress.md` (its "Milestone N" numbers are
just timestamps — use this doc to find things by *what they are*). Archived
investigation scripts: `.legacy/experiments/` (see its README).

## 1. The mechanism — two-layer checkpoint/restore
TreeEnv snapshots an env as **process+memory (CRIU)** + **filesystem (btrfs
subvolume, CoW per branch)**. Rollouts branch from one shared base snapshot.
- *Filesystem isolation* via btrfs subvolumes; overlayfs is blocked (host `/`
  is overlayfs). — `probe_btrfs_fs.sh`, log: M21.
- *Run as root*: one controller calls criu/runc directly (no per-op sudo). — M12.

## 2. Restore latency — what it does and doesn't depend on
- **Depth-independent**: incremental-restore latency does *not* grow with branch
  chain depth; it is RSS-bound (each page read once from its latest copy). —
  `probe_depth_scaling.py`, M22.
- **"Touch" = page write, not read**: only writes dirty the incremental delta;
  CPython object reads dirty refcounts, flat buffers don't. — `probe_touch_readwrite.py`, M22.
- **Switch cost is ~100% CRIU** dump+restore; controller plumbing is negligible. — `probe_switch_breakdown.py`.
- **`--lazy-pages` is a dead end for the re-checkpoint loop** (UFFD fill marks
  pages soft-dirty → next dump goes full); useful only restore-then-discard. — `probe_lazy_restore.py`, M24.
- **PID-reuse limitation**: first incremental dump after a restore falls back to
  full, then recovers. — known.

## 3. Warm pool & access patterns
- **Correct under concurrency** (`_pool_lock` + pinning): 60 concurrent calls, 0
  errors. — `probe_warm_concurrent.py`, M25.
- **The wall-clock gap vs N parallel is restore COUNT, not cost**: per-restore
  latency is identical; TreeEnv just does more restores (a miss per turn when
  M < working set); collapses to parallel at M=N. — `probe_restore_bottleneck.py`, M31.
- **Real per-turn timings** (from `AxT-dev/swe-agent-lm-32b` traces): generation
  gap p50 2.2 s / mean 4.9 s ≫ restore ~0.5 s ≫ tool-exec 0.12 s; turn duration
  is ~memoryless (lag-1 autocorr ≈ 0). — `analyze_axt_traces.py`, M32.
- **No exploitable recency**: replayed on real traces, LRU ≈ random; clairvoyant
  Belady ~2×s the hit rate but isn't deployable. — `sim_warmpool_replay.py`, M32.
- **The access pattern is workload-specific** (4 datasets, 3 models, 2 domains):
  the best eviction policy flips by workload; policy is 2nd-order because the
  regime is generation-bound. Prefetch is dead (arrivals unpredictable). —
  `sim_multi_dataset.py`, M33.

## 4. The honest comparison — what TreeEnv actually buys
- **vs N live containers**: TreeEnv trades wall-clock for **memory** (M·R
  resident vs N·R). For light per-rollout RSS, N-parallel fits and is free; the
  value needs GB-class per-rollout footprint. — `eval_parallel_vs_treeenv.py`, M29.
- **Tool-call latency is untouched**: per-turn `exec` is identical warm vs cold;
  the switch is an inter-turn cost that hides in the generation gap. —
  `eval_per_turn.py`, M30.

## 5. Memory & CPU footprint
- **RAM binds, not CPU**: per-rollout RSS ≈ the working set (~14 MB env
  overhead); idle CPU between turns is ~0%. Controller RSS ≈ 2 MB. — `probe_mem_cpu.py`, M34.
- **Cross-rollout dedup is untapped**: clones of one base share **0** pages out
  of the box (PSS = RSS = M·R). The biggest lever is CoW-from-shared-base /
  fork-from-snapshot (or KSM) → resident cost `base + M·δ`. — `probe_mem_cpu.py`, M34.

## 6. General environment (Terminal-Bench shape)
- **A live shell survives C/R**: a persistent `/bin/sh` keeps its cwd, exported
  env vars, and the same PID across dump → destroy → restore; file writes
  persist via the btrfs branch. So CRIU(process)+btrfs(fs) already checkpoints a
  general OS environment; a Terminal-Bench gym is a pipe-shell backend + fuller
  rootfs. — `probe_shell_cr.py`, M35.

## 7. The gyms (demonstrated env shapes)
Each is a small adapter on the unchanged engine; recipes in `scripts/recipes/`,
clean results in `results.md`.
- **AEnv multi** — shell + in-memory python; the benchmark of record. — `eval_aenv_multi.py`.
- **Search-R1** — retrieval/QA; amortize a built BM25 index. — `eval_searchr1.py`, M23.
- **SWE / coding** — edit_file + run_tests, execution reward, per-branch FS isolation. — `eval_swe.py`, M26.
- **text2sql** — in-memory SQLite (a C-extension heap) survives CRIU. — `eval_sql.py`, M27.
- **GB-class data agent** — per-turn breakdown; tool-call latency invariant. — `eval_per_turn.py`, M30.
- **Terminal-Bench-2 (real traces)** — end-to-end RL-batch simulation: 50 prompts ×
  5 samples = 250 rollouts of real Terminus2 trajectories; multiplexing-correctness
  oracle PASS across 1631 switches, switch hidden in the generation gap. —
  `eval_terminal_bench.py` + `prep_tbench_data.py`, M36.
