# Branching Env Controller — v0 Plan

A single FastAPI app that drives the tree of CRIU checkpoints from `doc/smoke_progress.md`. Scope is one VM, no btrfs, no lazy-pages, no compaction — just the scheduler/storage layer on top of the smoke-tested runc + CRIU primitives.

## Public surfaces

To be drop-in compatible with existing agentic-RL frameworks, the controller exposes three concentric surfaces against the same core (all one FastAPI app on port 8000 by default):

1. **AEnvironment control plane** (REST) — matches inclusionAI/AEnvironment's lifecycle API:
   - `POST /env-instance { bundle_path, from_snapshot? }` → `{ env_id, root_snapshot_id }`
   - `GET  /env-instance/:id` → instance metadata
   - `GET  /env-instance/:id/health` → liveness ping
   - `DELETE /env-instance/:id` → tear down
2. **AEnvironment MCP per instance** (JSON-RPC 2.0 over HTTP, one tool exposed in v0):
   - `POST /env-instance/:id/mcp` → `tools/list`, `tools/schema`, `tools/call`
   - Tool: `exec_shell(command: str, timeout: float = 30) → { stdout, stderr, exit_code }`
3. **TreeEnv-native extensions** (REST) — what neither framework offers natively:
   - `POST   /env-instance/:id/snapshot` → `{ snapshot_id }`
   - `GET    /snapshot/:id` → `{ id, parent_id, dump_bytes, children: [...] }`
   - `DELETE /snapshot/:id` → 204 (only if childless)
   - `GET    /tree` → full tree as JSON

Plus a **SkyRL-Gym adapter** as a tiny Python package (`treeenv.skyrl_adapter`) that wraps the MCP endpoint behind `BaseTextEnv.step(action)`. In-process Python users (SkyRL, AReaL) import that; out-of-process users (AEnvironment SDK) hit the MCP endpoint directly. TreeEnv-aware trainers additionally call the snapshot/branch extensions.

## Goals

- Maintain a persistent tree of CRIU snapshots on disk.
- Manage one or more **live env-instances** simultaneously. Each is a host process that is the live continuation of some lineage in the tree.
- Expose the three surfaces above.
- All CRIU operations serialized behind a single async lock — CRIU is not safe under parallel dumps/restores on one host.

## Out of scope (v0)

- Multi-VM, gRPC, btrfs/filesystem-per-node, lazy-pages, tmpfs warm cache, compaction, cold-tier GC, auth, multi-tenancy. Each is a separate later milestone per the proposal.

## Data model

```sql
CREATE TABLE snapshots (
    id           TEXT PRIMARY KEY,
    parent_id    TEXT,
    env_id       TEXT NOT NULL,        -- env-instance that created it
    image_dir    TEXT NOT NULL,        -- absolute path to CRIU image dir
    kind         TEXT NOT NULL,        -- 'root' | 'turn'
    dump_bytes   INTEGER NOT NULL,
    created_at   TEXT NOT NULL,
    FOREIGN KEY (parent_id) REFERENCES snapshots(id)
);
CREATE INDEX snapshots_parent ON snapshots(parent_id);

CREATE TABLE env_instances (
    id               TEXT PRIMARY KEY,
    bundle_path      TEXT NOT NULL,
    root_snapshot_id TEXT NOT NULL,
    branched_from    TEXT,             -- non-null if created via from_snapshot
    created_at       TEXT NOT NULL,
    FOREIGN KEY (root_snapshot_id) REFERENCES snapshots(id),
    FOREIGN KEY (branched_from)    REFERENCES snapshots(id)
);
```

In-memory:
```python
@dataclass
class LiveEnv:
    env_id:           str
    host_pid:         int
    leaf_snapshot_id: str       # most-recent snapshot from this lineage
    runc_id:          str|None  # set only for envs created via runc run
    state:            str       # 'idle' | 'busy'
```

A `snapshot_id` from the MCP API == a node in the tree. Every `exec_shell` advances the env-instance's `leaf_snapshot_id`; a successor env created with `from_snapshot=X` starts at X.

## HTTP API

```
# --- AEnv control plane -----------------------------------------------

POST /env-instance
    body: { bundle_path: str, from_snapshot?: str }
    action:
        if from_snapshot: criu restore that snapshot → new live env-instance
        else: runc run -d bundle as ctn-{id}; criu dump --track-mem as root
    returns: { env_id, root_snapshot_id }

GET  /env-instance/{env_id}
    returns: { env_id, root_snapshot_id, leaf_snapshot_id, host_pid,
               bundle_path, created_at }

GET  /env-instance/{env_id}/health
    returns: { ok: true, host_pid_alive: bool }

DELETE /env-instance/{env_id}
    action: kill host process; runc delete if applicable
    returns: 204

# --- AEnv MCP (JSON-RPC 2.0) ------------------------------------------

POST /env-instance/{env_id}/mcp
    JSON-RPC 2.0:
      method=tools/list   → { tools: [{name, description}] }
      method=tools/schema → { name → JSON-Schema }
      method=tools/call   params={ name: "exec_shell",
                                   arguments: { command, timeout? } }
                          → { stdout, stderr, exit_code, snapshot_id, timings }

# --- TreeEnv extensions -----------------------------------------------

POST   /env-instance/{env_id}/snapshot
    action: criu dump --prev-images-dir leaf → new snapshot,
            advance leaf pointer
    returns: { snapshot_id, dump_bytes, checkpoint_ms }

GET    /snapshot/{id}
    returns: { id, parent_id, env_id, kind, dump_bytes, created_at,
               children: [snapshot_id, ...] }

DELETE /snapshot/{id}
    action: deny if has children or any live env-instance points at it
    returns: 204

GET    /tree
    returns: { env_instances: [...], snapshots: [...] }
```

`exec_shell` and `POST /snapshot` are different things in the protocol but the same underlying mechanism: `exec_shell` is "do this command then auto-snapshot," `POST /snapshot` is "snapshot the env without any exec." The former is what `step()` translates to; the latter is for trainers that want a branch-point without advancing state.

## Execution mechanics

- **Initial container creation**: `runc run -d --bundle <bundle> ctn-{id}`. stdio redirected to `/dev/null` so CRIU doesn't choke on host-path file descriptors.
- **Exec inside live worker**: prefer `runc exec` if the worker was created via `runc run` (only the trunk). For workers restored via `criu restore` directly, use `nsenter -t {pid} -m -p -u -i` since runc's state file is stale after direct restore.
- **Dump**: direct `criu dump` with the same flag set proven in the smoke test (`--track-mem --leave-running --shell-job --file-locks --tcp-established --ext-unix-sk --link-remap --skip-in-flight --evasive-devices --manage-cgroups=ignore`).
- **Restore**: direct `criu restore --restore-detached --restore-sibling --pidfile … --root <bundle.rootfs>` with the same flags as dump.

## Known limitations carried over from smoke

- The first dump on any newly restored worker (i.e., the first turn after a branch) is a full dump per the pid-reuse limitation. Subsequent turns on the same worker are incremental. The controller exposes this in the timings/dump_bytes so callers can see it.
- No filesystem-per-node: all workers currently share the bundle's rootfs. Tree state isolation is process-memory only until btrfs lands.
- A worker is pinned to its host PID for its lifetime; if the worker dies, restart by branching from its leaf.

## Implementation steps

1. Scaffold `controller/` (pyproject + `treeenv/` package + FastAPI entry).
2. Wrap the proven CRIU/runc commands as a `Mechanism` class — pure subprocess shell-outs, no state.
3. `Store` class around SQLite for sessions + nodes.
4. `Controller` class orchestrating workers + store + mechanism, with one global asyncio lock around CRIU ops.
5. FastAPI routes that thinly map onto Controller methods.
6. End-to-end test: hit `/v1/sessions`, do several turns, branch, do more turns, fetch tree, verify shape matches the smoke script's trunk+branch.

## Open questions to revisit after v0

- How long should an idle worker stay warm vs. evicted-and-restored-on-demand? (Proposal §4.2 says the scheduler is allowed to make this decision; v0 just keeps everything warm.)
- When a worker dies unexpectedly, do we auto-restore its leaf? v0 says no — caller must POST /v1/branches.
- Do we surface the "full dump fallback" as a typed event in the API, or just as a size? v0: size only.
