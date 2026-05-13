# TreeEnv

Turn-level temporal multiplexing of sandbox state for agentic RL training —
checkpoint/restore the env between turns so M workers can serve N >> M
trajectories.

Design: `doc/proposal.md` (motivation), `doc/prelim_impl.md` (mechanism spec),
`doc/controller_plan.md` (controller architecture). Engineering log:
`doc/smoke_progress.md`.

## Quick start

```bash
# 1. (one-time) build a patched CRIU 4.0 (~3 min on the dev container)
bash criu-patches/apply.sh         # or follow criu-patches/README.md by hand

# 2. (one-time) build the OCI bundle: busybox + Python 3.12 + sentinel + example env
bash scripts/setup_bundle.sh

# 3. start the controller (root-owned, listens on 127.0.0.1:8000)
bash scripts/run_controller.sh

# 4. run the headline benchmark — cold-start whole-process c/r vs TreeEnv
#    incremental c/r, on two AEnv-style example tasks, with random
#    branch-switching mid-trajectory and end-to-end state verification.
python controller/tests/eval_aenv_multi.py --k 16 --t 4
```

## Headline result

`eval_aenv_multi` at K=16, T=4 (32 verifications per task):

| task | cold_start | treeenv | speedup | disk cold | disk te | disk ratio |
|------|------------|---------|---------|-----------|---------|------------|
| shell (mini-terminal) | 31.49 s | **9.19 s** | **3.43×** | 214 MB | 56 MB | **3.82×** |
| python (in-memory state) | 29.97 s | **10.55 s** | **2.84×** | 526 MB | 85 MB | **6.21×** |

All 32 leaf snapshots verified end-to-end (process state + filesystem state
match what was alive at dump time). See `doc/smoke_progress.md` Milestone 14b
for the full per-cycle breakdown and the three optimizations that produced
this (setup amortization, parallel `/v1/switch`, leader mode + deferred
post-restore dump).

## Layout

```
controller/             # the FastAPI controller (Python)
  treeenv/
    mechanism.py        # runc + CRIU shell-outs
    store.py            # SQLite metadata DB
    controller.py       # env-instance lifecycle, /v1/switch
    api.py              # REST + AEnv-compatible MCP
    main.py             # uvicorn entry
  tests/
    eval_aenv_multi.py  # headline benchmark
    eval_full.py        # K×T cold-start vs treeenv
    eval_branching.py   # mid-batch branching regression test
    demo_*.py           # interactive demos
bundle/                 # source of truth for the in-container files
  sentinel.py           # PID 1 of every env-instance
  env/main.py           # example mini-terminal env (@register_tool)
  config.json           # OCI runtime config
scripts/
  setup_bundle.sh       # builds /var/lib/treeenv/bundles/test/
  run_controller.sh     # launches controller as root
  smoke_chain_and_tree.sh  # original CRIU/runc smoke
criu-patches/
  0001-trust-parent.patch  # 3-line patch against CRIU 4.0
doc/                    # design + engineering log
```
