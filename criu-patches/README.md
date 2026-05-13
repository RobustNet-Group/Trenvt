# CRIU `--trust-parent` patch

Tiny patch against CRIU 4.0 (`git clone https://github.com/checkpoint-restore/criu --branch v4.0`).
Adds a `--trust-parent` option that bypasses `detect_pid_reuse()` in `criu/mem.c`.

## Why

`criu/mem.c:376` `detect_pid_reuse()` compares the current task's `start_time`
(from `/proc/<pid>/stat`) against the parent dump's `dump_uptime` (recorded in
`inventory.img`). A freshly *restored* task is by construction younger than its
parent dump → the check always fires after a restore, forcing the first
post-restore dump to be a full dump (`has_parent=false` propagates to every VMA
at `criu/mem.c:545`).

For TreeEnv's branch-from-snapshot flow we know the parent images belong to the
same logical task — we just restored from them. Passing `--trust-parent` skips
the check, and the dump becomes a true incremental (~8 KB instead of ~5 MB on
our `sleep-infinity` smoke).

## Files touched (5, ~14 lines)

- `criu/include/cr_options.h` — `int trust_parent;` next to `track_mem;`.
- `criu/config.c` — `BOOL_OPT("trust-parent", &opts.trust_parent)`.
- `criu/mem.c` — `if (opts.trust_parent) return 0;` at the top of
  `detect_pid_reuse()`.
- `images/rpc.proto` — `optional bool trust_parent = 86;` next to
  `track_mem` (so the option is also reachable via `criu service` RPC).
- `criu/cr-service.c` — copy `req->trust_parent` into `opts.trust_parent`
  in the RPC handler.

## Apply + rebuild

```bash
git clone --depth 1 --branch v4.0 https://github.com/checkpoint-restore/criu /tmp/criu
cd /tmp/criu
git apply /workspace/criu-patches/0001-trust-parent.patch
make -j$(nproc)
sudo make install
criu --version          # expect "Version: 4.0"
```

## Companion controller change

Even with `--trust-parent`, the post-restore process has every page marked
softdirty by the kernel (the restore wrote them all). The next dump's softdirty
read still says "all dirty" → full fallback. Reset softdirty between restore
and the next dump by writing `4` to `/proc/<host_pid>/clear_refs`.

This is done by `Mechanism.clear_softdirty()` in `controller/treeenv/mechanism.py`.
