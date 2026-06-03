# TreeEnv recipes

One runnable script per gym task. Each is **one command** — the eval relaunches
the root-owned controller itself (every eval has `reset_controller()`), so you
don't start the controller first. All gyms are **offline** (no pip / no network).

```bash
bash scripts/recipes/00_setup.sh          # one-time: patched CRIU + OCI bundle
bash scripts/recipes/<recipe>.sh [args]   # run a gym; extra args pass through
bash scripts/recipes/run_all.sh           # reproduce every recipe -> /tmp/treeenv_results/
```

Run as your normal user; the eval `sudo`s to launch the controller (CRIU/runc
need root). Override the venv with `TREEENV_VENV=/path` (default `$HOME/.venv`).
Captured results for all recipes live in [`doc/results.md`](../../doc/results.md).

## Gym tasks

| recipe | gym shape | what it demonstrates |
|---|---|---|
| `benchmark_aenv.sh` | shell + in-memory python | benchmark of record: cold-start vs incremental c/r, random branch-switching, state verified |
| `gym_searchr1.sh` | retrieval / QA (`<search>`/`<answer>`) | amortize a built BM25 index across rollouts vs rebuild-per-episode |
| `gym_swe.sh` | coding (edit_file + run_tests) | execution reward + per-branch **btrfs FS isolation** (concurrent edits don't collide) |
| `gym_sql.sh` | text2sql (`<sql>`) | in-memory SQLite (a C-extension heap) rebuilt then **survives CRIU**, result-set scored |
| `gym_data_agent.sh` | GB-class data agent | **per-turn breakdown**: tool-call `exec` is invariant warm vs cold — TreeEnv never touches the tool path |
| `gym_terminal_bench.sh` | **real Terminal-Bench-2 traces** (50 prompts × 5 samples = 250 rollouts) | end-to-end RL-batch simulation; **state-oracle PASS** across 1631 switches, switch hidden in the gen gap (needs network to build the dataset) |

## Comparison recipes (not gyms)

| recipe | question |
|---|---|
| `compare_parallel.sh` | TreeEnv vs N live containers — the honest memory trade (M·R vs N·R) |
| `warmpool_throughput.sh` | warm-hit rate and throughput vs slots M and schedule locality |

## Behind the design

The one-off investigation scripts that produced TreeEnv's findings (restore
latency, real-trace access patterns, memory/CPU, live-shell C/R) are archived in
[`.legacy/experiments/`](../../.legacy/experiments/) — each named by what it
answers. The conclusions are organized by topic in
[`doc/findings.md`](../../doc/findings.md); the chronological log is
`doc/smoke_progress.md`.
