"""SQLite persistence for env-instances and snapshots.

Single-process, single-thread access only in v0 (the controller serializes
all CRIU ops behind one async lock anyway).
"""

from __future__ import annotations

import sqlite3
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, asdict
from pathlib import Path
from typing import Iterator


SCHEMA = """
CREATE TABLE IF NOT EXISTS snapshots (
    id           TEXT PRIMARY KEY,
    parent_id    TEXT,
    env_id       TEXT NOT NULL,
    image_dir    TEXT NOT NULL,
    bundle_path  TEXT NOT NULL,
    kind         TEXT NOT NULL,
    dump_bytes   INTEGER NOT NULL,
    created_at   TEXT NOT NULL,
    FOREIGN KEY (parent_id) REFERENCES snapshots(id)
);

CREATE INDEX IF NOT EXISTS snapshots_parent ON snapshots(parent_id);
CREATE INDEX IF NOT EXISTS snapshots_env    ON snapshots(env_id);

CREATE TABLE IF NOT EXISTS env_instances (
    id               TEXT PRIMARY KEY,
    bundle_path      TEXT NOT NULL,
    root_snapshot_id TEXT NOT NULL,
    branched_from    TEXT,
    created_at       TEXT NOT NULL,
    FOREIGN KEY (root_snapshot_id) REFERENCES snapshots(id),
    FOREIGN KEY (branched_from)    REFERENCES snapshots(id)
);
"""


@dataclass
class Snapshot:
    id: str
    parent_id: str | None
    env_id: str
    image_dir: str
    bundle_path: str
    kind: str
    dump_bytes: int
    created_at: str


@dataclass
class EnvInstance:
    id: str
    bundle_path: str
    root_snapshot_id: str
    branched_from: str | None
    created_at: str


def _now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def new_id(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:12]}"


class Store:
    """SQLite metadata store.

    Holds one long-lived connection. Opening a new SQLite connection
    costs ~10-15 ms on this dev container — way too expensive to pay per
    HTTP request. The controller is single-threaded behind its asyncio
    lock for any state-mutating operation, so a shared connection is
    safe. (check_same_thread=False makes the connection usable from
    asyncio.to_thread workers; the controller serializes them via the
    same lock so there's no concurrent SQLite access.)

    WAL + synchronous=NORMAL means commits don't block on fsync to the
    main DB file — fsync is batched on the WAL. ~1 ms per commit
    instead of ~15 ms with synchronous=FULL. Durability tradeoff:
    crashes can lose the last few commits, but CRIU image dirs on disk
    are the actual source of truth — we can rebuild the metadata DB by
    walking nodes/ if we wanted to.
    """

    def __init__(self, db_path: str) -> None:
        self.db_path = db_path
        Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(
            db_path, isolation_level=None, check_same_thread=False,
        )
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode = WAL")
        self._conn.execute("PRAGMA synchronous = NORMAL")
        self._conn.execute("PRAGMA foreign_keys = ON")
        self._conn.executescript(SCHEMA)

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """Group several inserts/deletes into one commit. Uses the
        shared connection — caller must hold the controller lock."""
        self._conn.execute("BEGIN")
        try:
            yield self._conn
            self._conn.execute("COMMIT")
        except Exception:
            self._conn.execute("ROLLBACK")
            raise

    def close(self) -> None:
        try:
            self._conn.close()
        except Exception:
            pass

    # ---------------- snapshots ----------------

    def insert_snapshot(self, snap: Snapshot) -> None:
        self._conn.execute(
            "INSERT INTO snapshots (id, parent_id, env_id, image_dir, "
            "bundle_path, kind, dump_bytes, created_at) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (snap.id, snap.parent_id, snap.env_id, snap.image_dir,
             snap.bundle_path, snap.kind, snap.dump_bytes, snap.created_at),
        )

    def get_snapshot(self, snap_id: str) -> Snapshot | None:
        row = self._conn.execute(
            "SELECT * FROM snapshots WHERE id=?", (snap_id,)
        ).fetchone()
        return Snapshot(**dict(row)) if row else None

    def children_of(self, snap_id: str) -> list[Snapshot]:
        rows = self._conn.execute(
            "SELECT * FROM snapshots WHERE parent_id=? ORDER BY created_at",
            (snap_id,),
        ).fetchall()
        return [Snapshot(**dict(r)) for r in rows]

    def all_snapshots(self) -> list[Snapshot]:
        rows = self._conn.execute(
            "SELECT * FROM snapshots ORDER BY created_at"
        ).fetchall()
        return [Snapshot(**dict(r)) for r in rows]

    def delete_snapshot(self, snap_id: str) -> None:
        self._conn.execute("DELETE FROM snapshots WHERE id=?", (snap_id,))

    # ---------------- env_instances ----------------

    def insert_env(self, env: EnvInstance) -> None:
        self._conn.execute(
            "INSERT INTO env_instances (id, bundle_path, root_snapshot_id, "
            "branched_from, created_at) VALUES (?,?,?,?,?)",
            (env.id, env.bundle_path, env.root_snapshot_id, env.branched_from,
             env.created_at),
        )

    def get_env(self, env_id: str) -> EnvInstance | None:
        row = self._conn.execute(
            "SELECT * FROM env_instances WHERE id=?", (env_id,)
        ).fetchone()
        return EnvInstance(**dict(row)) if row else None

    def all_envs(self) -> list[EnvInstance]:
        rows = self._conn.execute(
            "SELECT * FROM env_instances ORDER BY created_at"
        ).fetchall()
        return [EnvInstance(**dict(r)) for r in rows]

    def delete_env(self, env_id: str) -> None:
        self._conn.execute("DELETE FROM env_instances WHERE id=?", (env_id,))
