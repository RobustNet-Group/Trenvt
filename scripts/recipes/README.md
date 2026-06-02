# TreeEnv recipes

One runnable script per gym task. Each is **one command** — the eval relaunches
the root-owned controller itself (every eval has `reset_controller()`), so you
don't start the controller first. All gyms are **offline** (no pip / no network).

```bash
bash scripts/recipes/00_setup.sh          # one-time: patched CRIU + OCI bundle
bash scripts/recipes/<recipe>.sh [args]   # run a gym; extra args pass through
```

Run as your normal user; the eval `sudo`s to launch the controller (CRIU/runc
need root). Override the venv with `TREEENV_VENV=/path` (default `/home/ubuntu/.venv`).

## Gym tasks

| recipe | gym shape | what it demonstrates | log |
|---|---|---|---|
| `benchmark_aenv.sh` | shell + in-memory python | benchmark of record: cold-start vs incremental c/r, random branch-switching, state verified | headline |
| `gym_searchr1.sh` | retrieval / QA (`<search>`/`<answer>`) | amortize a built BM25 index across rollouts vs rebuild-per-episode | M23 |
| `gym_swe.sh` | coding (edit_file + run_tests) | execution reward + per-branch **btrfs FS isolation** (concurrent edits don't collide) | M26 |
| `gym_sql.sh` | text2sql (`<sql>`) | in-memory SQLite (a C-extension heap) rebuilt then **survives CRIU**, frozenset-scored | M27 |
| `gym_data_agent.sh` | GB-class data agent | **per-turn breakdown**: tool-call `exec` is invariant warm vs cold — TreeEnv never touches the tool path | M30 |

## Analysis (not gyms — the "is it actually worth it?" tools)

| recipe / tool | question |
|---|---|
| `compare_parallel.sh` | TreeEnv vs N live containers — the honest memory trade (M·R vs N·R), M29 |
| `warmpool_throughput.sh` | warm-hit rate vs slots M and schedule locality, M28 |
| `controller/tests/probe_restore_bottleneck.py` | why TreeEnv's wall > parallel: restore *count*, not cost (M31) |
| `controller/tests/sim_multi_dataset.py` | real agent-trace access patterns; eviction policy is workload-specific (M32/M33) — *needs HF network* |
| `controller/tests/probe_mem_cpu.py` | per-rollout RSS/CPU; cross-rollout dedup is untapped (M34) |
| `controller/tests/probe_shell_cr.py` | C/R a live shell — general / Terminal-Bench-shaped environment (M35) |

See `doc/smoke_progress.md` for the per-milestone measurements behind each.
