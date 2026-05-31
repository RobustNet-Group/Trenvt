"""Branching env controller.

The Controller is the only stateful component. It owns:
  - the live env-instances dict (host PIDs, leaf snapshot pointers)
  - an asyncio.Lock that serializes every CRIU operation
  - references to the Mechanism (shell-outs) and Store (sqlite)

It is unaware of HTTP. The FastAPI layer in api.py is a thin translation.
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
from dataclasses import dataclass, field
from pathlib import Path

from .mechanism import (
    DumpResult,
    ExecResult,
    Mechanism,
    MechanismError,
    RestoreResult,
)
from .fspool import FsPool
from .store import EnvInstance, Snapshot, Store, _now_iso, new_id

log = logging.getLogger("treeenv.controller")


@dataclass
class Rollout:
    """A logical trajectory in the warm pool. Either WARM (its process is
    resident — env_id set) or COLD (only a snapshot on disk). Switching to a
    warm rollout is a ~1 ms route (no CRIU); a cold one is restored on demand,
    evicting the LRU warm rollout (background dump) if the pool is full."""
    rid: str
    bundle_path: str
    snapshot_id: str                    # resume point when cold (latest dump)
    env_id: str | None = None           # set iff warm/resident


@dataclass
class LiveEnv:
    """In-memory view of a running env-instance."""
    env_id: str
    host_pid: int
    leaf_snapshot_id: str
    runc_id: str | None = None          # set only for the original-runc-run env
    bundle_rootfs: str = ""              # cached so we don't re-resolve per turn
    needs_trust_parent_next: bool = False  # set after restore; the next dump
                                            # on this env passes --trust-parent
                                            # (one-shot, then cleared)


@dataclass
class TurnResult:
    snapshot_id: str
    stdout: str
    stderr: str
    exit_code: int
    dump_bytes: int
    exec_ms: float
    checkpoint_ms: float


@dataclass
class PyTurnResult:
    snapshot_id: str
    stdout: str
    stderr: str
    error: str | None
    vars: dict[str, str]
    dump_bytes: int
    exec_ms: float
    checkpoint_ms: float
    tool_result: object | None = None   # raw structured value for tool calls


@dataclass
class CreateResult:
    """Result of create_env, with timing breakdown surfaced for both code
    paths (root and branch)."""
    env: "EnvInstance"
    snapshot: "Snapshot"
    restore_ms: float | None        # None for fresh-root; set for branch
    checkpoint_ms: float            # always — the initial dump time


@dataclass
class SwitchResult:
    """Result of switch_env: atomically dump-old + restore-new in parallel."""
    new_env: "EnvInstance"
    new_root_snapshot: "Snapshot"
    old_leaf_snapshot: "Snapshot"
    dump_ms: float
    restore_ms: float
    post_restore_dump_ms: float
    parallel_wall_ms: float        # max(dump_old, restore_new + post_dump)


class ControllerError(RuntimeError):
    pass


class Controller:
    def __init__(
        self,
        nodes_dir: str = "/var/lib/treeenv/nodes",
        db_path: str = "/var/lib/treeenv/treeenv.db",
        sockets_dir: str = "/var/lib/treeenv/sockets",
        mechanism: Mechanism | None = None,
        fs_isolation: bool = True,
        fs_pool: FsPool | None = None,
        warm_slots: int = 8,
    ) -> None:
        self.nodes_dir = nodes_dir
        self.sockets_dir = sockets_dir
        Path(nodes_dir).mkdir(parents=True, exist_ok=True)
        Path(sockets_dir).mkdir(parents=True, exist_ok=True)
        self.store = Store(db_path)
        self.mech = mechanism or Mechanism()
        self.live: dict[str, LiveEnv] = {}
        self.lock = asyncio.Lock()
        # Warm pool: keep up to warm_slots rollouts resident so switching back
        # to a recently-active one (e.g. A↔B ping-pong) is a ~1 ms route, not
        # a ~150 ms disk restore. Rollouts beyond the cap are evicted LRU
        # (dumped to a snapshot, killed). See pool_activate / M25.
        self.warm_slots = max(1, warm_slots)   # ≥1: the active rollout must fit
        self.rollouts: dict[str, Rollout] = {}
        self._warm_order: list[str] = []   # rids, least-recently-used first
        self._pinned: set[str] = set()     # rids mid-dispatch — not evictable
        self._pool_lock = asyncio.Lock()   # serializes pool bookkeeping/eviction
        # Per-branch filesystem isolation via a btrfs subvolume pool. Each
        # env gets its own writable rootfs (CoW-snapshotted from a shared
        # base); each node's rootfs is captured read-only alongside its CRIU
        # dump so a restore brings back the node's files. Falls back to the
        # shared bundle rootfs (no isolation) if a pool can't be mounted —
        # so non-btrfs hosts still work.
        self.fs: FsPool | None = None
        if fs_isolation:
            pool = fs_pool or FsPool()
            if pool.available():
                self.fs = pool
                log.info("fs isolation ON (btrfs pool at %s)", pool.mount_dir)
            else:
                log.warning("fs isolation requested but no btrfs pool available "
                            "— falling back to shared rootfs (no isolation)")

    # ---------------- filesystem layer (per-branch CoW) ----------------

    @staticmethod
    def _fs_key(bundle_path: str) -> str:
        return bundle_path.strip("/").replace("/", "_") or "default"

    def _provision_rootfs(
        self, env_id: str, bundle_path: str, from_fs_snap: str | None,
    ) -> tuple[str, str]:
        """Return (runc_bundle_path, rootfs_path) for an env. With FS
        isolation, clone a per-env writable subvol (from the bundle's base,
        or from a node's captured FS layer `from_fs_snap`) and return its
        bundle dir. Without it, use the shared bundle rootfs as before."""
        if self.fs is None:
            return bundle_path, self._bundle_rootfs(bundle_path)
        src = (self.fs.fs_path(from_fs_snap) if from_fs_snap
               else self.fs.ensure_base(self._fs_key(bundle_path),
                                        self._bundle_rootfs(bundle_path)))
        config = os.path.join(bundle_path, "config.json")
        bundle = self.fs.provision_live(src, env_id, config)
        return bundle, self.fs.live_rootfs(env_id)

    def _commit_fs(self, env_id: str, snap_id: str) -> None:
        """Capture a live env's rootfs as a node's read-only FS layer."""
        if self.fs is not None:
            self.fs.commit_fs(env_id, snap_id)

    def attach_path(self, env_id: str) -> str:
        """Stable host-side path for the env's PTY attach socket. The path
        is a symlink into /proc/<host_pid>/root/tmp/attach.sock, kept in
        sync as the host_pid changes across switch/restore."""
        return os.path.join(self.sockets_dir, f"{env_id}.sock")

    def _publish_attach(self, env_id: str, host_pid: int) -> str:
        """Create/refresh the per-env attach symlink. Returns the host path."""
        link = self.attach_path(env_id)
        target = f"/proc/{host_pid}/root/tmp/attach.sock"
        try:
            os.unlink(link)
        except FileNotFoundError:
            pass
        os.symlink(target, link)
        return link

    def _unpublish_attach(self, env_id: str) -> None:
        try:
            os.unlink(self.attach_path(env_id))
        except FileNotFoundError:
            pass

    # ---------------- helpers ----------------

    def _node_dir(self, snapshot_id: str) -> tuple[str, str]:
        base = Path(self.nodes_dir) / snapshot_id
        image = base / "criu"
        work = base / "work"
        return str(image), str(work)

    def _bundle_rootfs(self, bundle_path: str) -> str:
        return os.path.join(bundle_path, "rootfs")

    # ---------------- env-instance lifecycle ----------------

    async def create_env(
        self, bundle_path: str, from_snapshot: str | None = None,
        lazy_pages: bool = False,
    ) -> CreateResult:
        """Create a new env-instance, either from scratch (runc run + initial dump)
        or branched from an existing snapshot (criu restore + initial dump)."""
        async with self.lock:
            env_id = new_id("env")
            restore_ms: float | None = None
            if from_snapshot is None:
                # --- fresh root: runc run, then dump ---
                runc_id = f"ctn-{env_id}"
                pidfile = f"/tmp/{runc_id}.pid"
                run_bundle, run_rootfs = self._provision_rootfs(
                    env_id, bundle_path, from_fs_snap=None)
                host_pid = self.mech.runc_run_detached(runc_id, run_bundle, pidfile)
                snap = await self._dump(
                    env_id, host_pid, parent_snap=None, kind="root",
                    bundle_path=bundle_path,
                )
                self.live[env_id] = LiveEnv(
                    env_id=env_id,
                    host_pid=host_pid,
                    leaf_snapshot_id=snap.id,
                    runc_id=runc_id,
                    bundle_rootfs=run_rootfs,
                )
                self._publish_attach(env_id, host_pid)
                env = EnvInstance(
                    id=env_id,
                    bundle_path=bundle_path,
                    root_snapshot_id=snap.id,
                    branched_from=None,
                    created_at=_now_iso(),
                )
            else:
                # --- branch: restore from the given snapshot, take initial dump ---
                # Snapshots carry their own bundle_path, so they remain restorable
                # even if the env-instance that created them has been deleted.
                parent = self.store.get_snapshot(from_snapshot)
                if parent is None:
                    raise ControllerError(f"snapshot not found: {from_snapshot}")
                bundle_path = parent.bundle_path
                pidfile = f"/tmp/{env_id}-restore.pid"
                _image, work = self._node_dir(parent.id)
                # Use a per-restore work dir so concurrent siblings don't collide.
                restore_work = f"{work}-restore-{env_id}"
                # Clone this branch's writable rootfs from the parent node's
                # captured FS layer (or shared bundle rootfs if FS off).
                _run_bundle, bundle_rootfs = self._provision_rootfs(
                    env_id, bundle_path, from_fs_snap=parent.id)
                restore = self.mech.criu_restore(
                    image_dir=parent.image_dir,
                    work_dir=restore_work,
                    bundle_rootfs=bundle_rootfs,
                    pidfile=pidfile,
                    lazy_pages=lazy_pages,
                )
                restore_ms = restore.duration_ms
                # Reset softdirty so the immediate post-restore dump can
                # be a true incremental against parent (combined with
                # --trust-parent on the dump itself).
                self.mech.clear_softdirty(restore.host_pid)
                # The branch's initial snapshot is taken immediately after restore.
                # Pass trust_parent=True so CRIU's detect_pid_reuse() check is
                # bypassed and this first post-restore dump can be a true
                # incremental delta against the parent (rather than the ~MB-scale
                # full-fallback that v0 paid).
                snap = await self._dump(
                    env_id, restore.host_pid, parent_snap=parent, kind="root",
                    bundle_path=bundle_path, trust_parent=True,
                )
                self.live[env_id] = LiveEnv(
                    env_id=env_id,
                    host_pid=restore.host_pid,
                    leaf_snapshot_id=snap.id,
                    runc_id=None,
                    bundle_rootfs=bundle_rootfs,
                )
                self._publish_attach(env_id, restore.host_pid)
                env = EnvInstance(
                    id=env_id,
                    bundle_path=bundle_path,
                    root_snapshot_id=snap.id,
                    branched_from=parent.id,
                    created_at=_now_iso(),
                )
            self.store.insert_env(env)
            return CreateResult(
                env=env, snapshot=snap,
                restore_ms=restore_ms,
                checkpoint_ms=self._last_dump_ms,
            )

    # ---------------- profiling instrumentation (cheap) ----------------
    _switch_phase_ms: dict[str, float] = field(default_factory=dict)

    async def switch_env(
        self,
        from_env_id: str,
        to_snapshot: str,
        lazy_pages: bool = False,
    ) -> SwitchResult:
        """Atomically dump the live `from_env`'s state as a new leaf snapshot
        AND restore a new env-instance from `to_snapshot` — running both
        CRIU subprocess calls in parallel threads. This hides ~50% of the
        switch overhead because the two operations are CPU/IO-independent.

        After this returns:
          - The new env-instance is live and ready for tools/call.
          - The old env-instance has been killed; its final state is the
            returned `old_leaf_snapshot`.
        """
        phases: dict[str, float] = {}
        t_enter = time.monotonic()
        async with self.lock:
            phases["lock_acquire_ms"] = (time.monotonic() - t_enter) * 1000
            t_prep = time.monotonic()
            # Resolve everything we need under the lock; the heavy work
            # happens outside.
            old_live = self.live.get(from_env_id)
            if old_live is None:
                raise ControllerError(f"from_env not live: {from_env_id}")
            parent_snap = self.store.get_snapshot(to_snapshot)
            if parent_snap is None:
                raise ControllerError(f"to_snapshot not found: {to_snapshot}")
            new_env_id = new_id("env")
            new_bundle_path = parent_snap.bundle_path

            # Prep paths
            old_parent = self.store.get_snapshot(old_live.leaf_snapshot_id)
            assert old_parent is not None
            old_snap_id = new_id("snap")
            old_image, old_work = self._node_dir(old_snap_id)
            old_prev = old_parent.image_dir
            old_bundle_path = old_parent.bundle_path

            new_pidfile = f"/tmp/{new_env_id}-restore.pid"
            _img, work = self._node_dir(parent_snap.id)
            new_restore_work = f"{work}-restore-{new_env_id}"

            # If old_env was created via the deferred-post-restore-dump
            # path of a previous /v1/switch, this dump is its FIRST dump
            # since restore — pass --trust-parent to skip the pid-reuse
            # check (otherwise CRIU falls back to a full dump).
            old_trust_parent, old_live.needs_trust_parent_next = (
                old_live.needs_trust_parent_next, False
            )

            phases["prep_ms"] = (time.monotonic() - t_prep) * 1000

            # Run both CRIU subprocess calls in parallel threads. CRIU
            # itself is a separate process; Python threads here just serve
            # as the await-point. asyncio.gather waits for both.
            t_par_start = time.monotonic()
            dump_task = asyncio.create_task(asyncio.to_thread(
                self.mech.criu_dump,
                host_pid=old_live.host_pid,
                image_dir=old_image,
                work_dir=old_work,
                prev_image_dir=old_prev,
                trust_parent=old_trust_parent,
            ))

            # Provision the incoming branch's rootfs (CoW clone of the target
            # node's FS layer) INSIDE the restore thread, so the btrfs op
            # overlaps with dump_old instead of serializing on the critical
            # path. Returns the RestoreResult; stash the rootfs via closure.
            _hold: dict = {}

            def _provision_and_restore():
                _nb, rootfs = self._provision_rootfs(
                    new_env_id, new_bundle_path, from_fs_snap=parent_snap.id)
                _hold["rootfs"] = rootfs
                return self.mech.criu_restore(
                    image_dir=parent_snap.image_dir,
                    work_dir=new_restore_work,
                    bundle_rootfs=rootfs,
                    pidfile=new_pidfile,
                    lazy_pages=lazy_pages,
                )

            restore_task = asyncio.create_task(asyncio.to_thread(_provision_and_restore))
            dump_res, restore_res = await asyncio.gather(dump_task, restore_task)
            new_bundle_rootfs = _hold.get("rootfs", self._bundle_rootfs(new_bundle_path))
            parallel_wall = (time.monotonic() - t_par_start) * 1000
            phases["parallel_dump_restore_ms"] = parallel_wall

            t_csd = time.monotonic()
            # Reset softdirty so the *next* dump (whenever it happens) can
            # be a real incremental against parent_snap. With this cleared,
            # only pages actually touched between now and the next dump
            # show as softdirty.
            self.mech.clear_softdirty(restore_res.host_pid)
            phases["clear_softdirty_ms"] = (time.monotonic() - t_csd) * 1000
            # (the outgoing env's FS layer is reclaimed by MOVE after kill,
            # below — cheaper than a read-only snapshot here.)

            # All three DB writes (insert old leaf snap, delete old env
            # row, insert new env row) batched into one fsync. With
            # WAL+NORMAL that's ~3 ms total instead of ~45 ms over three
            # synchronous commits.
            old_snap = Snapshot(
                id=old_snap_id, parent_id=old_parent.id,
                env_id=from_env_id, image_dir=str(dump_res.image_dir),
                bundle_path=old_bundle_path, kind="turn",
                dump_bytes=dump_res.pages_bytes,
                created_at=_now_iso(),
            )
            new_env = EnvInstance(
                id=new_env_id, bundle_path=new_bundle_path,
                root_snapshot_id=parent_snap.id, branched_from=parent_snap.id,
                created_at=_now_iso(),
            )

            t_db = time.monotonic()
            with self.store.transaction() as conn:
                conn.execute(
                    "INSERT INTO snapshots (id, parent_id, env_id, image_dir, "
                    "bundle_path, kind, dump_bytes, created_at) "
                    "VALUES (?,?,?,?,?,?,?,?)",
                    (old_snap.id, old_snap.parent_id, old_snap.env_id,
                     old_snap.image_dir, old_snap.bundle_path, old_snap.kind,
                     old_snap.dump_bytes, old_snap.created_at),
                )
                conn.execute("DELETE FROM env_instances WHERE id=?", (from_env_id,))
                conn.execute(
                    "INSERT INTO env_instances (id, bundle_path, root_snapshot_id, "
                    "branched_from, created_at) VALUES (?,?,?,?,?)",
                    (new_env.id, new_env.bundle_path, new_env.root_snapshot_id,
                     new_env.branched_from, new_env.created_at),
                )
            phases["sqlite_batched_ms"] = (time.monotonic() - t_db) * 1000

            t_kill = time.monotonic()
            # Tear down the old env-instance (process-level only — DB
            # row was already deleted in the batched transaction above).
            if old_live.runc_id:
                self.mech.runc_delete(old_live.runc_id)
            else:
                self.mech.kill_pid(old_live.host_pid)
            self.live.pop(from_env_id, None)
            if self.fs is not None:
                # The old process is dead → reclaim its rootfs subvol directly
                # as old_snap's FS layer via a move (O(1)), no snapshot+delete.
                self.fs.adopt_live_as_fs(from_env_id, old_snap_id)
            phases["kill_old_ms"] = (time.monotonic() - t_kill) * 1000

            # Register the new env in-memory. The new env's leaf is the
            # parent snap; the next dump passes --trust-parent (one-shot
            # via needs_trust_parent_next).
            self.live[new_env_id] = LiveEnv(
                env_id=new_env_id,
                host_pid=restore_res.host_pid,
                leaf_snapshot_id=parent_snap.id,
                runc_id=None,
                bundle_rootfs=new_bundle_rootfs,
                needs_trust_parent_next=True,
            )
            self._unpublish_attach(from_env_id)
            self._publish_attach(new_env_id, restore_res.host_pid)
            phases["total_inside_lock_ms"] = (time.monotonic() - t_enter) * 1000
            self._switch_phase_ms = phases
            # Always record the per-switch sub-step breakdown to the server
            # log so switch latency can be analyzed/optimized offline,
            # regardless of which endpoint (/v1/switch, /v1/step) drove it.
            log.info(
                "switch %s->%s dump=%.1f restore=%.1f wall=%.1f phases=%s",
                from_env_id, new_env_id, dump_res.duration_ms,
                restore_res.duration_ms, parallel_wall,
                {k: round(v, 2) for k, v in phases.items()},
            )

            return SwitchResult(
                new_env=new_env, new_root_snapshot=parent_snap,
                old_leaf_snapshot=old_snap,
                dump_ms=dump_res.duration_ms,
                restore_ms=restore_res.duration_ms,
                post_restore_dump_ms=0.0,
                parallel_wall_ms=parallel_wall,
            )

    # ---------------- warm pool (resident rollouts + LRU eviction) ----------

    def _touch_warm(self, rid: str) -> None:
        if rid in self._warm_order:
            self._warm_order.remove(rid)
        self._warm_order.append(rid)   # MRU at the end

    def _demote_rollout_for_env(self, env_id: str) -> None:
        """If a rollout points at `env_id` (e.g. it was just destroyed),
        mark it COLD so a later pool_activate restores instead of routing
        into a dead PID. Self-heal for out-of-band destroy_env."""
        for ro in self.rollouts.values():
            if ro.env_id == env_id:
                ro.env_id = None
                if ro.rid in self._warm_order:
                    self._warm_order.remove(ro.rid)

    def _prune_warm_order(self) -> None:
        """Drop tombstones — rids whose rollout is gone or no longer resident
        — so _warm_order can't grow unbounded across out-of-band deaths."""
        self._warm_order = [r for r in self._warm_order
                            if (x := self.rollouts.get(r)) and x.env_id is not None]

    async def _evict_to_capacity(self, keep: str) -> list[str]:
        """Evict LRU warm rollouts (dump→snapshot→kill) until the resident
        count is below warm_slots, never evicting `keep` or a pinned (mid-
        dispatch) rollout. The eviction dump is an incremental delta; it only
        runs on a cache MISS that needs a free slot."""
        self._prune_warm_order()
        evicted = []
        while True:
            warm = [r for r in self._warm_order
                    if r != keep and r not in self._pinned
                    and self.rollouts.get(r)
                    and self.rollouts[r].env_id is not None]
            if len(warm) < self.warm_slots:
                break
            victim_rid = warm[0]                       # least recently used
            ro = self.rollouts[victim_rid]
            prev_env = ro.env_id
            snap = await self.snapshot(prev_env)       # persist its state (delta dump)
            # Transition to COLD *before* destroying, so a destroy failure
            # leaves a leaked process — not a warm pointer at a dead PID or
            # an orphaned snapshot.
            ro.snapshot_id = snap.id
            ro.env_id = None
            if victim_rid in self._warm_order:
                self._warm_order.remove(victim_rid)
            evicted.append(victim_rid)
            await self.destroy_env(prev_env)
        return evicted

    async def pool_activate(
        self, rid: str, base_snapshot: str | None = None,
        bundle_path: str = "", lazy_pages: bool = False,
    ) -> tuple[str, str]:
        """Make rollout `rid` resident and return (env_id, status).
        status ∈ {"warm_hit","cold_restore","cold_new"}. WARM hit is a no-op
        route (~1 ms); a COLD rollout is restored from its snapshot, evicting
        the LRU resident rollout first if the pool is full. The returned rid
        is PINNED (non-evictable) until the caller releases it via
        pool_release(rid) — so a concurrent activation can't evict the env
        out from under an in-flight tool dispatch.

        Serialized by _pool_lock (separate from the CRIU lock; order is always
        pool_lock → CRIU lock, so no deadlock)."""
        async with self._pool_lock:
            ro = self.rollouts.get(rid)
            # warm hit — but self-heal if the env died out-of-band.
            if ro is not None and ro.env_id is not None:
                if ro.env_id in self.live:
                    self._touch_warm(rid)
                    self._pinned.add(rid)
                    return ro.env_id, "warm_hit"
                ro.env_id = None                       # stale → fall through to restore
                if rid in self._warm_order:
                    self._warm_order.remove(rid)
            # validate BEFORE any eviction side effect.
            if ro is None and not base_snapshot:
                raise ControllerError(f"new rollout {rid} needs base_snapshot")
            await self._evict_to_capacity(keep=rid)
            if ro is None:
                cr = await self.create_env(bundle_path=bundle_path,
                                           from_snapshot=base_snapshot, lazy_pages=lazy_pages)
                self.rollouts[rid] = Rollout(rid=rid, bundle_path=bundle_path,
                                             snapshot_id=cr.snapshot.id, env_id=cr.env.id)
                status = "cold_new"
            else:
                cr = await self.create_env(bundle_path=ro.bundle_path,
                                           from_snapshot=ro.snapshot_id, lazy_pages=lazy_pages)
                ro.env_id = cr.env.id
                status = "cold_restore"
            self._touch_warm(rid)
            self._pinned.add(rid)
            return self.rollouts[rid].env_id, status

    def pool_release(self, rid: str) -> None:
        """Unpin a rollout after its tool dispatch completes, making it
        evictable again."""
        self._pinned.discard(rid)

    async def destroy_env(self, env_id: str) -> None:
        async with self.lock:
            live = self.live.pop(env_id, None)
            if live is None:
                return
            if live.runc_id:
                self.mech.runc_delete(live.runc_id)
            else:
                self.mech.kill_pid(live.host_pid)
            self._unpublish_attach(env_id)
            if self.fs is not None:
                self.fs.destroy_live(env_id)
            self.store.delete_env(env_id)
            # Self-heal the warm pool: a rollout pointing at this (now gone)
            # env must not stay "warm", or a later pool_activate would route
            # a tool into a dead PID. (No-op for eviction, which already
            # demoted the rollout before calling destroy_env.)
            self._demote_rollout_for_env(env_id)

    def get_env(self, env_id: str) -> EnvInstance | None:
        return self.store.get_env(env_id)

    def health(self, env_id: str) -> dict:
        live = self.live.get(env_id)
        if live is None:
            return {"ok": False, "host_pid_alive": False}
        alive = self.mech.pid_alive(live.host_pid)
        return {"ok": alive, "host_pid_alive": alive, "host_pid": live.host_pid,
                "leaf_snapshot_id": live.leaf_snapshot_id}

    # ---------------- turn execution ----------------

    async def exec_shell(self, env_id: str, command: str, timeout: float = 30.0,
                         auto_snapshot: bool = True) -> TurnResult:
        """Execute a shell command in the env-instance. With auto_snapshot=False,
        skip the post-call CRIU dump — leader mode for sequential turns on
        the same sample."""
        async with self.lock:
            live = self.live.get(env_id)
            if live is None:
                raise ControllerError(f"env-instance not live: {env_id}")
            if live.runc_id:
                e = self.mech.runc_exec(live.runc_id, command, timeout=timeout)
            else:
                e = self.mech.nsenter_exec(live.host_pid, command, timeout=timeout)
            if not auto_snapshot:
                return TurnResult(
                    snapshot_id=live.leaf_snapshot_id,
                    stdout=e.stdout, stderr=e.stderr,
                    exit_code=e.exit_code,
                    dump_bytes=0,
                    exec_ms=e.duration_ms,
                    checkpoint_ms=0.0,
                )
            parent = self.store.get_snapshot(live.leaf_snapshot_id)
            assert parent is not None, "leaf snapshot must exist"
            trust_parent, live.needs_trust_parent_next = (
                live.needs_trust_parent_next, False
            )
            snap = await self._dump(
                env_id, live.host_pid, parent_snap=parent, kind="turn",
                bundle_path=parent.bundle_path,
                trust_parent=trust_parent,
            )
            live.leaf_snapshot_id = snap.id
            return TurnResult(
                snapshot_id=snap.id,
                stdout=e.stdout,
                stderr=e.stderr,
                exit_code=e.exit_code,
                dump_bytes=snap.dump_bytes,
                exec_ms=e.duration_ms,
                checkpoint_ms=self._last_dump_ms,
            )

    async def exec_python(self, env_id: str, code: str,
                          timeout: float = 30.0,
                          auto_snapshot: bool = True) -> PyTurnResult:
        """Send a Python code chunk to the container's long-running sentinel
        REPL. With auto_snapshot=True (default) the new state is dumped
        afterward and the env's leaf advances. With auto_snapshot=False the
        agent stays "live" on the same env without paying the per-turn
        CRIU dump — useful for sequential turns on the same sample, where
        snapshots are only needed at switch/branch points."""
        async with self.lock:
            live = self.live.get(env_id)
            if live is None:
                raise ControllerError(f"env-instance not live: {env_id}")
            r = self.mech.repl_call(live.host_pid, code, timeout=timeout)
            if not auto_snapshot:
                return PyTurnResult(
                    snapshot_id=live.leaf_snapshot_id,
                    stdout=r.stdout, stderr=r.stderr,
                    error=r.error, vars=r.vars,
                    dump_bytes=0,
                    exec_ms=r.duration_ms,
                    checkpoint_ms=0.0,
                )
            parent = self.store.get_snapshot(live.leaf_snapshot_id)
            assert parent is not None
            trust_parent, live.needs_trust_parent_next = (
                live.needs_trust_parent_next, False
            )
            snap = await self._dump(
                env_id, live.host_pid, parent_snap=parent, kind="turn",
                bundle_path=parent.bundle_path,
                trust_parent=trust_parent,
            )
            live.leaf_snapshot_id = snap.id
            return PyTurnResult(
                snapshot_id=snap.id,
                stdout=r.stdout, stderr=r.stderr,
                error=r.error, vars=r.vars,
                dump_bytes=snap.dump_bytes,
                exec_ms=r.duration_ms,
                checkpoint_ms=self._last_dump_ms,
            )

    async def list_user_tools(self, env_id: str) -> list[dict]:
        """Ask the env's sentinel for its registered tools. Read-only — no
        snapshot side-effect."""
        live = self.live.get(env_id)
        if live is None:
            raise ControllerError(f"env-instance not live: {env_id}")
        return self.mech.list_tools(live.host_pid)

    async def call_user_tool(self, env_id: str, name: str, args: dict,
                             timeout: float = 30.0,
                             auto_snapshot: bool = True) -> "PyTurnResult":
        """Dispatch a user-registered tool inside the env's sentinel. With
        auto_snapshot=False, skip the CRIU dump — leader mode."""
        async with self.lock:
            live = self.live.get(env_id)
            if live is None:
                raise ControllerError(f"env-instance not live: {env_id}")
            r = self.mech.call_tool(live.host_pid, name, args, timeout=timeout)
            if not auto_snapshot:
                return PyTurnResult(
                    snapshot_id=live.leaf_snapshot_id,
                    stdout=r.stdout, stderr=r.stderr,
                    error=r.error,
                    vars={}, tool_result=r.result,
                    dump_bytes=0,
                    exec_ms=r.duration_ms,
                    checkpoint_ms=0.0,
                )
            parent = self.store.get_snapshot(live.leaf_snapshot_id)
            assert parent is not None
            trust_parent, live.needs_trust_parent_next = (
                live.needs_trust_parent_next, False
            )
            snap = await self._dump(
                env_id, live.host_pid, parent_snap=parent, kind="turn",
                bundle_path=parent.bundle_path,
                trust_parent=trust_parent,
            )
            live.leaf_snapshot_id = snap.id
            return PyTurnResult(
                snapshot_id=snap.id,
                stdout=r.stdout, stderr=r.stderr,
                error=r.error,
                vars={},
                tool_result=r.result,
                dump_bytes=snap.dump_bytes,
                exec_ms=r.duration_ms,
                checkpoint_ms=self._last_dump_ms,
            )

    async def snapshot(self, env_id: str) -> Snapshot:
        """Take a snapshot without exec'ing anything. Used as a branch point."""
        async with self.lock:
            live = self.live.get(env_id)
            if live is None:
                raise ControllerError(f"env-instance not live: {env_id}")
            parent = self.store.get_snapshot(live.leaf_snapshot_id)
            trust_parent, live.needs_trust_parent_next = (
                live.needs_trust_parent_next, False
            )
            snap = await self._dump(
                env_id, live.host_pid, parent_snap=parent, kind="turn",
                bundle_path=parent.bundle_path,
                trust_parent=trust_parent,
            )
            live.leaf_snapshot_id = snap.id
            return snap

    # ---------------- internal: dump + persist ----------------

    _last_dump_ms: float = 0.0

    async def _dump(
        self,
        env_id: str,
        host_pid: int,
        parent_snap: Snapshot | None,
        kind: str,
        bundle_path: str,
        trust_parent: bool = False,
    ) -> Snapshot:
        snap_id = new_id("snap")
        image_dir, work_dir = self._node_dir(snap_id)
        prev_image = parent_snap.image_dir if parent_snap else None
        r: DumpResult = self.mech.criu_dump(
            host_pid=host_pid,
            image_dir=image_dir,
            work_dir=work_dir,
            prev_image_dir=prev_image,
            trust_parent=trust_parent,
        )
        self._last_dump_ms = r.duration_ms
        snap = Snapshot(
            id=snap_id,
            parent_id=parent_snap.id if parent_snap else None,
            env_id=env_id,
            image_dir=str(r.image_dir),
            bundle_path=bundle_path,
            kind=kind,
            dump_bytes=r.pages_bytes,
            created_at=_now_iso(),
        )
        self.store.insert_snapshot(snap)
        # Capture this env's rootfs read-only as the node's FS layer, so a
        # future restore of this snapshot brings back its exact files.
        self._commit_fs(env_id, snap_id)
        return snap

    # ---------------- tree inspection / GC ----------------

    def get_snapshot(self, snap_id: str) -> Snapshot | None:
        return self.store.get_snapshot(snap_id)

    def children_of(self, snap_id: str) -> list[Snapshot]:
        return self.store.children_of(snap_id)

    def tree(self) -> dict:
        return {
            "env_instances": [e.__dict__ for e in self.store.all_envs()],
            "snapshots": [s.__dict__ for s in self.store.all_snapshots()],
            "live": [
                {"env_id": l.env_id, "host_pid": l.host_pid,
                 "leaf_snapshot_id": l.leaf_snapshot_id,
                 "runc_id": l.runc_id}
                for l in self.live.values()
            ],
        }

    async def delete_snapshot(self, snap_id: str) -> None:
        async with self.lock:
            snap = self.store.get_snapshot(snap_id)
            if snap is None:
                return
            if self.store.children_of(snap_id):
                raise ControllerError(f"snapshot {snap_id} has children")
            for live in self.live.values():
                if live.leaf_snapshot_id == snap_id:
                    raise ControllerError(
                        f"snapshot {snap_id} is the leaf of live env {live.env_id}"
                    )
            self.store.delete_snapshot(snap_id)
            # Best-effort cleanup of on-disk dump dir (root-owned by CRIU).
            try:
                import shutil
                shutil.rmtree(os.path.dirname(snap.image_dir), ignore_errors=True)
            except Exception:
                pass
            if self.fs is not None:
                self.fs.drop_fs(snap_id)   # the node's captured FS layer
