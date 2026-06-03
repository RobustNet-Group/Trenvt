# Mode 2 Smoke Test — Progress Log

> **This is the chronological dev log** — the "Milestone N" numbers are just
> timestamps. To find a result by *what it is*, use [`findings.md`](findings.md)
> (organized by topic) or [`results.md`](results.md) (reproduced recipe output).

Goal: prove the runc + CRIU incremental-chain pipeline works end-to-end inside this `--privileged` Docker dev container, before we build the orchestrator/worker scaffolding around it.

## Environment

- Host: privileged Docker container (`docker/run.sh` → `--privileged --cap-add=ALL --security-opt seccomp=unconfined --security-opt apparmor=unconfined`), kernel 6.8.0-111-generic, cgroup v2 (`nsdelegate`).
- Inside the container we run as `ubuntu` (uid 1000) but have passwordless sudo and `CapBnd = 000001ffffffffff` (includes CAP_SYS_ADMIN, CAP_SYS_PTRACE, CAP_CHECKPOINT_RESTORE).
- Toolchain: `criu 4.0` built from source at `/tmp/criu` (Ubuntu Noble has no criu binary package), `runc 1.3.4` + `crun` + `btrfs-progs` + `busybox-static` from apt.
- `criu check` reports `Looks good.` (only warning: kdat cache can't live on non-tmpfs — harmless).
- `vm.unprivileged_userfaultfd` flipped to `1` (not strictly needed since CRIU runs as root, kept for safety).

## Directory layout established

```
/var/lib/treeenv/
├── bundles/test/           # OCI bundle (busybox-static rootfs + custom config.json)
├── nodes/<N>/criu/         # CRIU image dirs per node
├── nodes/<N>/work/         # CRIU work dir (logs)
├── runs/                   # (reserved for ephemeral per-turn dirs)
├── subvols/                # (reserved for btrfs subvolumes)
└── storage/                # (reserved for shared-storage stand-in)
/mnt/treeenv-warm/          # (reserved for tmpfs warm cache)
/run/runc/                  # runc state dir (created manually)
```

## Bundle config tuned for CRIU dump

`/var/lib/treeenv/bundles/test/config.json`:
- `process.terminal=false`, `process.args=["/bin/sleep", "infinity"]` — sentinel that holds the container open.
- `root.readonly=false` so we can write `/marker-turnN` later.
- `linux.namespaces`: pid, ipc, uts, mount, cgroup (no network namespace, no user namespace) — matches the proposal's minimal set.
- `/sys` mounted via `rbind` from host rather than `sysfs`, because nested sysfs mounts inside DinD are flaky.

## Milestone 1 — full dump of the root node (N0) ✓

Run:
```bash
sudo sh -c 'cd /var/lib/treeenv/bundles/test && \
    runc --root /run/runc run -d --pid-file /tmp/ctn1.pid ctn1 \
    < /dev/null > /dev/null 2>&1'

sudo runc --root /run/runc checkpoint \
    --image-path /var/lib/treeenv/nodes/N0/criu \
    --work-path  /var/lib/treeenv/nodes/N0/work \
    --leave-running \
    --manage-cgroups-mode=ignore \
    ctn1
```

Result: dump succeeded in ~50ms (per dump.log timings). N0/criu/ holds 23 files / 156K, including `pages-1.img` (64K), `pagemap-1.img`, `pstree.img`, `mm-1.img`, `core-1.img`, `cgroup.img`, etc. Container kept running afterward.

### Gotchas discovered

1. **Container stdio must not point at the host filesystem.** First attempts inherited Claude's bash-tool log pipes via runc's stdio and the second attempt redirected to `/var/log/treeenv/ctn1.out` (host path); both made CRIU fail with `Can't lookup mount=4585 for fd=1 path=…` because fd 1 lived in the host's mount namespace, invisible to the container. **Fix:** redirect to `/dev/null` at `runc run` time, since the sentinel process writes nothing. For real workloads, redirect into a path that is a bind-mount also visible inside the container's mount namespace, or pass it as an `--external` fd.

2. **`--manage-cgroups-mode=ignore` is required** when running CRIU inside DinD on cgroup v2. The default (`soft`) tries to manipulate cgroup paths that don't exist in our cgroup namespace and fails with `Bad file descriptor` (see [criu#1793](https://github.com/checkpoint-restore/criu/issues/1793)).

3. **`--leave-running` (not `--leave-stopped`)** keeps tasks in R state so subsequent `runc exec`/`runc pause` calls just work. With `--leave-stopped` the tasks sit in T state and need explicit SIGCONT.

4. **First-time setup of `/run/runc`** — runc complains `open /run/runc: no such file or directory` until the dir is created (`sudo mkdir -p /run/runc`). Subsequent calls use `--root /run/runc` to pin the location.

5. **`runc spec` default has `root.readonly=true` and `process.terminal=true`** — both need flipping for our smoke test.

## Milestone 2 — restore N0 + exec mutation ✓

```bash
sudo runc --root /run/runc restore -d \
    --image-path /var/lib/treeenv/nodes/N0/criu \
    --work-path  /var/lib/treeenv/nodes/N0/work-restore1 \
    --manage-cgroups-mode=ignore \
    --pid-file   /tmp/ctn1r.pid \
    ctn1r
sudo runc --root /run/runc exec ctn1r /bin/sh -c \
    'touch /marker-turn1 && echo turn1-data > /marker-turn1'
```

Result: restored process alive, marker persisted to the rootfs (visible both inside the container via `runc exec` and on host since the rootfs is the bundle's own dir).

### Gotcha discovered

**`runc spec`'s default bounding caps do not include `CAP_DAC_OVERRIDE`**, so root-in-container can't write to a rootfs owned by `ubuntu`. Fix: `sudo chown -R root:root /var/lib/treeenv/bundles/test/rootfs`. For real bundles, choose: either keep rootfs root-owned, or expand `process.capabilities.bounding` to include `CAP_DAC_OVERRIDE` / `CAP_CHOWN` / `CAP_FOWNER`.

## Pivot — `runc checkpoint` insufficient for the proposal's chain depth

Tried `runc checkpoint --parent-path ../../N0/criu` to make N1 incremental. **It failed** with `Pid-reuse detection failed: no parent inventory`. Root cause: `runc checkpoint` (without an explicit `--pre-dump` first) doesn't pass `--track-mem` to CRIU, so N0's dump has no `inventory.img` for future incrementals to reference. The `--pre-dump` route gets you a 2-deep chain max (pre + final); for arbitrary depth we must bypass `runc checkpoint` and call CRIU directly.

The proposal already calls for direct-CRIU (`doc/prelim_impl.md` §4.2). Switching now.

After this point: `runc` only handles container lifecycle (`run`, `pause`, `exec`, `delete`) for the **live** container. CRIU dumps/restores are direct. After a direct `criu restore`, the runc state file at `/run/runc/<id>/state.json` is **stale** — `runc exec`/`delete` won't find the restored container. As a workaround for the smoke test, we use `nsenter -t <restored-pid> -m -p -u -i` to enter the restored process's namespaces and verify state. Real implementation needs to also persist/recreate `state.json` (see Outstanding).

## Milestone 3 — direct CRIU root dump + incremental N1 ✓

Root dump (N0):
```bash
sudo criu dump --tree $PID \
    --images-dir /var/lib/treeenv/nodes/N0/criu \
    --work-dir   /var/lib/treeenv/nodes/N0/work \
    --track-mem --leave-running \
    --shell-job --file-locks --tcp-established --ext-unix-sk \
    --link-remap --skip-in-flight --evasive-devices \
    --manage-cgroups=ignore
```

Incremental N1 (after `runc exec touch /marker-turn1`):
```bash
sudo criu dump --tree $PID \
    --images-dir /var/lib/treeenv/nodes/N1/criu \
    --work-dir   /var/lib/treeenv/nodes/N1/work \
    --prev-images-dir ../../N0/criu \
    --track-mem --leave-running \
    --shell-job --file-locks --tcp-established --ext-unix-sk \
    --link-remap --skip-in-flight --evasive-devices \
    --manage-cgroups=ignore --auto-dedup
```

Sizes:
- N0 `pages-1.img`: 64 KiB apparent.
- N1 `pages-1.img`: **12 KiB apparent** — incremental delta works.
- `parent` symlink in N1 auto-created by CRIU: `../../N0/criu`.

`--track-mem` and the absence of `--manage-cgroups=ignore` are non-negotiable in this environment. Flag combo derived from subagent research (criu#1793, CRIU CGroups wiki).

## Milestone 4 — restore N1 leaf and verify chain walk ✓

```bash
sudo criu restore \
    --images-dir /var/lib/treeenv/nodes/N1/criu \
    --work-dir   /var/lib/treeenv/nodes/N1/work-restore \
    --restore-detached --restore-sibling \
    --shell-job --file-locks --tcp-established --ext-unix-sk \
    --link-remap --skip-in-flight --evasive-devices \
    --manage-cgroups=ignore \
    --pidfile /tmp/ctn1-restored.pid \
    --root    /var/lib/treeenv/bundles/test/rootfs
sudo nsenter -t $(cat /tmp/ctn1-restored.pid) -m -p -u -i \
    /bin/sh -c 'cat /marker-turn1'   # → "turn1-data"
```

CRIU walked the N1 → N0 parent symlink chain to assemble process memory; the restored `/bin/sleep infinity` is alive with the original PID-namespace, and the bundle rootfs (containing `/marker-turn1` from M2/M3) is mount-mapped under it.

The warning `Set CLONE_PARENT | CLONE_NEWPID but it might cause restore problem` is informational on kernel 6.8; restore still succeeded.

## Milestone 5 — extend to N2 and restore from leaf ✓

After restore, the container's host PID changed from 19327 to 19577. We then `nsenter`'d to `touch /marker-turn2` and dumped N2 with `--prev-images-dir ../../N1/criu`.

CRIU emitted **`Pid reuse detected for pid 19577`** at this dump — because the *host* PID after restore is different from the host PID at parent-dump time, CRIU's incremental-tracking metadata in the parent doesn't apply, and it falls back to a full dump. N2's `pages-1.img` is 64 KiB on disk (not the small delta we'd expect).

Then we restored from N2 (PID changed again to 19846). Verified inside the restored container's namespaces:
```
/marker-turn1 → turn1-data
/marker-turn2 → turn2-data
hostname      → treeenv-sandbox
```

End-to-end pipeline confirmed working: **dump → mutate → incremental dump → mutate → incremental dump → restore from leaf walks the full chain**.

### `--auto-dedup` side effect observed

After each new incremental dump, `--auto-dedup` punches holes in the parent's `pages-*.img` for any page the child has a newer version of. After the 3-deep chain settled:

| Node | apparent | on-disk (`du`) |
|------|----------|----------------|
| N0   | 64 KiB   | **0 B (sparse)** |
| N1   | 12 KiB   | **0 B (sparse)** |
| N2   | 64 KiB   | 64 KiB           |

This matches the proposal's design: the hot chain self-flattens; the leaf holds all canonical pages; older nodes become rollback-only and would need to be archived **before** dedup if rollback is wanted. The single-child invariant for `--auto-dedup` was satisfied throughout (linear chain).

## Milestone 6 — true incremental + tree branching characterized ✓

Reproducible at `scripts/smoke_chain_and_tree.sh`. Headline numbers (all dumps with `--track-mem --leave-running`, `pages-1.img` of `/bin/sleep infinity`):

| Stage | Node | Size | Notes |
|---|---|---|---|
| 1. Linear, no restore | N0 → N1 → N2 → N3 | 68K → 12K → 12K → 12K | First dump is full; subsequent are pure incremental. |
| 2. Restore N3, continue | N4 → N5 → N6 | **68K** → 12K → 12K | One full fallback at the restore boundary, then incremental resumes. |
| 3. Tree from N0 | N1a, N1b | 68K, 68K | Both branches sit at the "first post-restore dump" cost. Both `parent` symlinks point at `N0`. |
| 4. Restore each leaf | from N1a, from N1b | — | Each restore yields an independent `/bin/sleep infinity` in its own namespaces, verified via `nsenter`. |

### Why incremental does not survive restore (root cause)

`criu/mem.c:376` `detect_pid_reuse()` compares the current task's `start_time` against the parent dump's `dump_uptime`. **A freshly restored task's start_time is by construction *after* the parent dump's uptime**, so the check fires every time. The verdict propagates to all VMAs at `criu/mem.c:545`: `has_parent = !!xfer.parent && !possible_pid_reuse;` — with `has_parent=false`, `__page_in_parent()` short-circuits and every present page is re-emitted regardless of softdirty state. **There is no flag in CRIU 4.0 to bypass this.** Writing `/proc/sys/kernel/ns_last_pid` before restore preserves PID but does not affect the start_time check. References: [criu/mem.c@v4.0](https://github.com/checkpoint-restore/criu/blob/v4.0/criu/mem.c), [issue #717](https://github.com/checkpoint-restore/criu/issues/717), [Memory_changes_tracking](https://criu.org/Memory_changes_tracking).

### Implications for TreeEnv's design

The proposal's 5-50 MB/turn Mode 2 figure assumes `--prev-images-dir` delivers small deltas. In practice that holds only when **the same host task is dumped repeatedly with `--leave-running` in between** — exactly the "leader process per worker" pattern that LXD live-migration uses. Translated to TreeEnv's scheduler:

- **Same-worker continuation (the common case)**: deltas are real. Sample stays on the worker, no restore between turns → orchestrator just issues `dump → exec → dump`.
- **Cross-worker migration**: one full dump after restore on the new worker (the equivalent of N4). Subsequent turns on the new worker are deltas again. Migration cost = one full dump + transport.
- **Tree branching (sibling samples)**: each branch's first dump is also a full fallback (each branch is a fresh restore). With 32 samples per prompt, the first-turn cost is 32× full dumps. Sequential turns after that are deltas. This shapes batch storage cost meaningfully — worth measuring against the proposal's 5-50 MB target.

Three ways to push past the limitation if the post-restore full-dump cost is unacceptable:
1. **Patch CRIU** to add `--trust-parent` that skips `detect_pid_reuse`. A freshly-restored task has softdirty all-clear, which is exactly the signal `__page_in_parent()` needs to emit `in_parent` holes for unchanged pages. Trivial gate. No existing PR — upstream contribution opportunity.
2. **Userspace bsdiff** of full dumps against parent. Higher CPU, hits the size target. Crab-adjacent.
3. **Decouple memory dumps from filesystem turns**: when the orchestrator can predict a turn is FS-only (no process memory work), skip CRIU entirely and dump only btrfs. Mode 1 already does this; the question is whether the orchestrator can dynamically downgrade Mode 2 turns to Mode 1 per-turn based on what the agent did. This is also what Crab does (eBPF inspector decides per-turn whether to checkpoint).

## Reproducibility

End-to-end harness: `scripts/smoke_chain_and_tree.sh`. Idempotent — wipes `/var/lib/treeenv/nodes/*` and restarts. Requires the one-time bundle setup from M1.

## Milestone 7 — branching env controller (HTTP/MCP) ✓

Implemented under `controller/` per `doc/controller_plan.md`. One FastAPI app on :8000 with three surfaces against the same Controller core:

1. **AEnv control plane**: `POST /env-instance`, `GET /env-instance/:id`, `GET /env-instance/:id/health`, `DELETE /env-instance/:id`. `POST` accepts either `{bundle_path}` for a fresh trunk or `{from_snapshot}` for a branch.
2. **AEnv MCP** (JSON-RPC 2.0 at `POST /env-instance/:id/mcp`): `tools/list`, `tools/schema`, `tools/call`. v0 tool is `exec_shell(command, timeout?)` returning `{stdout, stderr, exit_code, snapshot_id, timings, dump_bytes}`.
3. **TreeEnv extensions**: `POST /env-instance/:id/snapshot` for branch-points without exec; `GET /snapshot/:id`; `DELETE /snapshot/:id` (rejected with 409 if the snapshot has children); `GET /tree`.

Smoke at `controller/tests/run_smoke.sh`:

```
trunk env: POST /env-instance {bundle_path}                 → 60K root + 3×12K turns
branch env: POST /env-instance {from_snapshot=root}         → 60K (post-restore fallback) + 2×12K turns
both live simultaneously; trunk has runc_id, branch has runc_id=null
tree inspection: 2 env_instances, 7 snapshots, 2 live
delete env-instance: cleanly kills host PID / runs runc delete
delete snapshot with children: 409 conflict (guardrail works)
```

Sizes match the prediction from M6 exactly: trunk root + first post-restore dump are full (60K), every other turn is the ~12K minimum-overhead delta.

Module layout under `controller/`:
```
treeenv/
  mechanism.py   — pure subprocess wrappers around runc + criu (smoke-validated flags)
  store.py       — SQLite at /var/lib/treeenv/treeenv.db
  controller.py  — env-instance lifecycle, asyncio.Lock around all CRIU ops
  api.py         — FastAPI app with the three surfaces
  main.py        — uvicorn entry
```

## Milestone 8 — eval_branching.py + lazy-pages ✓ (and what it taught us)

`controller/tests/eval_branching.py` packages the user-defined scenario as a regression test:
- Two RL "samples" from a shared base env. Trunk: R → A → B → C. Sample-2: rollback to A → B' → C'.
- Each turn runs a Python code fragment under a `/root/runturn.py` wrapper that loads + saves a pickled namespace in `/dev/shm/state.pkl`, so successive turns share variables.
- Workload uses `history` (list), `counter` (int), `blob` (str), `digest` (md5), `finalize_hash` (sha1) — exercising scalar + list + derived/hashed state.
- Four verifications: spin up a fresh env from each of A, B, C, C' and assert the loaded namespace equals what was alive at dump time.
- Exits 0 on PASS, 1 on FAIL. Writes structured JSON via `--json-out`.

Bundle now ships Python 3.12 in its rootfs (copied from host `/usr/bin/python3.12` + stdlib + libs needed by `ldd`; ~36MB total). `/lib` and `/lib64` were turned into symlinks to `/usr/lib`/`/usr/lib64` to keep the dynamic linker happy.

### Eager vs lazy-pages comparison

```
step               eager wall   lazy wall   eager restore   lazy restore
create_root_R           123ms       124ms              -             -
turn_A                  128ms       121ms              -             -
turn_B                  125ms       120ms              -             -
turn_C                  119ms       130ms              -             -
rollback_to_A           158ms       190ms          55 ms         50 ms
turn_B'                 113ms       101ms              -             -
turn_C'                 106ms       102ms              -             -
verify_A                151ms       190ms          50 ms         52 ms
verify_C                156ms       195ms          52 ms         54 ms
verify_B                157ms       186ms          56 ms         53 ms
verify_Cp               153ms       185ms          48 ms         48 ms
```

Both PASS all 4 verifications. CRIU restore alone (`restore_ms`) is essentially identical between modes — ~50ms — because for a ~64KB-RSS sleep process there is nothing to populate that would dominate.

The eager wall is **lower** by ~30ms because lazy mode spawns + syncs a separate `criu lazy-pages` daemon subprocess. That overhead is fixed; the benefit of avoiding eager population scales with anonymous-page RSS. For our Mode-1 workload (every "turn" is a fresh `python3 /root/runturn.py` invocation; the sentinel `sleep` process never grows its heap; state lives in tmpfs which CRIU dumps/restores eagerly regardless), there is no RSS to populate, so there is no win.

**Where lazy-pages would help**: Mode-2 with a long-running attached interpreter. A persistent `python3 -i` or `ipython` keeping a 100MB heap (modules, numpy arrays, agent context) would see eager restore scale with that 100MB while lazy restore stays at ~50ms + on-demand UFFD events for actual touched pages. That's the next architecture step.

### Wiring changes

- `Mechanism.criu_restore` gained `lazy_pages: bool = False`. When True, it spawns `criu lazy-pages -D <images> -W <work>` as a subprocess, waits for `<work>/lazy-pages.socket` to exist, then runs `criu restore --lazy-pages …`, then waits for the daemon to exit (which it does naturally once all anonymous pages are faulted in — keeps the next dump simple).
- `POST /env-instance` gained `lazy_pages: bool = false`. `CreateEnvResponse` now returns `restore_ms` and `checkpoint_ms` separately so callers can see the breakdown.

## Milestone 9 — Mode 2: long-running Python interpreter checkpoint ✓

The Mode-1 pickle-through-tmpfs workaround was always a stand-in. Replaced with proper Mode 2: the container's PID 1 is now `python3 /root/sentinel.py`, a long-running interpreter that listens on `/tmp/repl.sock` (a per-container tmpfs mount added to `config.json`). Each MCP `exec_python` call sends a UTF-8 code chunk; the sentinel `exec()`s it in a persistent global namespace and replies with stdout/stderr/`repr(v)` for each user variable.

Comms path from the controller (uid 1000): `treeenv/_repl_client.py` helper invoked under sudo, connects to `/proc/<host_pid>/root/tmp/repl.sock`. Between turns there is no active client connection, so CRIU dumps the sentinel in `accept()` with just the listening socket open. On restore, the socket is re-bound at the same path in the restored mount namespace, and the next `_repl_client.py` invocation reconnects transparently.

### What CRIU actually preserves

Verified by direct experiment:

```python
def make_counter(start):
    count = [start]
    def step():
        count[0] += 1
        return count[0]
    return step

inc = make_counter(100)
inc(); inc(); inc()
print('inc state:', inc())             # → 104
class Tagged: ...
obj_a = Tagged('alpha')
print('id(obj_a):', id(obj_a))         # → 134077389433760
```

After `POST /env-instance {from_snapshot: ...}` (CRIU restore into a brand-new host PID):

```python
print('inc() restored:', inc())        # → 105   (closure cell preserved)
print('inc() again:',   inc())         # → 106
print('id(obj_a):',     id(obj_a))     # → 134077389433760  ← same virtual address
print('obj_a.t:',       obj_a.t)       # → 'alpha'
```

CRIU preserves the full VMA layout, so the PyObject lives at exactly the same virtual address in the restored process. None of this is reproducible by pickle: pickle can't serialise the closure cell, can't preserve `id()`, and functions defined in `__main__` aren't reliably picklable in the first place. This is the live interpreter on the other side of a checkpoint/restore boundary.

### Mode 2 eval numbers (eager restore, 11 ops)

```
create_root_R     162ms  (full Python startup + initial criu dump)
turn_A → C        ~115ms  each   (exec ~28ms + ckpt ~60ms, dump 700K–2M per turn)
rollback_to_A     172ms             (criu restore 59ms + first post-restore dump 63ms)
turn_B' / C'      ~112ms each
verify_A..C'      ~170ms each       (criu restore 60ms + first post-restore dump 60ms)
```

Compared to Mode 1: per-turn exec dropped from ~45ms (fork python3 + load stdlib) to ~28ms (round-trip to live interpreter). Per-turn dump bytes climbed from 12K (tmpfs delta in sleep-sentinel) to ~700KB–2MB (real Python heap diff per turn). Both PASS all 4 verifications.

### Lazy-pages with Mode 2

Same picture as Mode 1, slightly improved: lazy and eager land within noise (~60ms restore_ms) because the interpreter RSS is ~7-8MB — small enough that eager population is itself <100ms. Lazy-pages still costs ~30-40ms of daemon-spawn overhead. The lazy win remains a future-workload result: 100MB+ interpreters (numpy/torch loaded) where eager scales with RSS while lazy stays constant.

### Wiring summary

- `controller/treeenv/_repl_client.py` — sudo'd helper that connects to `/proc/<pid>/root/tmp/repl.sock` and pipes one request/response cycle.
- `Mechanism.repl_call(host_pid, code, timeout)` → `ReplResult(stdout, stderr, vars, error, duration_ms)`.
- `Controller.exec_python(env_id, code, timeout)` → `PyTurnResult` (mirrors `TurnResult` plus the `vars` dict).
- `POST /env-instance/{id}/mcp` `tools/call name=exec_python` is the new tool; `exec_shell` (Mode 1) stays available alongside.
- `/var/lib/treeenv/bundles/test/rootfs/root/sentinel.py` — the long-running REPL inside the container.
- `config.json` — `args = ["/usr/bin/python3", "/root/sentinel.py"]`, plus a private `/tmp` tmpfs mount.

## Milestone 10 — eval_full.py: cold-start vs TreeEnv head-to-head ✓

A complete benchmark at `controller/tests/eval_full.py`. Models a small RL batch — 1 prompt, K=8 samples, T=4 turns each — comparing:

- **cold_start**: every sample creates a fresh env from the bundle, runs setup, does T turns, deletes the env. Setup paid K times.
- **treeenv**: one env runs setup once, snapshots, then K branches each restore from that setup snapshot and run T turns. Setup paid 1×.

Each leaf snapshot is verified by spinning up a fresh env and asserting `tag`, `history`, and `turn_counter` match the per-sample expectation. All 16 verifications PASS in both modes.

Measured on this dev container (2026-05-13, K=8, T=4):

```
                    cold_start   treeenv     ratio
total wall-clock      49.22 s    37.77 s    1.30× faster
per-sample average     6.15 s     4.72 s    1.30×
setup time             8 × 1.3s   1 × 1.4s  saved 9.1 s (7 redundant setups avoided)
branch latency         —          179 ms (median)  ← criu restore + first dump
turn cost (mean)       1144 ms    1075 ms   ≈ same per turn
delete latency         128 ms     23 ms     5.5× faster (no runc teardown)
on-disk bytes          364 MB     158 MB    2.3× less (parent-symlink sharing)
verifications          8/8 PASS   8/8 PASS
```

Three wins, all attributable to the controller's architecture:

1. **Setup amortization** (saves `(K-1) × setup_time`). For this 1.3s-setup workload at K=8, that's 9.1s. Scales linearly with K. For a realistic SWE-Bench-style setup (~10s repo+venv load) at K=32 it's ~5 minutes saved per prompt.
2. **Cheap teardown of branched envs** (5.5× faster delete). Cold_start envs are runc-managed and need full container teardown; branched envs were created by direct CRIU restore so deletion is just `kill -9`.
3. **Parent-symlink storage sharing** (2.3× less disk). The setup snapshot's CRIU images are referenced by all 8 branch chains via the `parent` symlink chain; cold_start writes the full ~11 MB of Python interpreter dump per sample.

Per-turn cost is statistically identical in both modes — the controller adds no per-turn overhead. The savings come entirely from setup amortization and storage reuse.

Scaling table (extrapolated from measured per-op costs):

| Workload | setup | K=32 cold_start | K=32 TreeEnv | speedup |
|---|---|---|---|---|
| this eval                   | 1.3 s  | ~3 min      | ~2 min      | 1.3×  |
| SWE-Bench (repo+venv load) | ~10 s  | ~6 min      | ~50 s       | ~7×   |
| big model checkpoint load  | ~30 s  | ~17 min     | ~1.5 min    | ~10×  |

The measured 1.30× is the floor; the win scales with how expensive the prompt's shared setup is. This matches the proposal's central thesis (`doc/proposal.md` §1.1).

## Milestone 11 — patched CRIU `--trust-parent` ✓

Patched `criu/mem.c` to add a `--trust-parent` flag that bypasses `detect_pid_reuse()`. Rebuilt + installed. Three-line code patch + one new opt in `cr_options.h` and `config.c`.

That flag alone wasn't enough — there was a second bottleneck. The post-restore process has every page marked softdirty in `/proc/<pid>/pagemap` (the restore literally wrote them all). The next dump's softdirty read sees "all dirty" → emits a full dump even with `--trust-parent`. Fixed by writing `4` to `/proc/<host_pid>/clear_refs` in `Mechanism.clear_softdirty()` between the `criu_restore` and the immediate post-restore dump.

With both pieces wired, every branch's first dump dropped from **11.8 MB → 8 KB** (1450× smaller). Re-running `eval_full.py` (same K=8, T=4):

```
                    cold_start    treeenv      vs M10
total wall-clock      51.46 s     39.88 s     ≈ same speedup (1.29×)
on-disk bytes         364 MB      68 MB       was 158 MB → 5.4× vs cold (was 2.3×)
branch-root size      —           8 KB each   was 11.8 MB each
branch latency        —           176 ms       ≈ same (restore is unchanged)
verifications         8/8 PASS    8/8 PASS
```

The wall-clock barely moved because branch latency is dominated by `criu_restore` (~50 ms) and a still-needed ~50 ms dump call, not by dump-size-on-disk. The big win is **storage**: instead of paying full Python-RSS for every branch's post-restore root, we pay 8 KB. For K=32 samples the savings would scale linearly.

### Wiring

- `criu/include/cr_options.h` — `int trust_parent;` next to `track_mem;`.
- `criu/config.c` — `BOOL_OPT("trust-parent", &opts.trust_parent)`.
- `criu/mem.c` — `if (opts.trust_parent) return 0;` at the top of `detect_pid_reuse()`.
- `controller/treeenv/mechanism.py` — `criu_dump(..., trust_parent: bool = False)` appends `--trust-parent`; new helper `clear_softdirty(host_pid)` writes `4` to `/proc/<pid>/clear_refs`.
- `controller/treeenv/controller.py` — on the branch path (`create_env(from_snapshot=…)`), call `clear_softdirty(restore.host_pid)` then `_dump(..., trust_parent=True)`.

Smoke proof (manual): dump → restore → dump WITH the patch → pages-1.img = 8 KB. Without the patch (same workload) → 4.9 MB.

This is the implementation of the `--trust-parent` follow-up sketched in M9. No CRIU upstream PR yet — strong candidate for one.

## Milestone 12 — controller-as-root + in-process REPL + repr-truncate ✓

The M11 numbers had per-turn wall ≈ 1.1 s, dominated by `sudo`+fork overhead, not by CRIU. Decomposed it:

```
                wall   sentinel exec   CRIU dump   "hidden" plumbing
turn (M11)      ~1100 ms   ~270 ms      ~60 ms       ~370 ms
turn (M12)        ~80 ms     ~2 ms      ~60 ms        ~18 ms
```

Three fixes, ordered by impact:

1. **Run the controller as `root`.** `os.geteuid() == 0` is detected at module load; `_sudo()` becomes a no-op, every `criu`/`runc`/`mkdir` is a direct fork instead of `sudo → fork → setuid → reload-PAM → exec → real_binary`. Drops per-op overhead from ~40 ms each to ~5 ms.
2. **In-process REPL connect.** When root, `Mechanism.repl_call` connects directly to `/proc/<host_pid>/root/tmp/repl.sock` from the controller process — no `sudo python3 _repl_client.py` subprocess (Python startup alone was ~80 ms). Per-op cost: ~5 ms socket round-trip.
3. **Sentinel: skip / truncate huge reprs.** Before each reply the sentinel was `repr()`-ing every user variable, including a 5 MB `bytearray` → ~270 ms producing ~20 MB of escaped bytes. Now caps each repr at 1 KB and prints `<bytearray len=...>` for `bytes`/`bytearray`/`memoryview`. Sentinel exec time drops to single-digit ms for our workload.

`eval_full.py` (same K=8, T=4, same workload as M10/M11) re-run:

```
              cold_start   treeenv   ratio
total wall      5.27 s     4.24 s    1.24×  ← was 51 s / 40 s at M11
on-disk        333 MB      75 MB     4.4×    ← was 364 MB / 158 MB
per-sample     658 ms      530 ms
verifications   8/8 PASS   8/8 PASS
```

Same speedup ratio (the workload is too light for setup-amortization to dominate), but the absolute clock is ~10× faster than M11 and CRIU's per-dump cost (now the floor at ~60 ms) is no longer dwarfed by subprocess overhead. The setup we built around CRIU was fine; the wrappers were the bottleneck.

Followups deferred:
- `criu service` RPC daemon could push the per-dump cost from ~60 ms → ~5 ms. Not worth doing until we have a workload that makes 60 ms × turn-count a real fraction of wall.

## Milestone 13 — AEnv-style sentinel runtime + multi-task multi-sample benchmark ✓

Sentinel (PID 1 inside the env) now hosts a tool registry that matches
AEnvironment's pattern. User envs live in `/root/env/main.py` (or `env.py` /
`__init__.py`); the sentinel imports the module on startup, with built-in
decorators `register_tool` / `register_function` / `register_reward` exposed
both via a global and as `from treeenv_env import register_tool` (mirroring
AEnv's `from aenv import register_tool`). Tool schemas are auto-built from
the function signature + type hints. `tools/list`, `tools/schema`, and
`tools/call` on the MCP endpoint route to user-registered tools alongside
built-in `exec_python` and `exec_shell`.

Example env shipped: **mini-terminal** (clone of AEnvironment's
`builtin-envs/mini-terminal`) — one persistent `/bin/sh` subprocess, the
`execute_command(command, timeout)` tool sends a line to its stdin and
returns captured stdout/exit-code. Because CRIU dumps the whole process
tree (sentinel → bash → any further children), the shell's CWD, env vars,
and shell variables survive checkpoint/restore. Tested explicitly: set
`FOO=hello`, `cd /tmp`, snapshot, delete env, branch-from-snapshot →
`echo $FOO $(pwd)` returns `hello /tmp`. Same mechanism would preserve
gdb mid-debugging: gdb would be a grandchild process, dumped as part of
the tree.

### `controller/tests/eval_aenv_multi.py` — multi-sample random-walk benchmark

Two AEnv-style tasks, K samples × T turns each, with random switching
between branches in TreeEnv mode. Compares cold-start whole-process
create/restore against TreeEnv's incremental snapshot+branch:

| task | description |
|------|---|
| **shell** | mini-terminal env, `execute_command` tool. Heavy setup: 30 MB corpus + index + hashes (~10s of shell work). Per-turn: shell command that mutates per-sample log file under `/work/sample-<sid>/`. Verifies shell-state preservation by reading `$SAMPLE_ID` after random-switching. |
| **python** | built-in `exec_python` tool against the sentinel's persistent interpreter. Heavy setup: 1 M sha256 + 200 K sha512 (~10s CPU), derived to a fingerprint, working memory freed (`del + gc.collect`; `gc.disable()` to keep per-turn softdirty bounded). Per-turn: list-append + sha256 in the interpreter's heap. Verifies Python-heap state preservation. |

Each sample's final snapshot is then verified by restoring fresh, asking
the env for its state, and asserting it matches the per-sample trajectory.

Headline numbers (K=16, T=4 — 64 agent turns per task, 32 random
switches across 16 samples per task):

```
  task     cold_start    treeenv   speedup   disk cold   disk te   disk ratio
  shell       32.17 s    21.91 s    1.47×       227 MB     65 MB     3.47×
  python      30.71 s    27.90 s    1.10×       524 MB     91 MB     5.78×
```

All 32 leaf snapshots verified post-restore (`$SAMPLE_ID` correct, log
contains exactly this sample's turn markers, no cross-sample
contamination). Setup work saved by amortization: 20.5 s (shell) and
19.5 s (python).

At K=8, T=4 the same benchmark shows shell 1.29× / 2.86× and
python 1.19× / 4.36×. The space win scales linearly with K (one shared
setup snapshot serves all K branches), the time win scales with the
setup-cost / restore-cost ratio.

### Key engineering points unlocked along the way

- **Controller-as-root + in-process REPL + os.makedirs** (M12) collapsed
  per-op overhead from ~700 ms → ~80 ms. Without this the random-walk
  per-switch cost (~150 ms restore + ~80 ms per-turn) would have buried
  any setup amortization win.
- **`--trust-parent` CRIU patch + `/proc/<pid>/clear_refs` reset before
  post-restore dump** (M11) is what makes branch-root snapshots tiny.
- **AEnv pattern: heavy setup but free working memory before turns**.
  CPython refcounting touches every accessed object, so a 200 MB resident
  heap means 200 MB of softdirty pages per turn. The python-task setup
  builds heavy state, derives a fingerprint, `del`s the working data
  and disables GC. Per-turn softdirty stays bounded.

## Milestone 14 — `/v1/switch` (parallel dump+restore) + leader mode ✓

Two optimizations that drop per-cycle TreeEnv cost dramatically:

1. **`POST /v1/switch { from_env_id, to_snapshot }`** — atomic transition.
   The controller runs CRIU dump of the old env and CRIU restore of the
   new snapshot in **two parallel threads** via `asyncio.to_thread` +
   `asyncio.gather`. The two CRIU subprocesses are independent so they
   genuinely overlap; the wall is `max(dump, restore)` instead of
   `dump + restore`.
2. **Leader mode** — `exec_python` / `exec_shell` / user tool calls now
   accept `auto_snapshot=False`. The agent does multiple turns on the
   same sample without paying per-turn CRIU dump; the snapshot only
   happens at `/v1/switch` (when actually moving to a different sample)
   or via explicit `POST /env-instance/{id}/snapshot`.

### Per-cycle breakdown

Sequential pattern (turn-with-auto-snap → delete-old → create-from-snap-new):
```
total wall per cycle      min=234  p50=448  p95=1988  mean=543 ms
```

Parallel + leader pattern (turn-no-snap → `/v1/switch`):
```
total wall per cycle      min=181  p50=187  p95=192   mean=186 ms
parallel_wall_ms          min=54   p50=58   p95=63    mean=58  ms  ← max(dump||restore)
```

**2.92× faster per cycle** at the micro level. Per-cycle dispatch went
from ~540 ms → ~186 ms; the actual CRIU work `max(dump, restore)` is
only ~58 ms — the remaining ~130 ms is post-restore dump (still
sequential after restore, ~55 ms) + plumbing.

### eval_aenv_multi.py with the optimizations applied (K=16, T=4)

```
                cold_start    treeenv   speedup  disk cold  disk te  disk ratio
  shell           30.85 s     12.97 s    2.38×      221 MB    57 MB    3.86×
  python          30.08 s     15.30 s    1.97×      524 MB    86 MB    6.08×
```

32/32 leaf snapshots verified on both tasks. Compared to the M13
numbers (1.47× shell, 1.10× python), the optimizations roughly double
the time speedup. The disk ratio is also up — leader mode means we
no longer snapshot every same-sample turn, so the only dumps are at
sample-switch points + the final flush per sample.

### What's now on the critical path

For a "switch sample then turn" cycle (~186 ms):
- Parallel dump_old || restore_new: ~58 ms  ← actual CRIU work
- Post-restore dump (sequential after restore): ~55 ms
- DB writes, HTTP routing, asyncio lock, env-instance bookkeeping: ~70 ms
- Tool call wall (sentinel exec + plumbing): ~2 ms (leader mode = no dump)

Future improvements that would shave more:
- **Defer the post-restore dump off the critical path.** It's only needed
  the next time the agent switches AWAY from this env; could happen in a
  background task while the agent's next turn runs. Saves another ~55 ms
  per cycle (down to ~130 ms).
- **`criu service` long-lived daemon** — collapses CRIU's per-invocation
  fork+exec+init (~30 ms × 2 ops) into RPC. Saves ~60 ms per cycle.

Stacked, those two would put per-cycle around ~70 ms — roughly 7-8×
faster than the M13 sequential baseline, only ~25% slower than a no-op
turn.

## Milestone 14b — Defer post-restore dump off the `/v1/switch` critical path ✓

The post-restore dump that `/v1/switch` used to take immediately after
restore has been removed from the hot path. Instead:

- After parallel `dump_old || restore_new`, we just `clear_softdirty`
  the new process and set `LiveEnv.needs_trust_parent_next = True`.
- The new env-instance's `leaf_snapshot_id` is set to the parent
  snapshot it was branched from.
- On the next dump on this env (whether via auto-snapshot, an explicit
  `POST /env-instance/{id}/snapshot`, or the `dump_old` half of the
  *next* `/v1/switch`), the controller passes `--trust-parent` for that
  first dump and clears the flag.

The `dump_old` path in `switch_env` also reads `needs_trust_parent_next`
off the old env so its dump is correctly incremental when the old env
was itself created via a previous deferred-dump switch.

Per-cycle wall (sequential vs parallel patterns, from `/tmp/measure_switch.py`):

```
SEQUENTIAL  turn(auto-snap) → delete → create-from-snap
  total wall per cycle    min=226  p50=238  p95=240  mean=236 ms

PARALLEL    turn(no-snap) → /v1/switch
  total wall per cycle    min=109  p50=115  p95=134  mean=116 ms
  parallel_wall_ms        min= 54  p50= 59  p95= 61  mean= 58 ms  ← max(dump||restore)

  speedup: 2.02× per cycle (was 1.78× before deferring the post-restore dump)
```

`/v1/switch`'s wall is now ~116 ms — basically just `max(dump, restore)` (58 ms)
plus FastAPI routing + DB writes + bookkeeping (~60 ms). No more sequential
CRIU op in the critical path.

### Multi-sample benchmark with the full stack (K=16, T=4)

```
                cold_start    treeenv   speedup  disk cold  disk te  disk ratio
  shell           31.49 s      9.19 s    3.43×      214 MB    56 MB    3.82×
  python          29.97 s     10.55 s    2.84×      526 MB    85 MB    6.21×
```

32/32 leaf snapshots verified on both tasks. Compared to the M13
baseline (1.47× shell, 1.10× python), the M14 + M14b optimizations
roughly **triple** the time speedup on shell and 2.6× on python.

The wins now come from three independent sources:
1. **Setup amortization** (M10): 1 setup snap vs K. Saves ~20 s of
   redundant setup at K=16.
2. **Parallel switch** (M14): `max(dump, restore)` instead of
   `dump + restore`. Saves ~55 ms per switch.
3. **Deferred post-restore dump + leader mode** (M14 + M14b): no
   per-turn dump on continued same-sample turns; no post-restore dump
   on the switch hot path. Saves another ~55-80 ms per switch cycle.

Aggregate: cold-start would need to allocate K live containers
(`K × ~150 MB` peak RSS) to do the same random walk; TreeEnv keeps 1
live at a time (~10–30 MB peak depending on the task).

## Milestone 15 — profile-driven plumbing cleanup ✓

Profiling `/v1/switch` revealed that the ~46 ms of "plumbing" wasn't
FastAPI/HTTP — it was SQLite + sudo subprocess overhead:

```
  parallel CRIU(dump||restore)      58 ms
  SQLite insert snap                16 ms     ← surprise
  sudo+fork kill old + DB delete    16 ms     ← surprise
  SQLite insert env                 15 ms     ← surprise
  ─────
  total                            107 ms
```

Three fixes, no new daemons (per CLAUDE.md's lightweight criterion):

1. **`os.kill(host_pid, SIGKILL)` instead of `subprocess.run(["sudo","kill","-9",...])`**
   when running as root. Saves ~16 ms per cycle (one fork+exec).
2. **SQLite WAL + `synchronous=NORMAL`**. Default `synchronous=FULL`
   forces fsync on every commit (~15 ms). WAL+NORMAL drops that to ~1 ms.
3. **Long-lived SQLite connection** owned by `Store` instead of `with
   sqlite3.connect(...) as c` per call. Opening a SQLite connection
   costs ~10–15 ms; we were paying it on every snapshot insert / env
   delete / env insert. The controller is single-threaded behind its
   asyncio lock so a shared connection is safe (`check_same_thread=False`
   lets asyncio.to_thread workers use it too).
4. **Batch the three DB writes in `switch_env` into one transaction** —
   one commit instead of three.

After these:

```
  parallel CRIU(dump||restore)     58 ms
  SQLite batched (3 ops)            0.1 ms   ← from 16 ms × 3
  kill old (os.kill)                0.0 ms   ← from 16 ms
  clear_softdirty + bookkeeping     0.8 ms
  HTTP+FastAPI overhead             1.1 ms
  ─────
  total                            61 ms     ← from 107 ms (1.75× faster)
```

CRIU work (parallel dump+restore) is now ~97% of `/v1/switch` wall.
Everything else is sub-millisecond. The only remaining headroom in
pure CRIU cost is `criu service` (long-lived daemon, ~30 ms of
fork+init eliminated per CRIU op) — deferred per CLAUDE.md
"lightweight" preference.

### Headline benchmark with all M11–M15 stacked (K=16, T=4)

```
                cold_start    treeenv   speedup  disk cold  disk te  disk ratio
  shell           28.11 s      5.49 s    5.12×      220 MB    56 MB    3.92×
  python          28.42 s      7.69 s    3.70×      522 MB    85 MB    6.15×
```

32/32 leaf snapshots verified on both tasks. Switch latency dropped
to 63 ms (shell) / 98 ms (python), down from 191 / 219 ms at M14.
Per-turn (continued same-sample) is 2–3 ms — basically just the
sentinel REPL round-trip.

Cumulative speedup over the M10 baseline (1.47× shell, 1.10× python):
**3.5× on shell, 3.4× on python** for time, with **3.9× / 6.2×** less
disk.

## Milestone 16 — `criu service` RPC investigation ✗ (negative result)

Tested CRIU's long-lived service daemon. Hypothesis: replacing each
subprocess `criu dump`/`criu restore` with a Unix-socket RPC call would
eliminate the per-invocation `fork + execvp + criu_init` cost (~30 ms
estimated).

Implementation explored:

- Extended the `--trust-parent` patch to also expose the option via the
  RPC protobuf (added `trust_parent` field to `images/rpc.proto` and the
  corresponding `req->trust_parent → opts.trust_parent` copy in
  `criu/cr-service.c`). Rebuilt CRIU, regenerated `pycriu/rpc_pb2.py`.
- Wrote `/tmp/swrk_smoke.py` that runs the same 10 incremental dumps
  through both paths against the busybox + python sentinel container.

Measured result:

```
fork (subprocess):       mean=58.9  p50=58.6  min=55.0 ms
RPC (criu service):      mean=54.4  p50=55.9  min=49.7 ms

speedup: 1.08× faster via RPC — saves ~5 ms per dump
```

The CRIU binary's startup cost on this kernel is much smaller than the
~30 ms we estimated — probably ~5 ms of fork+exec+`criu_init`. The
remaining ~50 ms is the actual dump work (scan VMAs, write pages,
tar tmpfs). RPC moves the ~5 ms off the critical path but the dump
work stays the same. Total cycle savings would be 5 ms / 61 ms = 8%.

Decision: **not worth the cost** under CLAUDE.md's lightweight criterion.
A `criu service` daemon adds:

- A new long-lived privileged process the controller has to manage.
- Failure handling (daemon dies → all in-flight dumps fail).
- Protobuf wire-protocol coupling (more patch surface for
  `--trust-parent` and any future CRIU options).
- ~250 lines of integration code.

For an 8% per-cycle win on the most-aggressive switching workload. The
RPC option remains in the CRIU patch (cheap to keep — five extra lines)
for anyone who wants to use it; the controller stays on the simpler
subprocess path.

Reverting this and moving on to the next item.

## Milestone 17 — SkyRL `BaseTextEnv` adapter ✓

`controller/treeenv/skyrl_adapter.py` exposes `TreeEnvBaseTextEnv` —
a duck-typed `BaseTextEnv` subclass that wraps the AEnv-compatible MCP
endpoint. A SkyRL-Gym trainer can now use TreeEnv without writing any
HTTP plumbing: it just instantiates `TreeEnvBaseTextEnv`, calls
`init()`/`step(action)`/`close()`, and the adapter routes every step
through `/env-instance/{id}/mcp tools/call`.

Default action parser supports three formats: JSON `{"tool": …, "args": …}`,
fenced ```` ```json ```` block, or bare string (treated as `command`
arg of the configured default tool). Override `parse_action`,
`format_tool_result`, and `compute_reward` for custom flavors.

We intentionally do **not** depend on `skyrl_gym` at import time —
`TreeEnvBaseTextEnv` duck-types the protocol so users without
SkyRL installed can still use the class standalone (or compose it
with `skyrl_gym.Env` via multiple inheritance).

### TreeEnv-only extension on top of SkyRL

`env.branch()` forks a sibling env-instance from the current snapshot
and copies the conversation history over. The sibling is independent
on the controller side (its own CRIU-restored process). Verified in
`tests/test_skyrl_adapter.py`:

```
parent env: export FOO=hello              → snap A
parent env: echo $FOO                     → "FOO is hello"
sibling = parent.branch()                 → forked from snap A
sibling: echo $FOO                        → "branch sees hello"
parent: export FOO=mutated                → parent's bash mutates
sibling: echo $FOO                        → "sibling still sees hello"  ✓
```

Same mechanism as `/v1/switch` underneath — `branch()` calls
`POST /env-instance {from_snapshot=current_leaf}` which CRIU-restores
the parent's captured process tree.

This closes the framework-integration loop: out-of-process trainers
(SkyRL, AReaL, anything using `BaseTextEnv`-shaped envs) can drive
TreeEnv as if it were any other env, with branching/snapshot as an
optional out-of-band capability that tree-search algorithms can
opt into.

## Milestone 18 — clean rebuild: PTY portal + `treeenv` CLI + non-root path retired ✓

Cleanup pass requested by the user: "remove the legacy files, put them to
`.legacy/` and rebuild the system with a clean and elegant implementation
with all our understanding so far. Keep the interaction portal simple and
intuitive. Like if I ask `/restore <sample_id>`, it restore the env and
directly return me the pty addr."

### What changed

1. **`.legacy/`** — moved the now-superseded files (older demos, the v0
   shell smoke, `_repl_client.py` non-root helper, `eval_full.py`,
   `eval_branching.py`) out of the active tree. `controller/tests/`
   keeps only `eval_aenv_multi.py` (benchmark of record) and
   `test_skyrl_adapter.py`. `.legacy/README.md` indexes what's there.

2. **`mechanism.py` non-root fallback retired.** Controller is launched
   as root by `scripts/run_controller.sh`; there's no other supported
   path. Dropped `_sudo()`, `_IS_ROOT` guards, `_sentinel_subproc()` and
   `_repl_client.py`. Everything is now a single straight code path:
   direct `subprocess.run(["criu", …])`, direct `os.kill`, direct
   `socket.connect("/proc/<pid>/root/tmp/<sock>")`. The
   `kill_pid_fast` / `kill_pid` duo collapsed to one `kill_pid` that
   uses `os.kill`. Net diff: -90 lines.

3. **PTY attach portal in the sentinel.** New listener inside the
   container at `/tmp/attach.sock`. On client connect, the sentinel
   forks `bash -i` on an `os.openpty()` pair (after symlinking
   `/dev/ptmx → pts/ptmx` to point at the container's `newinstance`
   devpts), and bridges bytes between the client socket and the pty
   master. Wire format: `0x00 + len + data` for keyboard input,
   `0x01 + rows + cols` for SIGWINCH-driven resize. Detach kills the
   bash and closes the pty.

   **Why lazy** (spawn-on-attach, not at sentinel boot): CRIU refuses
   to dump a process tree where the ctty's session and the pty master
   live in different sessions — and `pty.fork()` deliberately puts
   them there (so bash gets job control). The cure was to keep the
   pty out of the snapshot tree entirely between attach sessions:
   no pty open at dump time → no ctty conflict → snapshots stay
   incremental. Verified end-to-end by
   `controller/tests/test_attach_portal.py`: fresh env → attach +
   exec → set state via REPL → snapshot (12 KB, 59 ms — true
   incremental) → `/v1/restore` returns env_id+attach_path → state
   preserved → attach on restored env still works.

4. **Host-side stable attach path.** The controller publishes a
   per-env symlink at `/var/lib/treeenv/sockets/<env_id>.sock` →
   `/proc/<host_pid>/root/tmp/attach.sock`. Refreshed on
   create/branch/switch, removed on destroy. Callers never have to
   look up the host_pid.

5. **`POST /v1/restore` — the marquee one-liner.** Returns
   `{env_id, attach_path, host_pid}` so a CLI can pipe straight from
   a snapshot id into an interactive shell. Same plumbing as
   `POST /env-instance {from_snapshot: …}`, but the response shape
   foregrounds the attach path.

6. **`treeenv` CLI** at `controller/treeenv/cli.py` (entry point
   `scripts/treeenv`). One file, stdlib-only, talks to the controller
   over HTTP. Subcommands:
   - `up` — launch the controller (delegates to `run_controller.sh`)
   - `new [--bundle …]` — create a fresh env; prints `env_id ⇥ attach_path`
   - `restore <snap_id>` — restore from a snapshot; prints `env_id ⇥ attach_path`
   - `attach <env_id|path>` — interactive PTY session, Ctrl-] to detach
   - `exec <env_id> '<cmd>'` — one-shot shell via MCP `tools/call`
   - `py <env_id> '<code>'` — one-shot Python via MCP `tools/call`
   - `snap <env_id>` — take a snapshot
   - `switch <env_id> <snap>` — atomic dump+restore (`/v1/switch`)
   - `ls` — list env-instances (with LIVE marker)
   - `tree` — snapshot tree with KB and live-leaf markers
   - `rm <env_id>` — destroy a live env
   `--json` on any command emits the raw JSON for scripting.

### Result

```
$ scripts/treeenv new
env-3f5025f72017    /var/lib/treeenv/sockets/env-3f5025f72017.sock
$ scripts/treeenv py env-3f5025f72017 'import os; os.environ["X"]="hi"; print("set")'
set
$ scripts/treeenv snap env-3f5025f72017
snap-832e163fdca6
$ scripts/treeenv restore snap-832e163fdca6
env-26aa9f117a29    /var/lib/treeenv/sockets/env-26aa9f117a29.sock
$ scripts/treeenv py env-26aa9f117a29 'import os; print("survived:", os.environ.get("X"))'
survived: hi
```

Bench unchanged after the refactor — `eval_aenv_multi K=8 T=4`:
shell **4.41×** speedup / **4.29×** disk, python **3.23×** / **4.76×**.
All 16 leaf snapshots verified. No regressions in the hot path.

## Milestone 19 — `/v1/step`: the RL-rollout primitive + switch sub-step profiling ✓

### Why this exists

The access pattern TreeEnv actually serves: group-sampling RL (GRPO/RLOO)
samples G traces for one task. The **LLM generation** of all G is what's
parallel (batched on the inference server); each trace only needs the
*env* at the instants it emits a tool call, and those instants are
**staggered in wall-clock**. So the env's required throughput is the
aggregate tool-call rate, not G live containers — one base image,
time-multiplexed across branches via dump‖restore, serves the whole
group at G× the memory. *Exactly one env is resident at a time* is the
design, not a limitation.

The per-tool-call hot path used to be two round-trips (`/v1/switch` then
`/mcp tools/call`). `POST /v1/step` collapses it to one: it activates a
trace and runs its pending tool in a single call.

### `POST /v1/step`

Request `{to_snapshot, tool:{name,arguments}, from_env_id?, auto_snapshot=False, lazy_pages?}`:
1. **Activate the trace.** If `from_env_id` is a live env → `switch_env`
   (dump it ‖ restore `to_snapshot`); if absent → cold branch
   (`create_env(from_snapshot=…)`). A *stale* non-empty `from_env_id`
   now 400s, matching `/v1/switch` (was a silent cold-branch — caught in
   adversarial review).
2. **Run one tool** in leader mode (`auto_snapshot=False` default → the
   trace's dump is deferred to its next switch-away, overlapping the next
   restore).

Response carries `env_id`, this trace's `leaf_snapshot_id`,
`freed_leaf_snapshot_id` (the *previous* trace's newly-persisted resume
point — the trainer records this), the tool `result`, and timings. The
trainer's whole per-tool-call bookkeeping becomes: `leaves[prev] =
freed_leaf` on each step.

Verified by `controller/tests/test_step_rollout.py`: 3 traces (A,B,C)
interleaved `A B C A B C A B A` (4/3/2 turns) over a single base image,
each keeping a private counter in its Python interpreter. All three final
leaves restore to the correct isolated state (`A:4 B:3 C:2`) — proving
the branches never cross-contaminate across switches.

### Switch sub-step breakdown (the optimization map)

`Controller.switch_env` now logs the per-switch sub-step breakdown to the
server log on **every** switch (so it's recorded for offline analysis
regardless of endpoint; `/v1/switch` also still returns it as `phases`).
Mean over 8 interleaved switches (K=3 rollout):

| sub-step | mean (ms) | share |
|---|---:|---:|
| lock_acquire | 0.00 | ~0% |
| prep (resolve snaps/paths) | 0.13 | 0.2% |
| **parallel_dump_restore** | **58.8** | **99.2%** |
| clear_softdirty | 0.12 | 0.2% |
| sqlite_batched (3 rows, 1 commit) | 0.09 | 0.2% |
| kill_old | 0.01 | ~0% |
| **total in-lock** | **59.2** | |

Conclusion for future work: **the entire switch cost is CRIU dump‖restore;
all controller-side plumbing combined is <0.4 ms.** And wall ≈
max(dump≈58, restore≈55) — the parallelism already works. The only
remaining levers are CRIU-side latency (lazy-pages restore, smaller
RSS/images, page-server/warm cache), and they must cut dump *and* restore
together — shaving one alone just makes the other the new ceiling.
`/v1/step` round-trip mean ≈ 67 ms (switch ≈ 59 + exec ≈ 1 + HTTP),
hidden behind seconds of LLM generation.

No regression: `eval_aenv_multi` (shell, K=3 T=2) still PASS 3/3, and the
rollout test drives `switch_env` 8× per run with correct isolation.

## Milestone 20 — heavy-base scaling, the refcount-dirtying bug, and verified mechanics ✓

Pushed the base from a 7 MB toy to a realistic one (slow multi-second
init + large resident heap) and measured the whole picture. Several
findings, one of them a real bug we fixed.

### Heavy base numbers (init 4.2 s, RSS ~697 MB, full image 686 MB)

| operation | value | note |
|---|--:|---|
| cold init (what a restart recomputes) | **4220 ms** | build 2.5M-entry index + CPU warmup + 256 MB blob |
| full base dump | 381 ms | 686 MB image |
| restore-from-base (mean of 3) | **309 ms** | state verified intact |
| **cold re-init vs restore** | **14× faster to resume** | the multiplexing win, at scale |
| switch (dump‖restore) on heavy base | 296 ms | restore-dominated — scales with RSS (must page in 686 MB) |
| **per-turn delta** | **1.5 MB = 0.2% of base** | after the fix below |

So for a 686 MB base, G samples × T turns costs `686 MB + G·T·1.5 MB`
on disk, vs `G·T·686 MB` for full dumps. Switch latency now scales with
base RSS (eager restore faults every page) — `--lazy-pages` is the lever
to decouple restore latency from RSS for large bases (still unexercised).

### BUG FOUND + FIXED: `_serialize_ns` was dirtying the whole object heap

Symptom: a *no-op* turn on a base with a 1.2M-entry dict re-dumped
**174 MB (80% of base)** — the incremental advantage collapsed. Isolation
test (flat vs fragmented base, no-op delta):

| base | full | no-op delta (before) | (after fix) |
|---|--:|--:|--:|
| 256 MB flat `bytearray` | 262 MB | 0.8 MB (0.3%) | 0.8 MB |
| 64 × 4 MB chunk list | 262 MB | 1.0 MB (0.4%) | 0.9 MB |
| **1.2M-entry dict** | 219 MB | **174 MB (80%)** | **0.8 MB (0.4%)** |

Root cause (in our sentinel, *not* CRIU): after every `exec_python`,
`_serialize_ns` called `repr()` on every namespace variable. `repr()` of
a big **buffer** reads raw bytes (no writes). But `repr()` of a big
**container** does `Py_INCREF/DECREF` on every element → writes the
`ob_refcnt` word of every contained object → dirties ~the whole object
heap → CRIU soft-dirty re-dumps all of it. Fixed in `bundle/sentinel.py`:
strings are sliced before repr; containers with `len > 256` are summarized
(`<dict len=N>`) instead of walked. Dict no-op delta: **174 MB → 0.8 MB**.

General principle this exposes: incremental CRIU deltas are proportional
to *pages written*, and in CPython **reading-by-refcount writes** the
header word of every touched object. Keep hot paths (and the snapshot
machinery) from walking large object graphs, or deltas balloon regardless
of logical change.

### Restore latency: where it comes from, and `--lazy-pages` (measured)

Switch on the heavy base was ~296 ms vs ~60 ms on the 7 MB toy. The
difference is **eager page population**: `criu restore` copies the base's
entire RSS (page-cache → the new process's address space) and builds page
tables before returning. It's not disk-bound — the image is in page cache;
it's the RAM→RAM copy of the whole address space.

| restore mode | base | time | note |
|---|--:|--:|---|
| eager → fully populated | 7 MB | ~60 ms | ~all fixed CRIU fork/mount overhead |
| eager → fully populated | 371 MB | **183 ms** | overhead + populate ~370 MB |
| eager → fully populated | 686 MB | ~296 ms | scales ~linearly, ~2–2.8 GB/s |
| **lazy → resume** | 371 MB | **52 ms** | UFFD-register VMAs, pages fault on demand |
| lazy → first usable response | 371 MB | **+7 ms** | process is live and answering ~59 ms total |

So `--lazy-pages` makes restore-to-resume ~independent of base RSS
(~52 ms vs 183 ms eager). BUT — measured gate (`/tmp/lazy_incr.py`) — it
is **NOT usable for the re-checkpoint loop**: UFFD background fill-in marks
faulted pages **soft-dirty**, so the first incremental dump after a lazy
restore re-dumps ~the whole base (no-op turn → **286.8 MB delta**, vs
1.5 MB on the eager path). Lazy resume is fast but it poisons the next
delta. Verified negative result; do not use lazy for switch/branch.

**Where lazy-pages IS a win: restore-then-discard.** Terminal restores
that never re-checkpoint — `verify_leaves` (restore→check→delete), a
sample's final turn, read-only `attach` inspection — pay ~52 ms resume
instead of ~300 ms eager with no downside. That's the only place to wire
it. Caveat on "keep the base image in memory": the image is already in
page cache (RAM); eager restore still must COPY those pages into the new
process's address space (~2.3 GB/s) — caching doesn't remove the copy.
The only ways to avoid the copy are CoW sharing: lazy fault-in (poisons
deltas, above) or **fork from a live template** (near-instant CoW, but
only applies to branching from a resident base, not resuming an arbitrary
node).

### Restore-latency optimization roadmap (web research, sourced)

Asked "can we beat the ~296 ms eager restore / push to the hardware limit?"
Two research sweeps (CRIU internals + prior art) converged:

- **Eager ~296 ms is near the stock-CRIU floor.** Restore copies pages
  (no MAP_PRIVATE-of-image mode), anon restore is single-threaded in
  mainline (only GPU restore is parallel), and images are already warm in
  page cache — so it's a RAM→RAM copy bound, not I/O.
- **Lazy + incremental cannot coexist on stock CRIU** (we measured it; the
  cause is fundamental): `UFFDIO_COPY` writes each faulted page →
  soft-dirty → next dump is full. No flag suppresses it. The real fix is
  switching dirty-tracking from soft-dirty to **uffd-wp / `PAGEMAP_SCAN`**
  (CRIU issue #2604) — not in 4.0, needs a patch.
- **`criu-image-streamer`** (Two Sigma): pipes + `splice()` + sharded
  parallelism; big win only when images aren't page-cache-warm — marginal
  for our local warm case.
- **The real lever for branch-from-base: fork-from-warm-template (COW).**
  Catalyzer `sfork` (<1 ms) and especially **TClone** (MLSys/WukLab:
  extended CRIU + kernel cross-container COW — a branch is "runnable purely
  by COW sharing, without copying a single page on the critical path";
  3.7 s vs CRIU 12.8 s/branch on a 9 GB workload). Stock CRIU only does
  COW *within* one restored tree, not across isolated branches, so this
  needs a CRIU+kernel patch — documented as the path, not a quick win.
- **REAP/FaaSnap working-set record-and-async-prefetch** beats both eager
  and naive-lazy for restore-then-discard, but the soft-dirty issue still
  blocks it for the re-checkpoint loop.

Prior art: **"Fork, Explore, Commit"** (arXiv 2602.08199) is essentially
TreeEnv (CRIU + COW-FS branch/explore/commit for agents); BranchFS does
sub-350 µs branch creation. Mainstream RL infra (verl AgentLoop, AReaL,
SkyRL) still cold-resets a container per episode — the wedge TreeEnv
exploits is unoccupied. **Practical takeaways adopted:** keep lazy only
for restore-then-discard (verify/terminal/attach); per-branch FS via CoW
(below); fork-template + uffd-wp dirty tracking are the documented next
latency levers (patch-level work).

### Filesystem isolation gate — btrfs subvolume per branch (PASSED)

overlayfs is **blocked in this dev container** (the host `/` is itself
overlayfs; `overlay`-on-`overlay` upperdir is rejected by the kernel).
Pivoted to the CRIU-friendlier path (confirmed by both an empirical probe
and a research sweep of CRIU/overlay issues): **a plain-dir rootfs that
sits on a btrfs subvolume.** CRIU sees one ordinary root mount (no overlay
mountinfo parsing, none of the overlay C/R failure modes); CoW comes from
`btrfs subvolume snapshot` (O(1), shares extents, `btrfs send` for
migration later). Gate probe (loopback btrfs pool):

- `runc run` on a btrfs-subvolume rootfs ✓
- `criu dump` rc=0, `criu restore` rc=0, restored process sees its file ✓
- branch B (fresh `subvolume snapshot` of base) does **not** see branch A's
  `/root` write ✓ — real per-branch isolation

This is M21's mechanism; integrating per-env subvolumes into the
controller is the next slice.

### Verified mechanics (answering open design questions)

- **Incremental = delta from the immediate parent, not from base.** Each
  node stores only pages dirtied since its parent dump (`--prev-images-dir`
  + soft-dirty); per-turn deltas are ~constant, not growing.
- **Restoration is ONE `criu restore` call** that walks the parent chain
  via **relative** `parent` symlinks. Latency is **flat with chain depth**
  (depth 1/4/8 → 59/55/55 ms on the toy). Requires the whole ancestor
  chain on disk (the `delete_snapshot` guard already protects ancestors).
- **Filesystem is NOT isolated or versioned (yet).** CRIU snapshots the
  *process*, not the rootfs. Measured: branch Y reads a file branch X
  wrote to `/root` (shared on-disk bundle rootfs); only `/tmp` (per-
  container tmpfs) is isolated. This is the next milestone (M21).
- **Branch migration is feasible — PoC passed.** Because parent links are
  relative, a node's image chain is *relocatable*: copied a sample's chain
  to a different directory (standing in for another VM's disk) and CRIU-
  restored from the copy → state intact, 51 ms. A 1.5 MB delta transfers
  in ~1 ms (10 GbE) / ~12 ms (1 GbE). The base must be resident on the
  target; the FS is the real gating factor for migration, not the memory
  image. Requires identical kernel/CRIU/bundle on both VMs.

## Milestone 21 — per-branch filesystem isolation, integrated + optimized ✓

Closed the M18-outstanding #1 gap (CRIU snapshots the process, not the
rootfs). `controller/treeenv/fspool.py` (`FsPool`) backs each env with its
own writable rootfs as a **btrfs subvolume** CoW-snapshotted from a shared
base; each node's rootfs is captured as a read-only FS layer
(`fs/<snap_id>`) alongside its CRIU dump, so restoring a snapshot brings
back that node's exact files. Wired into the controller (default ON, with
graceful fallback to the shared rootfs if no btrfs pool is available).

Why btrfs and not overlayfs: this dev host's `/` is itself overlayfs and
the kernel rejects overlay-on-overlay; a btrfs *subvolume* is a plain dir
to CRIU (no overlay mountinfo parsing — none of the overlay C/R failure
modes). Validated against the research caveat that CRIU "doesn't support
btrfs" — our probe + tests pass dump/restore on a subvol rootfs for our
config.

Verified — `test_fspool.py` (module) and `test_fs_isolation_api.py`
(through the API), both PASS:
- a sibling branch does NOT see another branch's `/etc` write;
- restoring a snapshot brings back that node's file;
- a restored branch's mutation does not leak into the snapshot's lineage
  (CoW). No regression: `eval_aenv_multi` PASS both tasks; step-rollout +
  attach-portal PASS.

### Environment quirks solved (so it actually runs here)
- **Loop exhaustion:** container has `max_loop=8` while the host holds
  loop0..28 (snapd), so `losetup --find` (auto-create) ENOENTs. `FsPool`
  attaches to a free *existing* loop node and reclaims its own stale loops.
- **overlay-on-overlay** blocked → btrfs loopback pool instead.

### Switch-path cost + optimization
btrfs ops on the loopback pool, micro-measured: snapshot ~13 ms (inherent
commit), `mv` ~1 ms, delete ~1 ms, **`property set ro` ~12 ms** (commit).
Optimizations: (1) reclaim a dying env's subvol as the node's FS layer via
`mv` (no ro-set, no snapshot+delete) — `kill_old` 18→4 ms; (2) run the
incoming env's provision snapshot inside the restore thread to overlap
`dump_old` — `prep` 18→0.1 ms. Switch `total_inside_lock`: 100→88 ms. The
residual ~29 ms over pure CRIU (59 ms) is the provision snapshot commit +
dump/restore/snapshot I/O contention on the loopback-over-overlay image —
an environment artifact (btrfs commits are far cheaper on a real disk).

## Milestone 22 — chain-depth & delta-size scaling (no runaway) ✓

Worry: does switch get "slower and slower" as the incremental chain deepens
(depth 100+) or as per-turn deltas grow? Measured (`/tmp/depth_scaling.py`,
120 MB base):

**Depth 1 → 120:**
- per-turn **dump**: flat ~70 ms / ~1.6 MB at every depth (softdirty is vs
  the one immediate parent → depth-independent).
- **restore**: essentially flat — 122 ms @ depth 1, 132 ms @ depth 120
  (~0.08 ms/level chain-walk creep). CRIU reads the pagemap index, not all
  ancestor images linearly.

**Delta-size sweep (1→128 MB touched in one turn):** restore is flat
~130 ms regardless of delta (it's **RSS-bound, not delta-bound**). dump
grows only with *that turn's* delta (1 MB→61 ms, 16 MB→73 ms, 64 MB→150 ms)
and does NOT accumulate across turns. (A turn that dirties a large fraction
of RSS can trigger a CRIU full-dump fallback — proportional to that turn's
change; agent turns touch small working sets, so this doesn't bite.)

**Why it's depth-independent (decoded from the real CRIU images).** Every
node's `pagemap-*.img` enumerates the *full* address space (~12 248 pages
in ~300 intervals, a ~5 KB file), flagging each interval `PE_PRESENT`
(data is in this node's `pages-1.img`) or `PE_PARENT` (data is in an
ancestor). A delta physically stores ONLY its changed pages — delta1's
`PE_PRESENT` count (276 pages) equals its `pages-1.img` (1.1 MB) exactly;
the other 46 MB is 11 972 `PE_PARENT` pointers, not copied data. So:
- **restore reads each live page exactly once** from whichever image holds
  its latest `PE_PRESENT` copy → total page-data read = RSS, NOT Σ(deltas).
  A page overwritten 100× is read once. The accumulated deltas grow *disk*,
  never the restore read set.
- the only depth-dependent work is walking ancestor *pagemap indices*
  (~5 KB each) to resolve `PE_PARENT` ranges → the measured ~0.08 ms/level.

So `restore ≈ O(RSS)` [dominant, depth-independent] `+ O(depth · 5KB)`
[the creep]. Cost tracks the live memory footprint, not chain length or
cumulative delta volume.

**What counts as a "touch" (read vs write), measured.** The delta is driven
by the kernel soft-dirty bit = set on page *write*, not read. On a base of a
200 MB flat buffer + a 1 M-entry dict:

| tool-call pattern | delta | restore_ms |
|---|--:|--:|
| READ all 200 MB of the flat buffer | **0.9 MB** | 183 |
| READ the 1 M-entry dict (no mutation) | **92.8 MB** | 188 |
| WRITE 1 MB | 3.0 MB | 185 |
| WRITE 150 MB | 150.9 MB | 184 |

- read-heavy over **flat data is free** (reading doesn't dirty);
- **CPython gotcha**: reading a Python *object* writes its refcount header
  (`Py_INCREF`/`DECREF`), so iterating a big object graph dirties it even
  with no logical mutation (92.8 MB). Flat buffers (`bytearray`/`array`/
  `mmap`/numpy) read without dirtying. → keep heavy read-mostly state in
  flat buffers, not giant dicts (also why the `_serialize_ns` fix mattered).
- write-heavy → delta proportional to bytes written, **capped at RSS** (a
  turn can dirty at most every page it owns → worst case = a full dump).
- **restore is RSS-bound regardless of delta** — ~185 ms for all four,
  including the 150 MB-delta turn. A big delta inflates that turn's *dump*
  and *disk*, never the restore of its node.

**Conclusion:** switch latency = f(base RSS) + f(this turn's delta); it is
**constant in chain depth** — no runaway. Per-turn dump ∈ [tiny, full-dump];
restore = O(RSS) always. Restore scales with base RSS
(125 ms@120 MB, 296 ms@686 MB), fixed per base (the lazy/fork-template
lever, already documented). The only thing depth grows is on-disk bytes
(base + N·delta); periodic chain consolidation (a full dump every K turns)
would bound disk for very long (hundreds-of-turns) trajectories — not
needed for latency, available if disk matters. At extreme depth (1000+)
the ~0.08 ms/level creep would motivate the same re-base.

## Milestone 23 — Search-R1 env on TreeEnv vs naive (real-world workload) ✓

Built a faithful mini **Search-R1** env (`controller/tests/eval_searchr1.py`,
pure stdlib, offline) to validate TreeEnv on a real agentic-RL workload:
- protocol matches Search-R1: policy emits `<search>q</search>`, env returns
  `<information>top-k</information>`, final `<answer>…</answer>` scored by
  exact-match on `normalize_answer` (drop articles, lowercase, strip punct).
- retrieval is a hand-rolled **Okapi BM25** (k1=1.5, b=0.75) over a generated
  factual corpus — building the inverted index is the **heavy one-time init**
  (the canonical expensive step the real env's retriever load represents).
- deterministic retrieval-driven policy (we measure env machinery +
  amortization, not LLM skill); EM=1.00 confirms retrieval correctness.

The comparison is the thesis in one number — does TreeEnv amortize the
index build across rollouts?

| mode | wall (K=8, T=3) | index build | branch/restore | EM | verified |
|---|--:|--:|--:|--:|--:|
| naive (rebuild/episode) | 37.4 s | **8× = 31.3 s** | — | 1.00 | 8/8 |
| **treeenv** (build once, branch) | **10.4 s** | **1× = 4.0 s** | 267 ms | 1.00 | 8/8 |

**3.62× faster at K=8, identical correctness.** Because restore is constant
in K and chain depth (M22), the speedup grows with the sample count toward
the asymptote `index_build / restore ≈ 3909/267 ≈ 14×`. This is exactly the
M-workers-serve-N≫M-trajectories win, on a real env shape: naive RL infra
(verl/AReaL/SkyRL) cold-resets a container — and re-pays the retriever/index
load — every episode; TreeEnv pays it once and CRIU-restores a branch per
rollout.

## Milestone 24 — async-dump vs warm-cache: where the latency actually is ✓

Q: can the next turn start before the outgoing dump finishes (async dump)?
Should we keep state in memory and serialize to disk in the background?

**Async dump gives ~nothing — the dump is already hidden (measured).** Dump
and restore run concurrently in a switch; `parallel_wall ≈ max(dump_old,
restore_new)`. Since a turn's delta is capped at RSS and restore is also
RSS-bound, `dump_old ≤ restore_new` essentially always:

| outgoing last turn | dump_old | restore_new | parallel_wall |
|---|--:|--:|--:|
| normal (tiny) | 61 | 129 | 150 |
| write 50 MB | 88 | 135 | 156 |
| write 150 MB | 142 | 137 | 158 |
| write ALL 200 MB (full RSS) | 158 | 131 | 158 |

Even rewriting 100% of RSS in one turn, the switch is only +27 ms over the
restore-only floor; normal turns hide the dump completely. So the next call
already waits on the *restore*, not the dump — backgrounding the dump saves
≤27 ms worst-case, 0 normally. Not worth the concurrency complexity.

**The real critical-path cost is `restore_new` (~130 ms, RSS-bound); the
only way to skip it is to keep the process resident.**
- Two close calls on the SAME rollout → already zero-disk: env stays live
  in leader mode, next call via `/mcp` is ~2 ms (no CRIU). `/v1/step` is
  only for activating a *different* trace.
- Two close calls on DIFFERENT rollouts → restore is unavoidable unless
  those envs are kept warm: a **live-env cache of M resident slots**
  ("M workers serving N≫M rollouts"). Warm hit skips the ~130 ms restore
  (→ ~2 ms); eviction dumps in the background (the one place async-dump
  truly helps — eviction doesn't block a waiting call). Trade-off:
  M·RSS resident memory, payoff gated by tool-call temporal locality
  (low under strict round-robin over N≫M; high when calls burst). A
  weighable knob (M), not a free win — left as an opt-in design.

## Milestone 25 — warm pool: A↔B ping-pong without the disk round-trip ✓

The switch-back case (A finishes turn 3, B finishes turn 2, switch back to
A) has high locality: A was just live. Killing A and restoring it from disk
is ~150 ms; keeping A's process resident makes switch-back a ~1 ms route.

Measured prize (A↔B ping-pong, 200 MB base): **warm route 1.2 ms vs cold
switch 157 ms (~130×)**, with independent state preserved. The controller
already holds multiple envs resident, so this is a *policy*, not a
rearchitecture.

**`FsPool`-style warm pool** (`Controller(warm_slots=M)`, default 8):
- `rollouts: rid → Rollout` (WARM = process resident, env_id set; COLD =
  only a snapshot). `pool_activate(rid)`:
  - warm hit → return its env_id (~0 ms, no CRIU);
  - cold → `create_env(from_snapshot)`, evicting the LRU resident rollout
    first (dump→snapshot→kill) if the pool is full.
- `POST /v1/pool_step {rollout_id, tool, base_snapshot}` = activate + run one
  tool. Eviction's dump is incremental (cheap) and only fires on a miss.

Verified (`test_warm_pool.py`, both modes PASS):
- warm_slots=8: A↔B ping-pong → **8/8 warm hits, ~0 ms activate**, per-rollout
  state independent (A:4, B:4).
- warm_slots=1 (forces evict each hop): 8 cold restores (~330 ms), and
  **per-rollout state survives every evict→restore** (A:4, B:4) — the disk
  round-trip is correct, just slower.

So the warm pool turns switch-back from a ~150 ms disk restore into a ~1 ms
route when the rollout is resident; misses fall back to the (correct,
RSS-bound) restore. Trade-off: M·RSS resident memory; M and eviction policy
are the knobs to size against the trainer's tool-call locality. No eval
regression (default warm_slots=8 is inert unless `/v1/pool_step` is used).

**Adversarial review (workflow) → 4 single-driver bugs fixed + concurrency
hardened.** (1) `warm_slots≤0` IndexError → clamp to ≥1; (2) eviction
`snapshot()`-then-`destroy_env()` corrupted the warm pointer on a destroy
failure → transition to COLD *before* destroy; (3) an env destroyed
out-of-band left a "warm" pointer at a dead PID → warm-hit liveness check +
`destroy_env` self-heal (`_demote_rollout_for_env`) + `_warm_order` tombstone
pruning; (4) eviction fired *before* request validation → validate first.
Concurrency: a `_pool_lock` serializes pool bookkeeping/eviction and
activated rollouts are PINNED (non-evictable) until their tool dispatch
finishes (`pool_release`), so a concurrent activation can't evict an env
mid-dispatch. Verified: 60 concurrent `/v1/pool_step` across 4 rids at
warm_slots=2 → 0 errors, every rollout's counter exact
(`probe_warm_concurrent.py`).

## Milestone 26 — gym-agnostic: a second, different-shaped env (SWE coding) ✓

TreeEnv is a snapshot/restore + tool-routing substrate; it knows nothing
about a specific gym. Extending to a new agent gym is two small pieces:
1. **The env** — express the gym's tools+reward as Python loaded into the
   sentinel (`@register_tool` / `exec_python`), or an OCI bundle for non-
   Python envs. No controller change — the *same* bundle already served the
   mini-terminal, Search-R1, and now a SWE env, just by sending code.
2. **The adapter** — a thin shim mapping the framework's `step(action) →
   obs/reward` onto tool calls. Already have the SkyRL `BaseTextEnv` adapter
   (`skyrl_adapter.py`) + AEnv MCP (`tools/call`); verl-tool / OpenEnv /
   `gym.Env` are the same ~50-line shape.

To prove breadth beyond the retrieval/QA shape (Search-R1, M23), built a
**SWE-bench / SkyRL-coding-style** env (`controller/tests/eval_swe.py`):
the expensive init is a repo checkout + warming the import graph; turns
**mutate the filesystem** (`edit_file`) so it depends on per-branch FS
isolation (M21); reward = the test suite passes (execution reward). Pure
stdlib + offline (`unittest`, no pip/network).

Result (8000-module repo, K=8):

| mode | wall | repo build | fixed | FS isolation |
|---|--:|--:|--:|---|
| naive (rebuild per episode) | 19.7 s | 8× (~2.0 s ea) | 8/8 | — |
| **treeenv** (build once, branch) | **4.3 s** | **1× (2.1 s)** | 8/8 | A edit→PASS, **B sibling→FAIL** |

**4.60× faster, identical correctness, and edits are isolated** — a sibling
branch that didn't apply the fix still fails, confirming the M21 FS work in
a real file-mutating gym. Two gyms of different shapes (retrieval QA +
coding) now run on the unchanged controller; the win is the same
amortize-the-heavy-init-across-rollouts thesis.

## Outstanding work

1. **Per-branch filesystem isolation — DONE (M21).** btrfs subvolume per
   branch, integrated into the controller (default on), verified. Possible
   follow-ups: `btrfs send` deltas for migration (#3); periodic GC of
   leaked `live/` subvols across controller restarts; faster commits on a
   real disk (loopback-over-overlay adds ~13 ms/snapshot here).
2. **`--lazy-pages` is a dead end for the re-checkpoint loop (MEASURED).**
   UFFD fill marks pages soft-dirty → next incremental dump is full. Only
   usable for restore-then-discard (verify/terminal/attach). To make
   restore fast AND keep small deltas needs the uffd-wp/`PAGEMAP_SCAN`
   dirty-tracking patch (CRIU #2604) or TClone-style cross-container COW —
   both patch-level. Eager ~296 ms is near the stock-CRIU floor.
3. **Branch migration across VMs (designed + PoC'd, M20).** Build the
   export/import primitive on top of the proven relocatable chain; pair
   with the FS layer's CoW-delta (e.g. `btrfs send`) for the file side.
4. **runc state recreation.** A direct-CRIU restore doesn't repopulate
   `/run/runc/<id>/state.json`, so `runc exec`/`delete` don't work on
   restored containers (we use `nsenter`/`os.kill` instead). Snapshot
   `state.json` alongside the dump and rewrite on restore, or keep the
   nsenter path.
5. **Upstream `--trust-parent`** to criu-dev.
6. **Orchestrator + multi-worker scaffolding** — the M-VM scheduler that
   places a sample's next turn on any free worker (depends on #1+#3).
7. **Warm-pool snapshot/FS-chain GC (M25 review #8).** Every eviction dump +
   cold-restore mints a new snapshot + fs layer that the warm-pool path never
   reclaims, so long A↔B ping-pong grows on-disk bytes unbounded. Bound it
   with periodic per-rollout chain consolidation (full dump → `delete_snapshot`
   the now-unreferenced intermediate ancestors) — the M22 re-base idea applied
   per rollout. Not a correctness bug; disk only.

## Milestone 27 — text2sql gym: a third gym shape; CRIU preserves a C-extension's heap ✓

A third gym shape (after retrieval/QA and code-editing): SkyRL-style
text2sql. The agent emits `<sql>`, the env runs it against a DB; the final
answer is scored by result-set equality vs the gold query (SkyRL's frozenset
compare). To make it a TreeEnv showcase the DB is **in-memory** (sqlite3
`:memory:`) — it must be built each fresh process, so building + indexing a
large DB is the amortizable init (a file DB opens in microseconds, nothing
to amortize). This also stress-tests CRIU on a **C-extension's internal
state**: the entire in-memory SQLite (B-trees + page cache) lives in the
sentinel heap, so a correct restore must bring the queryable DB back.

Verified directly: build a 20 000-row `:memory:` table, snapshot, restore →
the restored env queries `SELECT count(*),sum(x)` → **(20000, 199990000)**,
exactly right. So CRIU preserves the live SQLite across restore.

`controller/tests/eval_sql.py` (users=20k, orders=300k, K=6, T=2):

| mode | wall | DB build | reward | verified |
|---|--:|--:|--:|--:|
| naive (build+index per episode) | 5.79 s | 6× (~636 ms ea) | 1.00 | 6/6 |
| **treeenv** (build once, branch) | **2.37 s** | **1× (629 ms)** | 1.00 | 6/6 |

**2.44× at K=6**, identical correctness; speedup grows with K toward
`build/restore ≈ 636/162 ≈ 3.9×`. Needed `libsqlite3.so.0` in the bundle
(added to `setup_bundle.sh`). Three gyms of different shapes (retrieval QA,
coding, SQL) now run on the unchanged controller.

## Milestone 28 — warm-pool end-to-end throughput (locality-dependent) ✓

Wired a real gym (80 MB base, restore-bound) through `/v1/pool_step` under
two schedules × warm_slots M, measuring throughput (`eval_warmpool.py`).
G=6 rollouts × T=6 calls = 36 calls; M=1 ≈ no pool, M=G = all resident.

| schedule | M=1 | M=3 (<G) | M=6 (=G) |
|---|--|--|--|
| round_robin (working set=G) | 3.5 calls/s, 0% hit | 3.8, 0% | **31.0, 83% → 8.7×** |
| hot_set (1/3 hot, 70% of calls) | 5.3, 31% | **18.5, 78% → 3.5×** | 30.7, 83% |

The pool converts ~279 ms cold restores into ~1 ms warm routes:
- **with locality (hot_set), even M<G captures the hot subset** → 3.5× at M=3;
- **without locality (round_robin) you need M=G** (8.7×); M<G **thrashes**
  (LRU evicts each rollout before its reuse) → ~no benefit.

So the warm pool is a memory-for-throughput trade whose payoff is set by
the trainer's tool-call locality and how M compares to the working set —
the knob behaves exactly as the M24/M25 analysis predicted, now measured
end-to-end on a real gym.

## Milestone 29 — the honest baseline: TreeEnv vs N parallel containers ✓

The simple tasks (M23/26/27) compared against *naive sequential rebuild*,
which flatters TreeEnv. The real production baseline is **N concurrently-
live containers**, and for a LIGHT per-rollout footprint they fit in RAM and
run with zero switch cost — TreeEnv adds nothing. TreeEnv's *unconditional*
value is MEMORY: serve N≫M trajectories in M·R resident bytes vs N·R.

`eval_parallel_vs_treeenv.py` makes the baseline FAIR — both share the base
init (parallel does N restores from ONE snapshot, not N rebuilds) — so it
isolates the memory axis. Each rollout holds R MB (stand-in for a loaded
model / big index / large heap). R=400 MB, N=12, M=3:

| | N=12 live (parallel) | TreeEnv M=3 |
|---|--:|--:|
| **peak RSS** | **4.78 GB** (N·R) | **1.20 GB** (M·R) — **4× less** |
| wall | 3.91 s | 9.65 s |

- **Memory (unconditional win):** TreeEnv caps at M·R; parallel grows N·R.
  In a 14 GB budget @ 400 MB/rollout, N-parallel serves ~35 rollouts then
  OOMs; TreeEnv serves ANY N at ~1.2 GB (rest live as on-disk snapshots).

  Measured at GB-class (R=1 GB, the regime that matters): N=8 parallel =
  **7.87 GB** (a 12-rollout batch OOMs a 12 GB box at ~12 live); TreeEnv
  M=2 = **1.98 GB**, serving any N. wall 6.4 s (parallel) vs 11 s (TreeEnv,
  M<N round-robin + single-controller serialization) — memory is the win,
  wall is the cost.
- **Wall (the cost):** TreeEnv is slower here — round-robin with M<N is
  LRU-pessimal (every call a restore) AND the single-controller serializes
  CRIU ops (a real M-VM deployment parallelizes restores across workers).
  With locality or M≈working-set, wall is competitive (M28); the memory win
  always holds.

**Two distinct TreeEnv advantages, stated honestly:**
1. *vs naive rebuild-per-episode* — init amortization (2.4–4.6×, M23/26/27).
   A SMART parallel baseline that restores from a prebuilt image also gets
   this, so it's not unique to TreeEnv.
2. *vs smart all-live parallel* — **memory**: M·R vs N·R, growing with N.
   This is the real thesis and is unconditional (M29).

**When to use what:** light per-rollout RSS and N·R ≤ RAM → just run N
parallel (free, faster). Heavy RSS or large N where N·R > RAM → TreeEnv
(or a hybrid: M live workers, each multiplexing N/M rollouts, paying
restore latency only on warm-pool misses). The simple tasks so far live in
the first regime — the next step (M30?) is a genuinely heavy/long agentic
task (GB-class working set, many turns) where N-parallel is infeasible and
TreeEnv's memory multiplexing is the enabling capability, not a nicety.

### Reality check — are the demo gyms even heavy enough? (measured)

Per-rollout resident set of the three gyms (VmRSS after init):

| gym | per-rollout RSS | N-parallel that fit in 14 GB |
|---|--:|--:|
| search (120k docs) | 232 MB | ~61 |
| SWE (8k modules) | 29 MB | ~493 |
| SQL (600k rows) | 40 MB | ~354 |

So all three are LIGHT — a normal RL batch (16–64 rollouts) fits as N live
containers with room to spare. **For these tasks N-parallel is free and
TreeEnv's multiplexing is unnecessary** (confirming the critique). TreeEnv's
memory win is the *enabling* capability only at **GB-class** per-rollout
footprints: a coding agent with a language server + build tree + loaded
model, a browser / computer-use agent (~0.5–1 GB/instance), or large
dense-index RAG. At R≈1.5 GB a 64-rollout batch needs ~96 GB to keep live —
infeasible — while TreeEnv at M=4 needs ~6 GB. **That heavy/long-horizon
regime is the next task to build** (M30): a genuinely GB-class agent where
all-live parallel is impossible, so TreeEnv isn't an optimization but the
thing that makes the batch runnable at all. Init-amortization (M23/26/27)
and FS isolation (M21/26) are bonuses on top; the load-bearing claim is
memory multiplexing on heavy envs.

## Milestone 30 — GB-class data agent + per-turn breakdown: tool-call latency is unaffected ✓

Task (a): a heavy, real, restore-friendly agent — an in-memory SQLite of
8M orders + indexes (~0.6 GB resident; 21 s to build+index = the amortized
init; `PRAGMA temp_store=MEMORY` so the index sort doesn't spill to the
64 MB /tmp tmpfs). Each turn runs a real JOIN+SUM aggregate (~640 ms — the
"tool call"). Driven through `/v1/pool_step`, `eval_per_turn.py` splits each
turn into `activate_ms` (warm route / cold restore — the TreeEnv cost) and
`exec_ms` (the query — must be invariant).

Per the motivation: in real RL the model generates for seconds between
tool calls, so the metric that matters is per-tool-call latency, and the
switch is paid in the gap. Result (G=4, T=3):

| | warm (resident) | cold (restore) |
|---|--:|--:|
| **exec/query (tool call)** | **641 ms** | **684 ms** — identical |
| activate (switch) | **0.01 ms** | ~942 ms |

- **exec is the same warm vs cold → TreeEnv never touches the tool path.**
  The tool call costs exactly what it would in a dedicated container.
- The only TreeEnv cost is `activate`: ~0 for a resident rollout; ~0.9 s to
  restore a cold ~0.6 GB env. It is paid BETWEEN turns. With ~8 s of
  generation/turn, that restore is ~8× smaller than the gap — overlap it
  (prefetch the next rollout during the current generation) and the agent's
  perceived tool-call latency stays ≈ exec.

So the answer to "are we affecting tool-call latency?" is **no**: the tool
call (exec) is unaffected; the switch is an inter-turn cost that hides in
the generation gap. Realizing the overlap is the next feature — async
prefetch: restore the rollout whose tool call is coming while others
generate (REAP/FaaSnap-style, M20 research). The per-turn instrumentation
(activate vs exec on every `/v1/pool_step`) is what a scheduler would use to
decide when to prefetch.

## Milestone 31 — what the wall-clock gap vs parallel actually IS (restore COUNT, not cost) ✓

M29 left TreeEnv ~1.7× slower in raw wall (11.07 s vs 6.40 s, R=1000/N=8/M=2).
`probe_restore_bottleneck.py` decomposes that gap by fixing N=8, T=3, R=300 MB
and sweeping the warm-pool size M, counting cold restores (misses) vs warm
hits per step:

| M | wall | #cold | #warm | hit% | Σcold_act | exec |
|--:|--:|--:|--:|--:|--:|--:|
| parallel(N=8) | 2.32 s | 8 (once) | — | — | 2.26 s bringup | 0.03 s |
| 1 | 9.07 s | 24 | 0 | 0% | 9.01 s | 0.03 s |
| 2 | 9.74 s | 24 | 0 | 0% | 9.68 s | 0.03 s |
| 4 | 9.29 s | 24 | 0 | 0% | 9.23 s | 0.03 s |
| 8 (=N) | 2.31 s | 8 | 16 | 67% | 2.27 s | 0.01 s |

The bottleneck is **the number of CRIU restores, not their cost** — per-restore
latency is identical for both (parallel 283 ms, treeenv 284–403 ms; both are
one RSS-bound restore, both serialized through the single global CRIU lock).
Three compounding terms:
1. **wall ≈ Σ(cold restores)**, exec is ~0 → TreeEnv's wall is *all* restore time.
2. **Miss count** = N×T at M<N, dropping to N (first round only) at M=N. Note
   M=4 still gives **0% hit**: round-robin access over a working set of 8 is the
   *worst case* for LRU — by the time you revisit r0 it's been evicted. So the
   crossover under this access pattern is sharp (M must reach N), and at M=N
   TreeEnv *is* the parallel case (2.31 ≈ 2.32 s).
3. **Serialization**: misses can't overlap (global CRIU lock) → wall = Σ, not max.
   Parallel's bringup is serialized too (8×283 ms = 2.26 s) but paid once; TreeEnv
   re-pays per turn, so the gap **grows with T** (parallel amortizes bringup over
   all turns for free; TreeEnv re-restores every turn it isn't resident).

Crucially this is all measured with **zero generation gap** (back-to-back
`N+=1` turns), which exposes raw restore time as pure overhead. With M30's
realistic multi-second gap the ~283 ms restore fits inside it; the wall-clock
"loss" is not the real-RL metric (per-tool-call latency is — M30). Levers:
raise M (memory↔latency knob), access-order-aware/Belady eviction instead of
LRU (kills the round-robin thrash), **async prefetch** during the gen gap (the
capstone), and — for the bringup/miss burst specifically — lifting independent
restores out of the single global lock so they overlap (bounded by memory
bandwidth: N×R bytes must still be faulted in).

## Milestone 32 — what the REAL access pattern is (driven by real agent traces) ✓

Two of M31's proposed levers — async prefetch and access-order-aware eviction —
both assume something about *when/which* tool call comes next. To test that
against reality we pulled real long-horizon agent traces and measured the
access pattern instead of assuming round-robin. Source:
`AxT-dev/swe-agent-lm-32b-r2e-gym-trajectories` (HF) — the one trajectory
dataset of 39 surveyed that records **per-turn** generation time + completion
tokens (most record neither). `analyze_axt_traces.py` parsed a 60 MB / 58-traj
head of the ctx131072 split; `sim_warmpool_replay.py` replays N rollouts (real
per-turn `llm_exec_time` as the inter-arrival gap, real horizons) against an
M-slot warm pool under several eviction policies. Findings:

- **Horizons are long** (median 19.5 agent steps, mean 23.7, max 77; 50% ≥20).
  The per-turn re-restore penalty (M31) compounds over many turns.
- **The regime is generation-bound**: per-turn gen gap p50=2.2 s / mean=4.9 s /
  p90=12.6 s, while the tool-call exec is p50=0.12 s. **100% of turns have a
  gen gap ≥ a 0.6 s restore; 99% ≥ 0.9 s.** Restore ≪ gap ≪ never-touches-exec.
- **Arrivals are ~memoryless**: lag-1 autocorrelation of turn duration = −0.17
  (≈0, mildly mean-reverting) → you cannot predict the next caller → **async
  prefetch and any recency heuristic have nothing to bite on**. Confirmed in
  sim: LRU ≈ RANDOM ≈ FIFO at every M (e.g. N=32, M=8: 32.7/33.9/34.6%).
- **But the oracle is far better** (Belady 59.4% at M=8) — the structure is in
  the *future* (who terminates, who's mid-long-turn), not the past. The one
  piece that's **runtime-observable is termination**: every trajectory ends
  with a `finish` action. Freeing that slot immediately, plus evicting the
  just-served rollout among the live ones (it's gone ~a full gen turn), gives
  **MRU+DONE = 39.7%** (N=32,M=8) — best deployable, ~25–37% of the LRU→Belady
  gap recovered. (MRU *without* DONE is worst — dead rollouts never become
  "most-recent" so they clog slots; DONE is what unlocks MRU.)

| N=32 | M=4 | M=8 | M=16 |
|---|--:|--:|--:|
| Belady (oracle) | 38.1% | 59.4% | 80.4% |
| **MRU+DONE** (deployable) | 22.2% | 39.7% | 64.1% |
| LRU ≈ RANDOM | ~16% | ~33% | ~59% |
| tool-call latency (LRU, 0.5 s restore) | 731 ms | 648 ms | 519 ms |

The decisive point: eviction policy is **second-order**. Per-tool-call latency
is 332–800 ms across *all* M and policies — a miss adds only one ~0.5 s restore
on top of a 0.12 s exec, and the 4.9 s gen gap dwarfs it (the restore overlaps
*other* rollouts' generation regardless of policy). So policy buys **memory**
(higher hit at smaller M), not latency. First-order levers are therefore (1)
pick M for the memory budget and accept that misses cost a bounded, gap-hidden
restore, and (2) shrink the restore itself (the entire per-miss penalty) rather
than chase hit rate. `finish`-action eviction is a cheap, correct win worth
wiring into the pool; prefetch is not worth building. Tools:
`analyze_axt_traces.py`, `sim_warmpool_replay.py`.

## Milestone 33 — cross-dataset generalization: the access pattern is workload-specific ✓

M32 was one model/domain. Using the insight that — at constant per-token time —
the inter-tool-call gap ∝ assistant RESPONSE LENGTH and the arrival ORDER is
just cumulative response length, we no longer need timed data: any dataset with
message text works. `sim_multi_dataset.py` pulls trajectory samples via the HF
datasets-server `/rows` API, extracts per-rollout response-length sequences, and
replays N=32 rollouts through the M-slot pool. Four datasets, three models, two
domains (M=8, M/N=0.25):

| dataset (model, domain) | horizon p50 | resp-len autocorr | Belady | LRU | RANDOM | MRU+DONE |
|---|--:|--:|--:|--:|--:|--:|
| SWE-agent (llama-70b, code) | 17 | +0.28 | 59% | 31% | 35% | **47%** |
| OpenHands (Qwen3-480B, code) | 65 | −0.10 | 63% | 38% | 37% | 32% |
| AxT (SWE-LM-32B, code) | 19 | −0.18 | 59% | 34% | 35% | **39%** |
| NNetNav (llama-8b, web) | 9 | +0.05 | 51% | 22% | 28% | **46%** |

Robust across all four: **(1) Belady ≈ 2× LRU** — exploitable future-structure
always exists; **(2) LRU ≈ RANDOM and LRU never beats RANDOM** (NNetNav M=16:
LRU 45% < RANDOM 55%) — recency is non-predictive, sometimes counterproductive;
**(3) hit rate scales with M**, → 91–98% at M=N (cold-start first-access miss,
lower for short horizons). **Not** robust: the best deployable policy flips —
**MRU+DONE wins big on the three short-horizon sets (+5…+24 pts over LRU) but
loses on long-horizon Qwen3 (−6)**; the split tracks horizon/termination rate
(short → frequent `finish` + recently-served-won't-return-soon → MRU+DONE wins;
long → rare in-window termination → MRU's downside shows), not autocorrelation.
Methodology corrections that materially moved results (kept honest): counted
tool-call *argument* tokens for OpenHands (not just `content`); used NNetNav
`len(output)` not `n_tokens` (the latter is prompt+output and the web prompt
grows each step → fake +0.72 autocorr → corrected to +0.05); AxT via
`completion_tokens`. Verdict: there is **no universal access pattern** — it is
model/scaffold/domain-specific. Recency is the wrong default; clairvoyance ~2×s
hit rate but isn't deployable; a fixed clever policy (MRU+DONE) helps most
workloads but backfires on long-horizon ones. Reliable, always-safe wins:
**terminal/`finish` eviction** (free a slot when a rollout ends) and an optional
**adaptive base** (LRU vs MRU chosen from measured termination rate). But since
policy is 2nd-order for latency (generation-bound, M32), the high-leverage moves
remain M (memory budget) and restore cost. Tool: `sim_multi_dataset.py`.

## Milestone 34 — per-rollout memory + CPU footprint; cross-rollout dedup is untapped ✓

If eviction policy is 2nd-order (M32/M33) and the binding constraint is resident
memory, then the optimization frontier is R (per-rollout footprint) and restore
cost — not CPU. `probe_mem_cpu.py` measures it directly (working set 300 MB,
M=4 clones from one base, via `smaps_rollup` + `/proc/<pid>/stat`):

| | measured |
|---|--:|
| controller RSS / PSS | **2 MB / 1 MB** (the one daemon — genuinely lightweight) |
| per-rollout RSS (300 MB ws) | **315 MB** (~14 MB env overhead) — **all private anon, 0 shared** |
| 4 clones, sum RSS = sum PSS | **1232 MB** — i.e. **zero cross-rollout sharing out of the box** |
| 4 idle envs, CPU over 3 s | **0.000 s (0%/env)** — idle between turns |

Two clean facts: per-rollout memory ≈ the working set itself, and idle CPU is
**literally zero** (the sandbox does nothing during the seconds-long generation
gap) — so **RAM residency binds, not compute**, and packing many rollouts per
core is free. The headline is `sum PSS == sum RSS`: M rollouts cloned from one
base today cost the full M·R with **no page sharing**, even though their pages
are largely identical. That is the biggest untapped lever. Attempted to trigger
it with KSM + `PR_SET_MEMORY_MERGE`, but the **minimal bundle Python lacks
`ctypes`** (no libffi) so the in-env `prctl` throws — KSM stayed at
`pages_sharing=0`. The principled fix is anyway not scan-based KSM but
**CoW-from-shared-base / fork-from-snapshot** (Catalyzer sfork / FaaSnap, M20
notes): restore the base once, share its physical pages across clones by CoW,
diverge only on the per-turn delta → resident cost `base + M·δ` instead of M·R.
Optimization opportunities beyond eviction, ranked by leverage: (1) **cross-
rollout page dedup** (CoW-from-base; or KSM via a `process_madvise` from the
root controller, no in-env ctypes needed); (2) trim R (smaller bundle, lazy
imports); (3) **parallel restores** — lift independent restores out of the
single global CRIU lock (M31); (4) keep base pages in page cache so re-restores
read RAM not disk; (5) lazy restore for the terminal/restore-then-discard path
(M24). Tool: `probe_mem_cpu.py`.

## Milestone 35 — general environment: checkpoint/restore a live shell (Terminal-Bench shape) ✓

Question: can TreeEnv support a *general* OS environment (open/write/mkdir/save,
a persistent shell) like Terminal-Bench — i.e. can we C/R bash? The sentinel
already documents the tension (its lazy-PTY note): a live PTY trips CRIU's
ctty-inheritance check on dump, so the interactive `sh -i` is spawned only on
human attach and torn down before snapshot. The clean path is a persistent shell
on **pipes** (no controlling TTY → no ctty trip). `probe_shell_cr.py` proves it
with zero mechanism change: spawn a persistent `/bin/sh` inside the env on pipes,
do `cd /tmp; export FOO=…; mkdir; write a file` through it, snapshot, **destroy
the original env**, restore into a fresh one, and query the same shell:

```
[before] pid=8 pwd=/tmp foo=treeenv_bar
[after ] pid=8 pwd=/tmp foo=treeenv_bar file=hello-from-shell   -> PASS
```

All three state layers survived: the **same process** (pid 8 preserved by CRIU
in the container pid-ns), its **in-memory shell state** (cwd + exported env var),
and the **filesystem** (the written file, via the btrfs branch). So TreeEnv's
CRIU(process+memory) + btrfs(filesystem) pair is already a general-environment
checkpointer; the Python REPL is just one backend. To make it Terminal-Bench-
shaped (gym #4) needs: a persistent pipe-shell backend exposing `run_command`,
a fuller base rootfs (current one already has `sh`+`mkdir`/`touch`/`cat`/`ls`/
`rm`; add `bash` + task tools), and a reward = run the task's test. C/Rs cleanly:
FS ops, cwd/env/vars, in-container background services (own net-ns → listening
sockets dump). Caveats: external network connections (snapshot at turn
boundaries when idle); full PTY/job-control (vim/top) is the harder extension via
CRIU external-tty handling. Observation while running this and the M34 probe:
env **teardown (`destroy_env`) is slow enough to look like a hang** (process
lingered after printing its result, on the final delete, 3×) — didn't affect any
measurement, but "tens of ms per switch" (CLAUDE.md) means an unbounded teardown
would matter; worth a focused check. Tool: `probe_shell_cr.py`.

## Milestone 36 — end-to-end agentic-training simulation on real Terminal-Bench-2 ✓

The capstone: drive real TB-2 agent trajectories through TreeEnv at RL-batch scale and
verify the multiplexing is correct. Data (`prep_tbench_data.py`): prompts + base images
from the `terminal-bench-2` repo (`instruction.md` + Dockerfile `FROM`); real per-step
trajectories from `harborframework/terminal-bench-2-leaderboard` (Terminus2 runs) — each
agent step gives the literal shell command (`tool_calls[].arguments.keystrokes`) and
response length (`metrics.completion_tokens`). Built 50 tasks × 5 samples = 250 rollouts,
1631 steps. (Sources surveyed but not used: `laude-institute/t-bench` / `ia03/terminal-bench`
task defs; `Lite-Coder/LiteCoder-Terminal-SFT`, `zai-org/CC-Bench-trajectories` traces —
none pair TB tasks with per-step commands AND per-step tokens; the leaderboard does.)

Harness (`eval_terminal_bench.py`): per step, generation wait = tokens × TPOT(200 ms),
batch 256; the command runs in a sandbox via `/v1/pool_step` with M=32 warm slots;
samples share their task's base snapshot and identical Docker bases dedup → **5 shared
base snapshots** across the 50 tasks. A per-sample journal (on FS) + step counter is the
state oracle; a self-healing `/bin/sh` survives real commands that kill or hang it.
Result (M=32): wall 440 s; warm_hit 13.7% (≈ M/N), cold_restore 1158, cold_new 250.

| metric | value |
|---|--:|
| **state oracle** | **PASS — 0 / 1631** (state preserved + isolated across every switch) |
| switch (CRIU restore) | p50 265 ms, mean 249, max 2099 |
| exec (tool call) | p50 3.9 ms (warm/cold identical — tool path untouched) |
| switch hidden in gen gap | 1631 / 1631 (100%) |
| FS changes | 381 steps (23%), 66 distinct /app files created |
| exit codes | 0=617, 1=582, 127=359 (real toolchains absent in the minimal bundle), 2=65, TIMEOUT=7 |

Verdict: **what TreeEnv guarantees is provably correct** — each rollout's accumulated
state (cwd, files, shell) is preserved and isolated across all cold_restore/warm_hit
switches (journal integrity 0 fails; no cross-task `/app` leak — the 2 shared filenames
are independent same-named files), the CRIU restore (~265 ms) is fully hidden in the
generation gap, and exec is invariant warm vs cold. Command *success* depends on the
sandbox image (file ops/sed/heredocs succeed; apt/Rscript/python3/git → 127), not on
TreeEnv. A real bug the review caught: `/app` didn't exist in the bundle so agent
file-writes failed silently → created+tracked `/app`, lifting exit-0 342→617 and
FS-change 15%→23%. Caveat: TPOT=200 ms makes gaps huge (p50 72 s) so 100%-hidden is
generous; at a realistic TPOT~20 ms the gap is still ~7 s ≫ 265 ms. Tools:
`prep_tbench_data.py`, `eval_terminal_bench.py`; recipe `scripts/recipes/gym_terminal_bench.sh`.
