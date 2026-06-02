# TreeEnv

Turn-level temporal multiplexing of sandbox state for agentic RL training —
checkpoint/restore the env between turns so M workers can serve N >> M
trajectories.

Design: `doc/proposal.md` (motivation), `doc/prelim_impl.md` (mechanism spec),
`doc/controller_plan.md` (controller architecture). Engineering log:
`doc/smoke_progress.md`.

## Quick start

```bash
# 1. (one-time) build patched CRIU 4.0
bash criu-patches/apply.sh        # or follow criu-patches/README.md by hand

# 2. (one-time) build the OCI bundle: busybox + Python 3.12 + sentinel + example env
bash scripts/setup_bundle.sh

# 3. start the controller (root-owned, listens on 127.0.0.1:8000)
bash scripts/run_controller.sh
```

## The CLI

`scripts/treeenv` is the simple, intuitive entry point:

```bash
# create a fresh env from the default bundle
$ scripts/treeenv new
env-71d205e27c0f    /var/lib/treeenv/sockets/env-71d205e27c0f.sock

# poke at it
$ scripts/treeenv exec env-71d205e27c0f 'echo hi'
hi
$ scripts/treeenv py env-71d205e27c0f 'x = 41; print(x + 1)'
42

# snapshot mid-state
$ scripts/treeenv snap env-71d205e27c0f
snap-aa39c0e6d0a8

# restore from any snapshot — prints the attach socket path directly
$ scripts/treeenv restore snap-aa39c0e6d0a8
env-26aa9f117a29    /var/lib/treeenv/sockets/env-26aa9f117a29.sock

# attach an interactive PTY shell (Ctrl-] to detach)
$ scripts/treeenv attach env-26aa9f117a29
treeenv:/# echo x is still $x
x is still 42

# atomic switch — dump current state and restore another snapshot in parallel
$ scripts/treeenv switch env-26aa9f117a29 snap-aa39c0e6d0a8

# inspect
$ scripts/treeenv ls     # one line per env-instance (LIVE marker)
$ scripts/treeenv tree   # snapshot tree with live-leaf markers + KB
```

Other modes of access are still available:

- The REST/MCP API at `http://127.0.0.1:8000` — see
  `controller/treeenv/api.py`. For RL rollouts the hot-path verb is
  **`POST /v1/step`**: one call activates a trace (switch-or-branch) and
  runs its pending tool, leaving it live with the dump deferred — the
  group-sampling primitive (parallel generation, time-staggered tool
  calls multiplexed onto one base image). See `doc/smoke_progress.md` M19.
- The SkyRL `BaseTextEnv` adapter at `controller/treeenv/skyrl_adapter.py`
  for use as a drop-in env in a SkyRL training loop.

## Headline result

`controller/tests/eval_aenv_multi.py` — cold-start whole-process c/r vs
TreeEnv's incremental c/r on two AEnv-style tasks, with random
branch-switching mid-trajectory and end-to-end state verification:

| task | cold_start | treeenv | speedup | disk cold | disk te | disk ratio |
|------|-----------:|--------:|--------:|----------:|--------:|-----------:|
| shell (mini-terminal)    | 14.38 s | **3.26 s** | **4.41×** | 115 MB | 27 MB | **4.29×** |
| python (in-memory state) | 14.62 s | **4.52 s** | **3.23×** | 269 MB | 57 MB | **4.76×** |

(K=8 samples × T=4 turns; 32 verifications per task, all PASS.)

See `doc/smoke_progress.md` for the per-milestone log and the three
optimizations that produced this: setup amortization, parallel
`/v1/switch`, and leader mode + deferred post-restore dump.

## Gyms

TreeEnv is gym-agnostic: the engine (CRIU + btrfs) is unchanged; each gym is a
small adapter + eval. Recipes are one command each and offline — see
`scripts/recipes/README.md`.

| gym | shape | log |
|-----|-------|-----|
| AEnv multi (benchmark of record) | shell + in-memory python | headline above |
| Search-R1 | retrieval/QA (`<search>`/`<answer>`); a BM25 index built once, branched per rollout | M23 (~3.62×) |
| SWE / coding | `edit_file` + `run_tests`, execution reward, per-branch FS isolation | M26 (~4.60×) |
| text2sql | `<sql>`; in-memory SQLite (a C-extension heap) survives CRIU, frozenset-scored | M27 (~2.44×) |
| GB-class data agent | per-turn breakdown — tool-call `exec` is invariant warm vs cold | M30 |

```bash
bash scripts/recipes/00_setup.sh        # one-time: patched CRIU + bundle
bash scripts/recipes/gym_searchr1.sh    # then any gym, one command (args pass through)
```

## Warm pool & where the value actually is

The warm pool (`POST /v1/pool_step`, `TREEENV_WARM_SLOTS=M`) keeps up to M
rollouts resident so a hit skips the RSS-bound restore. What's worth optimizing,
measured against real agent traces and an N-parallel baseline:

- **vs N live containers** (M29): TreeEnv trades wall-clock for **memory** —
  M·R resident vs N·R; its value needs GB-class per-rollout RSS.
- **the wall-clock gap** (M31) is restore *count*, not per-restore cost; misses
  hide inside the multi-second generation gap (M30).
- **access pattern** (M32/M33), replayed from real SWE/web agent trajectories:
  recency/LRU is no better than random, the best eviction policy is workload-
  specific, and policy is 2nd-order because the regime is generation-bound.
- **memory & CPU** (M34): per-rollout CPU is ~0 between turns (RAM binds, not
  CPU); cross-rollout page dedup — clones share one base — is the biggest
  untapped lever.

## General environment (Terminal-Bench shape)

The CRIU(process+memory) + btrfs(filesystem) pair checkpoints a *general* OS
environment, including a **live shell**: a persistent `/bin/sh` keeps its cwd,
exported env vars, and the same PID across dump → destroy → restore, and file
writes persist via the branch (M35, `controller/tests/probe_shell_cr.py`). A
Terminal-Bench-style gym is then just a persistent pipe-shell backend + a fuller
base rootfs.

## Layout

```
controller/
  treeenv/
    mechanism.py       # runc + CRIU shell-outs (single root-only path)
    store.py           # SQLite metadata DB (WAL + persistent connection)
    controller.py      # env-instance lifecycle, /v1/switch (parallel)
    api.py             # REST + AEnv MCP + /v1/restore
    cli.py             # the `treeenv` CLI (up/new/restore/attach/...)
    skyrl_adapter.py   # SkyRL BaseTextEnv drop-in
    main.py            # uvicorn entry
  tests/
    eval_aenv_multi.py        # benchmark of record (shell + python)
    eval_searchr1.py / eval_swe.py / eval_sql.py / eval_per_turn.py  # the gyms
    eval_warmpool.py / eval_parallel_vs_treeenv.py                   # warm-pool / memory comparison
    sim_multi_dataset.py / sim_warmpool_replay.py / analyze_axt_traces.py  # real-trace access-pattern study
    probe_*.py                # restore-bottleneck, mem/cpu, shell-c/r, ...
    test_*.py                 # unit/integration (skyrl adapter, fspool, fs isolation, ...)
bundle/
  sentinel.py          # PID 1 of every env-instance:
                       #   /tmp/repl.sock  — JSON REPL (AEnv tools)
                       #   /tmp/attach.sock — PTY proxy (lazy `bash -i`)
  env/main.py          # example mini-terminal env (@register_tool)
  config.json          # OCI runtime config
scripts/
  treeenv              # the CLI (just a shim over `python -m treeenv.cli`)
  setup_bundle.sh
  run_controller.sh
  recipes/             # one runnable script per gym + analysis (see recipes/README.md)
criu-patches/
  0001-trust-parent.patch
doc/
  proposal.md / prelim_impl.md / controller_plan.md / smoke_progress.md
.legacy/                # superseded files kept for archaeology
```
