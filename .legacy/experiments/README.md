# Archived experiments

One-off investigation scripts used to derive TreeEnv's design findings. They
are **not** part of the shipped framework — their conclusions are what matter,
and those live in `doc/smoke_progress.md` (chronological log) and
`doc/findings.md` (organized by topic). Kept here for archaeology /
reproducibility. Each is named by what it investigates:

| script | question it answered | finding |
|---|---|---|
| `probe_depth_scaling.py` | does incremental-restore latency grow with chain depth? | no — restore is RSS-bound, not depth-bound (pagemap is full-address-space interval metadata) |
| `probe_touch_readwrite.py` | what counts as a "touch" for the incremental delta — reads or writes? | only page **writes** dirty the delta; CPython object reads dirty refcounts, flat buffers don't |
| `probe_switch_breakdown.py` | where does a branch switch spend its time? | ~100% CRIU dump+restore; controller plumbing is negligible |
| `probe_lazy_restore.py` | can `--lazy-pages` (UFFD) speed the re-checkpoint loop? | no — UFFD fill marks pages soft-dirty → next incremental dump goes full; useful only for restore-then-discard |
| `probe_btrfs_fs.sh` | can per-branch filesystem isolation work here? | yes via btrfs subvolumes (CoW); overlayfs is blocked (host `/` is overlayfs) |
| `probe_warm_concurrent.py` | is the warm pool correct under concurrency? | 60 concurrent calls, 0 errors (after the `_pool_lock` + pinning hardening) |
| `probe_restore_bottleneck.py` | why is TreeEnv's wall-clock > N parallel containers? | restore **count** (warm-pool misses), not per-restore cost; collapses to parallel at M=N |
| `analyze_axt_traces.py` | what do real per-turn timings look like? | gen gap p50 2.2 s ≫ restore ≫ exec 0.12 s; turn duration ~memoryless |
| `sim_warmpool_replay.py` | is there exploitable access locality (one dataset)? | LRU ≈ random; clairvoyance ~2×s hit rate; policy is 2nd-order (generation-bound) |
| `sim_multi_dataset.py` | does the access pattern generalize across models/domains? | no universal pattern; best eviction policy is workload-specific (real SWE/web traces) |
| `probe_mem_cpu.py` | per-rollout memory/CPU footprint; is cross-rollout dedup tapped? | RSS ≈ working set, idle CPU ~0% (RAM binds); clones share 0 pages out of the box — biggest untapped lever |
| `probe_shell_cr.py` | can we C/R a live shell (general / Terminal-Bench-style env)? | yes — cwd + env vars + PID + files all survive dump→restore, no mechanism change |

To run one (needs the controller deps + patched CRIU + bundle, as your user):
`python .legacy/experiments/<script>.py` — most relaunch the controller themselves.
