# TreeEnv: Turn-Level Environment Multiplexing for Agentic RL Training

## 1. Motivation

### 1.1 The wasteful pattern in current agentic RL training

Agentic RL training samples large batches of trajectories from the same task state. A typical batch:

```
16 prompts × 32 samples × 5-10 turns = 2,560-5,120 turns to execute
```

Each turn does roughly the following on the env side:

```
turn lifecycle:
  1. LLM generates tool call           (5-30 seconds, GPU-bound)
  2. env executes shell command        (10ms - 5 seconds, CPU-bound)
  3. env returns observation
  4. LLM generates next tool call      (5-30 seconds, GPU-bound)
  5. ...
```

Step 2 is where the env is actually doing work. Steps 1, 3, 4 — wall-clock-wise the majority of every turn — the env container is **idle**.

The current standard approach is **one container per logical trajectory**: 512 containers running for the duration of a 32-sample × 16-prompt batch. Of these, at any given moment, perhaps 5% are actually executing a command. The other 95% are sitting waiting for their sample's next LLM response.

This is wasteful in two dimensions:

**1. Container count scales linearly with batch size.** Training scale is bottlenecked by how many containers a cluster can run concurrently, even though most are idle most of the time. For SWE-style tasks where each container has GB-scale dependencies loaded (pip packages, language servers, browser engines), this is a real hardware cost.

**2. Base state is replicated 32× per prompt.** All 32 samples of a single prompt start from the exact same environment: same OS, same repo checkout, same installed dependencies. Replicating this state per-container wastes RAM and disk on every worker VM.

### 1.2 What we want instead

A reasonable design would:

- Maintain **N logical trajectories** with their full per-turn state
- Run on **M physical containers** where M ≪ N
- When sample S's next LLM response arrives, restore S's last checkpoint on any free worker, execute the turn, checkpoint the new state, release the worker
- Share state across logical trajectories that have common ancestry (same base, same prompt, possibly same turn-prefix)

This is **turn-level temporal multiplexing of env state**. It is conceptually similar to how an OS kernel multiplexes CPU cores across many processes via context switching — except the "context" being switched is a full sandbox state.

### 1.3 Why this is structurally different from existing async RL frameworks

Existing async agentic RL frameworks (AReaL, RollArt, ROLL Flash, ProRL Agent, SeamlessFlow, AgentRL) all do async at the **trajectory level**: rollout dispatcher hands trajectories to env workers, training updates run independently. Crucially, each active trajectory still occupies a dedicated env worker for its entire lifetime — there is no env-level multiplexing.

The closest existing primitive is commercial sandbox `pause`/`resume` (e2b, Modal, Blaxel, Cloudflare). These platforms package CRIU or Firecracker snapshots into a pause/resume API. But **none of them is integrated with an RL trainer**, and **none of them exposes a tree-structured state model** for prefix-sharing across samples.

The systems-research overlap is **Crab** (HKUST, arXiv:2604.28138, Apr 2026), which adds eBPF-based "is this turn worth checkpointing" classification per-sandbox. Crab's focus is on per-sandbox sparsity ("75% of turns produce no recovery-relevant state"). Our focus is orthogonal: cross-sandbox sharing and turn-level scheduling. Crab and TreeEnv are composable, not competing.

### 1.4 What is and is not novel here

To be honest about contribution:

**Not novel**:
- The CRIU + container checkpoint mechanism (production for ~10 years).
- The pause/resume primitive on sandboxes (commodity feature in 2026).
- Incremental dump chains with `--prev-images-dir` (CRIU has this since 2014).
- btrfs snapshot trees and `btrfs send -p` (production filesystem feature).

**The contribution**:
- Treating env state as a **first-class tree of incremental nodes** owned by an RL orchestrator, not a per-container internal detail.
- A scheduler that **decouples physical container count from logical trajectory count**, using checkpoint/restore as the context-switch primitive.
- A **storage hierarchy** that exploits the structure of RL batches (same base across prompts, same prompt across samples, same prefix across turns of a sample) for prefix-sharing.
- An **empirical measurement** of the regime in which this multiplexing actually wins, as a function of env memory size, turn duration, and LLM generation latency.

This is a systems contribution, not an algorithm contribution. Target venue: EuroSys / ATC / OSDI.

## 2. Core Design

### 2.1 The two modes

Different agentic tasks have different state semantics:

**Mode 1 (filesystem-only)**. Each turn is a fresh `exec`: the agent runs a shell command (pytest, pip install, git, make, cargo build), which starts, does its job, and exits. No process state persists across turns. The only state to checkpoint is the filesystem delta. Examples: SWE-bench coding tasks, most build/test workflows.

**Mode 2 (full container)**. The agent operates a long-running process across turns: a browser (Playwright/Puppeteer), an interactive REPL (IPython, psql), a dev server (npm run dev), a tmux session. The process holds in-memory state — DOM, REPL variables, open sockets — that must survive across turns. Filesystem alone is insufficient; we need to checkpoint the entire container.

A task declares its mode upfront. Mode 1 is dramatically cheaper to checkpoint/restore (filesystem-only, no memory dump). Mode 2 is required for stateful workloads but pays a higher per-turn cost.

### 2.2 The tree as the central data structure

Both modes use the same logical model: env state is a **tree of incremental nodes**.

```
                           BASE OCI image
                                │
                          [root checkpoint]
                          /     |     \
                    sample_1  sample_2 ... sample_32     ← branches per sample
                       │         │
                    turn_1    turn_1                      ← per-turn nodes
                       │         │
                    turn_2    turn_2
                       │
                    turn_3
```

Each node is identified by a UUID and carries metadata:

```python
@dataclass
class TreeNode:
    node_id: UUID
    parent_id: Optional[UUID]        # None for root
    prompt_id: str
    sample_id: str | None             # None for prompt-level shared nodes
    turn_index: int
    base_image_digest: str           # OCI image identity for VM compatibility

    # Storage references
    criu_image_path: str | None      # None for Mode 1 (filesystem-only)
    fs_subvol_path: str              # btrfs subvolume identifier
    shell_context_path: str | None   # JSON file with cwd, env vars (Mode 1 only)

    # Bookkeeping
    cumulative_dirty_bytes: int      # for compaction triggers
    child_count: int                 # constrains --auto-dedup safety
    storage_tier: str                # 'hot' | 'cold'
    created_at: datetime
    last_accessed_at: datetime
```

Critically, the tree is **shared across prompts** at the base layer: all 16 prompts of a batch start from the same base OCI image, which lives at the tree's root.

### 2.3 The lifecycle of a single turn

When sample S's LLM response arrives carrying a tool call:

```
orchestrator receives (sample_id=S, parent_node_id=N, command=C)
  │
  ├─ scheduler picks worker VM W that has S's base image cached
  │
  ├─ W: ensure parent node N's state is materialized locally
  │     - for Mode 1: btrfs subvolume snapshot from parent's subvol
  │     - for Mode 2: also fetch CRIU image dir chain (walk to root via parent symlinks)
  │
  ├─ W: restore container
  │     - Mode 1: just mount btrfs subvol, run fresh container
  │     - Mode 2: criu restore --lazy-pages, container resumes in ~100ms
  │
  ├─ W: execute command C
  │     - Mode 1: docker-style: run command, capture stdout/stderr/exit, container exits
  │     - Mode 2: runc exec into the running container, capture output
  │
  ├─ W: checkpoint new state as node N'
  │     - Mode 1: btrfs subvolume snapshot -r of the post-exec subvol; update shell context JSON
  │     - Mode 2: runc pause + criu dump --prev-images-dir <N's path> + btrfs snapshot
  │
  ├─ W: push N' to shared storage (async)
  │
  └─ orchestrator: register N' in metadata DB, S's checkpoint pointer now → N'
```

The worker VM is now free to handle the next turn from any sample. The total time W was occupied is approximately:

```
restore_latency + command_execution_time + checkpoint_latency
```

For Mode 1 with btrfs, restore and checkpoint are O(metadata) — single-digit milliseconds. For Mode 2 with CRIU + lazy-pages and base in tmpfs, restore is ~100ms and checkpoint scales with dirty pages (typically tens of ms for small deltas, hundreds of ms for larger).

In both cases, the per-turn worker occupation is **much shorter than the LLM generation that produced the tool call**, which is the basis for the multiplexing win.

### 2.4 Cross-VM migration

A sample is **not** pinned to a worker VM. Two reasons we need cross-VM migration:

1. **Load balancing**: when sample S's next turn arrives, the VM that ran S's last turn may be busy with other samples. The orchestrator dispatches S to whichever VM is free.
2. **Failure recovery**: if a VM dies, samples that were last checkpointed on it must be restorable elsewhere.

Migration is straightforward because:
- The **base image** is identical on every worker VM (we pre-distribute it).
- The **per-sample delta** is small (KB-MB scale for typical turns).
- The **incremental chain** is content-addressable by node UUID; any VM can fetch the chain it needs from shared storage.

Concrete migration cost for a typical Mode 2 turn:
- CRIU image delta: 5-50 MB (just the dirtied pages since parent)
- btrfs subvolume delta via `btrfs send -p`: 1-20 MB (filesystem changes)
- Total: 50-100 MB transferred, sub-second on 10 Gbps network

This makes "where does this sample run next turn" a true scheduling decision, not a constraint.

### 2.5 Storage hierarchy: hot tier and cold archive

The tree grows unboundedly during a training run. We don't keep everything in hot storage forever.

**Hot tier** (local NVMe + tmpfs across worker VMs, shared via NFS/object store):
- Base image checkpoints (every prompt's root)
- All active samples' current leaf
- Recent ancestors needed for chain restore

**Cold tier** (object store, content-addressed):
- Frozen long chains that are no longer actively extended
- Historical states that might be needed for rollback or post-hoc analysis

When a chain on the hot tier gets too deep (configurable threshold, default: 200 MB cumulative dirty pages from the nearest materialized ancestor), a **compaction** is triggered:

```
Before: root → A → B → C (extending actively, want C')
After:  root → C'                          ← new materialized full snapshot
        root → A → B → C → [cold archive]  ← old chain frozen for rollback
```

C' is a full CRIU dump (no `--prev-images-dir`), produced by restoring C and immediately re-dumping. After compaction, A's `--auto-dedup` constraint is preserved (A now has fewer hot children).

The cold chain is preserved for **rollback only**. If a future turn wants to revisit state A or B, the cold chain is fetched. Crucially, we do **not** require that a future E continuing from C' be byte-identical to one continuing from the old C — they're semantically equivalent rollback paths, not physically interchangeable.

This is the key invariant clarification from our design discussion: **cold chain serves rollback, hot chain serves extension. They diverge after compaction and that's fine.**

GC of the cold tier happens once the corresponding RL training step's reward has been recorded and the gradient applied. Until then, cold chains are preserved in case the trainer wants to rollback for debugging or counterfactual analysis.

### 2.6 The base sharing structure

The most aggressive prefix sharing in TreeEnv: **the OCI base image is one physical artifact, used by every prompt in the batch**.

Standard SWE-style sandboxes share 90%+ of their content: Ubuntu base, Python interpreter, common pip packages, build toolchain. Only the per-task layer (a specific repo checkout, task-specific dependencies) differs.

In TreeEnv's tree, this manifests as:

```
                  shared OCI base image
                        │
                  shared root checkpoint        ← pre-task initialization
                  /          |          \
           task_1_setup  task_2_setup  task_3_setup    ← per-task overlay
              │              │              │
          16 sample        16 sample       ...         ← per-sample branches
          subtrees         subtrees
```

The base layer is captured **once** and lives on every worker VM's tmpfs (~2GB). Every sample restore walks back through its task layer to this base, where most pages come from RAM-resident tmpfs.

This is the structural reason TreeEnv saves both compute (turn-level multiplexing) and memory (cross-sample base sharing). The two wins are independent and additive.

## 3. Mechanism Layer

### 3.1 Why the mechanism stack matters

The proposal's contribution is the **scheduling and storage layer above commodity mechanisms**, not the mechanisms themselves. But we need to pick mechanisms that don't impose architectural constraints.

### 3.2 Mode 1: btrfs + OCI

Mode 1 has no in-memory state to capture. The mechanism stack:

- **OCI image**: standard, distributed via registry, identical on all workers
- **btrfs subvolume per node**: O(metadata) snapshots, `btrfs send -p` for cross-VM migration
- **Container runtime**: `runc` or `crun`, no checkpoint/restore needed
- **Shell context** (cwd, env vars): JSON file alongside subvolume, harness restores at turn start

Per-turn cost is dominated by the actual command execution. Restore + checkpoint overhead is ~50ms total. No CRIU, no lazy-pages, no memory chain.

Limitations: agent cannot run background processes that need to persist across turns. The harness explicitly kills child processes at turn end. Tasks requiring persistent processes fall back to Mode 2.

### 3.3 Mode 2: runc + CRIU + tmpfs + lazy-pages

Mode 2 needs to capture full process state. The mechanism stack:

- **runc** (not Podman, not Docker): direct OCI runtime. We bypass `runc checkpoint` and call CRIU directly to get unrestricted access to incremental chain features.
- **CRIU with `--prev-images-dir`**: arbitrary-depth incremental chains. Each node's `pages.img` contains only pages dirtied since its parent.
- **tmpfs warm cache**: base CRIU image dir is copied to `/mnt/treeenv-warm/` on every worker VM at boot. Base pages are served from RAM with zero disk I/O.
- **`--lazy-pages` restore**: process resumes in ~100ms regardless of base memory size. Pages are demand-loaded via userfaultfd as the process accesses them.
- **btrfs subvolume**: filesystem state, parallel to CRIU image dir per node.

### 3.4 Specifically rejected alternatives

We considered and discarded:

**Podman**: only supports 2-layer incremental (`--pre-checkpoint` + `--with-previous`). Insufficient for deep chains. Known bug #26159 in `--with-previous + --export`.

**Docker checkpoint**: experimental for 8+ years, never graduated. Requires `--security-opt seccomp=unconfined --network=host` and various capability grants. Documentation example output literally shows error messages.

**gVisor (runsc) checkpoint**: only full snapshots, no incremental. Network I/O heavy workloads see 50-95% performance degradation.

**Firecracker microVM diff snapshots**: incremental still in "developer preview" status as of May 2026 (per AWS Firecracker changelog). Linear-only — would require building our own tree-aware orchestration on top.

**Catalyzer sfork (gVisor) / CodeSandbox UFFD-fork (Firecracker)**: real "warm base + fork" semantics, fastest possible. But require substantial infrastructure work (months of engineering) and constrain us to specific sandboxes. Deferred as a future optimization.

The recommendation is "**runc + CRIU + tmpfs + lazy-pages**" — it's the only combination that gives:
- Multi-level incremental chains
- Cross-VM portable artifacts
- No isolation overhead beyond standard namespaces
- All-mature-tech, no research-grade dependencies

### 3.5 The `--auto-dedup` invariant

CRIU's `--auto-dedup` punches holes in parent's `pages.img` for pages the child has a newer version of. Storage benefit is real, but it has a subtle correctness constraint:

> `--auto-dedup` is only safe when the parent has exactly one child. If parent has multiple children (siblings), deduping based on one child would corrupt restore for the other siblings.

The orchestrator tracks each node's `child_count` in the metadata DB and only permits `--auto-dedup` on dumps where parent's `child_count == 1` at the time of dump (i.e., this is the parent's only child so far). Siblings created after the first child must be dumped without `--auto-dedup`.

This is enforced as a hard invariant at the worker agent layer, not a heuristic.

### 3.6 Sibling branching: a controlled extension

When two samples both branch from a common ancestor A (the typical batch structure: all 32 samples of prompt P branch from P's task setup node), CRIU restore correctly handles this as long as:

1. A itself is a **full dump** (no `--prev-images-dir`), or its chain is preserved.
2. None of A's downstream dumps use `--auto-dedup` (per 3.5).

Restoring sample 1 walks the chain A → root. Restoring sample 2 also walks A → root, using the same physical `pages.img` files. The two restored processes are entirely independent in memory, sharing nothing — but the on-disk artifact A is read by both, which is fine.

Storage-side: A is one physical artifact serving N samples. Memory-side: each restored process has its own pages (no sharing across processes — that's CodeSandbox UFFD territory, which we explicitly defer).

## 4. Scheduling

### 4.1 What the scheduler does

The orchestrator's scheduling job has two responsibilities:

1. **Worker selection**: given a turn request `(sample_id, parent_node_id, command)`, pick a worker VM to execute it on.
2. **Cache awareness**: prefer VMs that already have the parent's chain materialized locally, to avoid migration cost.

The orchestrator is **not** responsible for predicting LLM generation latency or pre-fetching upcoming turns. That's a v2 optimization.

### 4.2 Initial policy

For the first prototype:

```python
def select_worker(turn_request) -> WorkerVM:
    parent_node = turn_request.parent_node_id

    # First preference: worker that just ran this sample's previous turn
    # (parent's chain is already local, no fetch needed)
    if recent_worker := find_recent_worker(parent_node, max_age=300s):
        if recent_worker.idle:
            return recent_worker

    # Second preference: any worker with the base image cached
    candidates = [w for w in workers
                  if w.has_base(parent_node.base_image_digest)
                  and w.idle]
    if candidates:
        return least_loaded(candidates)

    # Fallback: any idle worker (will need to fetch from shared storage)
    return any_idle_worker()
```

This naive policy already captures the two main wins: avoid migration when possible, and respect base-image affinity. More sophisticated policies (predictive pre-fetching, fairness across prompts, LLM-latency-aware dispatch) are deferred until we have measurements to justify them.

### 4.3 Capacity sizing

The interesting empirical question: how many worker VMs do we need for a batch of N samples?

Back-of-envelope, with:
- Average turn execution time: 1s
- Average LLM generation between turns: 30s
- Restore + checkpoint overhead: 0.5s
- Per-turn worker occupation: 1.5s

Each worker can handle ~20 turns per 30s window (1.5s × 20 = 30s). For 512 logical samples that each emit one turn every 30s (steady state), we need 512 / 20 ≈ **25 workers**.

Compared to 512 always-on containers, that's a **20× reduction**. The actual ratio depends heavily on the LLM-to-exec time ratio; reasoning models with longer generation times push the ratio higher.

The empirical study is the core experimental contribution: characterize this ratio across (workload, LLM model, memory size) configurations.

## 5. Concrete Components to Build

### 5.1 Orchestrator

A stateless Python service with:

- SQLite metadata DB tracking the tree
- gRPC server accepting `execute_turn(sample_id, parent_node_id, command)` from the trainer
- gRPC client to worker VMs
- Scheduling policy as described in §4
- Compaction trigger logic (chain depth threshold)
- GC coordinator (deletes evicted nodes from shared storage and from worker local caches)

Stateless except for the DB; the orchestrator can be restarted without losing the tree.

### 5.2 Worker agent

A privileged Python service on each worker VM with:

- gRPC server accepting turn execution requests from orchestrator
- The per-turn pipeline described in our prior implementation spec (restore → exec → checkpoint → push)
- Local cache management for base bundles and recent chains
- Heartbeat to orchestrator

The bulk of the implementation work lives here. The worker agent is where the actual mechanism layer (runc, CRIU, btrfs) is invoked.

### 5.3 Shared storage layer

For the first prototype: an NFS share. Each node lives at `nodes/<uuid>/` with subdirectories for the CRIU image dir, the btrfs send stream, and metadata JSON.

For production scale: switch to an object store (S3-compatible) with content-addressed paths, since the tree is mostly immutable once written.

### 5.4 Compaction worker

A separate process (or scheduled job) that:

- Polls the metadata DB for chains exceeding depth threshold
- For each chain: restore the leaf on any available worker, immediately re-dump as a full snapshot (no `--prev-images-dir`)
- Update metadata to mark the old chain as cold and the new full snapshot as the new hot leaf
- Move the old chain to cold storage

Compaction can run during periods of low training activity (e.g., during a long LLM generation). It's a background optimization, not a critical-path operation.

### 5.5 Trainer integration

The RL trainer interacts with TreeEnv via a thin client:

```python
class TreeEnvClient:
    def initialize_batch(prompts: list[Prompt]) -> dict[prompt_id, root_node_id]:
        """Create root checkpoints for each prompt's task setup. Called once per batch."""

    def execute_turn(sample_id: str,
                     parent_node_id: NodeId,
                     command: str) -> TurnResult:
        """Execute one turn. Blocks until result is ready."""

    def evict_sample(sample_id: str) -> None:
        """Sample's trajectory complete and reward recorded. Release storage."""
```

The trainer is responsible for calling `execute_turn` whenever a sample's LLM produces a tool call. Multiple concurrent `execute_turn` calls from different samples are expected; the orchestrator handles scheduling.

## 6. Evaluation Plan

### 6.1 Two questions to answer

**Q1 (does it work)**: can TreeEnv complete a batch of representative SWE-style trajectories with correct results, in less wall-clock time than always-on containers, using fewer worker VMs?

**Q2 (where does it win)**: characterize the parameter regime where multiplexing pays off, as a function of memory size, exec duration, LLM generation latency.

### 6.2 Workloads

Primary: a fixed subset of SWE-Bench-Verified, sized to be tractable for repeated runs. Each task is a Python coding problem with a test suite. Each agent rollout produces a series of shell commands (pytest, edit, pip install, git operations).

Secondary, for Mode 2 stress testing: a curated set of TAU2 / WebArena tasks where the agent operates a browser across multiple turns.

### 6.3 Baselines

1. **Always-on container**: one container per logical sample, alive for the full batch duration. Most direct comparison.
2. **Cold container per turn**: fresh container per turn, no state across turns. Only valid for Mode 1; gives a lower bound on "doing the minimum".
3. **Full-dump per turn (no incremental)**: TreeEnv but with `--prev-images-dir` disabled. Shows the incremental's specific contribution.
4. **e2b pause/resume**: send a sample to e2b's sandbox, use their pause/resume across turns. Direct comparison against commercial state of the art.

### 6.4 Metrics

- **End-to-end batch wall-clock**: the primary metric. If TreeEnv isn't faster, nothing else matters.
- **Worker VM count required**: at what concurrency level does TreeEnv break? Compared to baselines: how does the comparison scale?
- **Per-turn latency breakdown**: restore / exec / checkpoint / migration, p50 and p95.
- **Storage cost per trajectory**: total bytes in the tree per completed sample.
- **Restore latency as function of memory size**: sweep base image RSS from 100MB to 5GB.
- **Restore latency as function of chain depth**: sweep turn count from 1 to 50.
- **Reward parity**: verify TreeEnv-trained models converge to similar reward as always-on baseline. Multiplexing must not change agent behavior.

### 6.5 The pass/fail criterion

TreeEnv is worth pursuing if, on the SWE-Bench-Verified workload at batch size ≥ 256:

- It completes the batch in ≤ 1.2× the wall-clock of the always-on baseline
- It uses ≤ 30% of the worker VMs that the always-on baseline uses
- Per-turn restore latency p95 < 500ms for Mode 2
- Final-model reward indistinguishable from baseline within noise

If any of these fail, the architecture has a fundamental problem and needs revisiting.

## 7. Risks and Mitigations

**Risk 1: CRIU compatibility on real agent workloads.** CRIU has a long list of "what cannot be checkpointed" — file locks, NFS, certain socket types, GPU device files, systemd. Real SWE agents use pip (file locks), git (filter scripts), pytest (subprocess pools). Some of these might break CRIU in non-obvious ways.

Mitigation: build a CRIU compatibility test suite as a first deliverable. Run it across the SWE-Bench task corpus. For any task where CRIU fails, fall back to Mode 1 if possible, or exclude the task and document the exclusion.

**Risk 2: Restore latency doesn't hit the 100ms target.** Lazy-pages + tmpfs is supposed to make restore independent of memory size, but real-world it might still be hundreds of ms due to FD reopening, namespace setup, userfaultfd registration costs.

Mitigation: measure early (first deliverable after CRIU compat tests). If we can't hit 500ms p95, the multiplexing math doesn't work and we need to revisit. Possibly switch to Firecracker if CRIU restore can't be made fast enough.

**Risk 3: Storage server becomes the bottleneck.** Each turn produces 50-100MB of delta artifacts. At 100 turns/sec aggregate, that's 5-10 GB/s through shared storage.

Mitigation: object store with content-addressed paths can shard across servers. For prototype scale (≤ 50 turns/sec), single NFS is fine. Production scale is a v2 problem.

**Risk 4: Cold-chain GC policy is wrong, lose ability to rollback.** If we GC too aggressively, the trainer can't rollback for debugging. If we keep everything, storage grows unboundedly.

Mitigation: simple time-based policy in v1 (cold chains older than one training step are deletable). Make the policy configurable; the trainer can request "keep this chain alive longer" via a flag in evict.

**Risk 5: CRIU + runc undocumented behavior.** The combination of runc lifecycle + direct CRIU calls (bypassing `runc checkpoint`) isn't a paved path. We're depending on `runc state` files being writeable in a way that lets us register externally-CRIU-restored processes back into runc.

Mitigation: prove this works end-to-end with a single-turn smoke test before building anything else. If runc registration doesn't work, fall back to fully bypassing runc and managing namespaces ourselves (more code but avoids the dependency).

## 8. What This Proposal Is Not Claiming

To preempt critique:

**We are not claiming the underlying mechanisms are novel.** CRIU + btrfs + tmpfs + lazy-pages is all production technology, integrated as documented. The novelty is in applying them as a unified system at the level of RL training infrastructure.

**We are not claiming this is the only way to do it.** Firecracker UFFD-fork (CodeSandbox-style) would likely give better restore latency. We chose runc + CRIU for the prototype because the engineering cost is much lower and the technology is more battle-tested. A future iteration could switch substrates if needed.

**We are not claiming sibling branching enables novel RL algorithms.** The literature on tree-structured rollouts (Tree-GRPO, ARPO, etc.) already shows algorithmic gains. TreeEnv just removes the infrastructure barrier to running those algorithms at scale.

**We are not claiming we beat Crab.** Crab and TreeEnv solve different problems. Crab decides whether a turn within a sandbox needs a checkpoint. TreeEnv schedules many sandboxes' turns across few workers. Both can be integrated.

**We are not claiming this solves all agentic RL infra problems.** Trainer-side async (AReaL, ROLL Flash) is orthogonal. We assume the trainer can dispatch turns asynchronously and aggregate results. TreeEnv is the env-side primitive that makes those trainer-side designs cheaper to run.

## 9. Deliverables

1. **CRIU compatibility test suite**: a battery of representative agent commands tested for checkpoint/restore correctness. Output is a coverage report and a list of incompatible patterns.

2. **Single-VM prototype**: orchestrator + one worker VM, end-to-end Mode 2 turn pipeline working. Demonstrates the per-turn lifecycle and incremental chain semantics.

3. **Multi-VM prototype**: orchestrator + 4+ worker VMs with cross-VM migration. Demonstrates scheduling and shared storage.

4. **Mode 1 implementation**: btrfs-only fast path for stateless tasks.

5. **Benchmark report**: results from §6 evaluation against all four baselines, on at least SWE-Bench-Verified.

6. **Paper draft**: targeting a systems venue (EuroSys, USENIX ATC, OSDI).
