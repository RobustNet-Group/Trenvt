# TreeEnv

> **Turn-level temporal multiplexing of sandbox state for agentic RL training.**
> Checkpoint/restore an environment between turns so **M physical workers serve
> N ≫ M rollouts** — branching every trajectory from one shared base snapshot.

In RL post-training an LLM samples many trajectories per task. Their *generation*
runs in parallel on the GPU, but their *tool calls* land at different times and
the sandbox sits idle (seconds) in between. TreeEnv exploits that: instead of N
always-live containers, it keeps a small warm pool live and **CRIU-restores the
right env into place for each tool call**, multiplexing one base image across
all branches. The filesystem is isolated per branch with btrfs (copy-on-write);
the process+memory state is checkpointed with CRIU.

- **Efficient** — per-switch CRIU restore in ~100 ms; per-turn tool call in single-digit ms.
- **Lightweight** — one root-owned controller (RSS ≈ 2 MB); in-process socket I/O, no per-op `sudo`.
- **The trade** — TreeEnv buys **memory**: it serves N rollouts in `M·R` resident bytes instead of `N·R`. See [Findings](#what-we-learned).

---

## Contents

[How it works](#how-it-works) · [Install](#install) · [Quick start](#quick-start-cli) ·
[Gyms & recipes](#gyms--recipes) · [What we learned](#what-we-learned) ·
[Layout](#layout) · [Beyond the CLI](#beyond-the-cli) · [Design docs](#design-docs)

---

## How it works

N rollouts of one task generate in parallel; their tool calls are time-staggered.
TreeEnv routes each tool call to a live env — a **warm-pool hit** (resident,
~0 ms) or a **CRIU restore** from the branch's last snapshot (~RSS-bound). The
restore is paid *between* turns and hides inside the multi-second generation gap,
so the tool call itself is never slowed.

### Architecture

```mermaid
flowchart TB
    subgraph T["RL trainer — N rollouts on M workers"]
        A["SkyRL / gym adapter"]
    end
    A -->|"HTTP: /v1/step · /v1/pool_step · MCP tools/call"| API

    subgraph C["treeenv controller — one root-owned process"]
        API["api.py — REST + MCP"]
        CTRL["controller.py — lifecycle · warm pool · switch"]
        MECH["mechanism.py — runc + CRIU"]
        FSP["fspool.py — btrfs subvolumes (CoW)"]
        DB[("store.py — SQLite WAL")]
        API --> CTRL
        CTRL --> MECH
        CTRL --> FSP
        CTRL --> DB
    end

    MECH -->|"dump / restore"| E
    FSP -->|"per-branch rootfs"| E
    subgraph E["env-instance — runc container"]
        S["sentinel (PID 1)<br/>/tmp/repl.sock JSON · /tmp/attach.sock PTY"]
        W["persistent shell / python REPL"]
        S --> W
    end
    E -.->|"CRIU images + btrfs snapshot"| SN[("snapshot tree<br/>base → branches")]
```

### A branch switch (one tool call for a non-resident rollout)

```mermaid
sequenceDiagram
    participant Tr as Trainer
    participant Ct as Controller
    participant FS as FsPool (btrfs)
    participant Cr as CRIU/runc
    Note over Tr: rollout A just generated turn t; its tool call is ready
    Tr->>Ct: POST /v1/pool_step (rollout=A, tool=…)
    alt A resident in warm pool
        Ct-->>Tr: warm hit — run tool (~0 ms activate)
    else A on disk
        par overlap
            Ct->>FS: provision A's branch rootfs (CoW clone)
        and
            Ct->>Cr: restore A from its last snapshot (~RSS-bound)
        end
        Cr-->>Ct: A live
        Ct-->>Tr: run tool call (exec)
    end
    Note over Ct,Cr: dump of the evicted env is deferred → off the hot path
```

---

## Install

One-click (Python / pip):

```bash
./install.sh                      # creates a venv, installs the `treeenv` package + CLIs
```

This gives you two console commands: **`treeenv`** (the CLI) and
**`treeenv-controller`** (`== python -m treeenv.main`). Then the two root-only,
one-time prerequisites:

```bash
bash criu-patches/apply.sh        # patched CRIU 4.0 (--trust-parent); see criu-patches/README.md
bash scripts/setup_bundle.sh      # the OCI bundle: busybox + Python 3.12 + sentinel + example env
bash scripts/run_controller.sh    # start the controller (root, 127.0.0.1:8000)
```

(Manual install: `pip install -e .` — package, deps, and entry points are in `pyproject.toml`.)

---

## Quick start (CLI)

`treeenv` (a.k.a. `scripts/treeenv`) is the intuitive entry point:

```bash
treeenv new                                   # create a fresh env from the default bundle
# env-71d205e27c0f   /var/lib/treeenv/sockets/env-71d205e27c0f.sock

treeenv exec env-71d205e27c0f 'echo hi'       # hi
treeenv py   env-71d205e27c0f 'x = 41; print(x + 1)'   # 42

treeenv snap env-71d205e27c0f                 # snapshot mid-state  -> snap-aa39c0e6d0a8
treeenv restore snap-aa39c0e6d0a8             # restore (prints the new env's socket)

treeenv attach env-26aa9f117a29               # interactive PTY shell (Ctrl-] to detach)
# treeenv:/# echo x is still $x  ->  x is still 42

treeenv switch env-26aa9f117a29 snap-aa39c0e6d0a8   # dump current + restore another, in parallel
treeenv ls                                    # one line per env-instance (LIVE marker)
treeenv tree                                  # snapshot tree with live-leaf markers
```

---

## Gyms & recipes

TreeEnv is gym-agnostic: the engine (CRIU + btrfs) is unchanged; each gym is a
small adapter + eval. Every recipe is **one command** and **offline** — the eval
relaunches the controller itself. Reproduce them all with
`bash scripts/recipes/run_all.sh`; captured output is in [`doc/results.md`](doc/results.md).

| recipe | gym shape | reproduced result |
|---|---|---|
| `recipes/benchmark_aenv.sh` | shell + in-memory python (**benchmark of record**) | shell **3.89×** / python **2.86×** faster, ~4× less disk, all verifications PASS |
| `recipes/gym_searchr1.sh` | retrieval/QA (`<search>`/`<answer>`); BM25 index built once, branched | **2.87×** (14.9 s → 5.2 s), EM 1.00, 6/6 |
| `recipes/gym_swe.sh` | coding (`edit_file` + `run_tests`), execution reward + FS isolation | **3.08×** (8.5 s → 2.8 s), 6/6, edits isolated per branch |
| `recipes/gym_sql.sh` | text2sql (`<sql>`); in-memory SQLite survives CRIU | **2.73×** (8.0 s → 2.9 s), result-set match, 6/6 |
| `recipes/gym_data_agent.sh` | GB-class data agent (per-turn breakdown) | tool-call `exec` identical warm vs cold (≈144 ms) — TreeEnv never touches the tool path |
| `recipes/compare_parallel.sh` | TreeEnv vs N live containers | peak RAM **4.0× less** (8×R parallel vs 2×R TreeEnv) |
| `recipes/warmpool_throughput.sh` | warm-hit rate vs slots M and schedule locality | hits climb with M; round-robin thrashes when M < working set |

```bash
bash scripts/recipes/00_setup.sh         # verify prereqs
bash scripts/recipes/gym_searchr1.sh     # then any gym (extra args pass through)
```

---

## What we learned

Organized by topic in [`doc/findings.md`](doc/findings.md) (the chronological
dev log is `doc/smoke_progress.md`):

- **Restore is RSS-bound, not depth- or delta-bound** — switch cost is constant in chain depth; only page *writes* dirty the incremental delta.
- **The honest baseline is N live containers** — TreeEnv trades wall-clock for **memory** (`M·R` vs `N·R`); its value needs GB-class per-rollout RSS.
- **Tool-call latency is untouched** — `exec` is identical warm vs cold; the switch is an inter-turn cost that hides in the generation gap.
- **Access patterns are workload-specific** (measured on real SWE/web agent traces) — recency/LRU is no better than random, eviction policy is 2nd-order, prefetch is unpredictable. The regime is generation-bound.
- **RAM binds, not CPU** — idle per-rollout CPU ≈ 0%; cross-rollout page dedup (clones share one base) is the biggest untapped lever.
- **A general OS environment works** — a live shell's cwd, env vars, PID and file writes all survive checkpoint/restore (Terminal-Bench-shaped gym is a backend + rootfs away).

---

## Layout

```
controller/treeenv/
  mechanism.py       # runc + CRIU shell-outs (single root-only path)
  controller.py      # env lifecycle · warm pool · parallel /v1/switch
  fspool.py          # per-branch btrfs-subvolume rootfs (CoW)
  api.py             # REST + AEnv MCP + /v1/step + /v1/pool_step + /v1/restore
  cli.py             # the `treeenv` CLI         skyrl_adapter.py  # SkyRL drop-in
  store.py           # SQLite metadata (WAL)     main.py           # uvicorn entry
controller/tests/
  eval_aenv_multi.py                              # benchmark of record
  eval_{searchr1,swe,sql,per_turn}.py            # the gyms
  eval_{warmpool,parallel_vs_treeenv}.py         # warm-pool / memory comparison
  test_*.py                                       # unit / integration
bundle/        sentinel.py (PID 1) · env/main.py (example env) · config.json (OCI)
scripts/       treeenv · setup_bundle.sh · run_controller.sh · recipes/
doc/           proposal · prelim_impl · controller_plan · findings · results · smoke_progress
criu-patches/  0001-trust-parent.patch
.legacy/       superseded files + experiments/ (archived investigation scripts)
```

---

## Beyond the CLI

- **REST/MCP API** at `http://127.0.0.1:8000` (`controller/treeenv/api.py`). The
  RL hot-path verbs: **`POST /v1/step`** (activate a trace — switch or branch —
  and run its pending tool, dump deferred) and **`POST /v1/pool_step`** (the same
  through the warm pool). These are the group-sampling primitive: parallel
  generation, time-staggered tool calls multiplexed onto one base image.
- **SkyRL adapter** — `controller/treeenv/skyrl_adapter.py` is a `BaseTextEnv`
  drop-in for a SkyRL training loop. Any `gym.Env`-style adapter is a ~50-line shim.

## Design docs

`doc/proposal.md` (motivation) · `doc/prelim_impl.md` (mechanism spec) ·
`doc/controller_plan.md` (controller architecture) · `doc/findings.md` (what we
learned) · `doc/results.md` (reproduced recipe output) · `doc/smoke_progress.md`
(chronological engineering log).
