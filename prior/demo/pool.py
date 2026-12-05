"""A ready pool of unclaimed guest sandboxes, so a guest's first paint never waits on a clone.

The pool is a small SQLite file beside the store's own. It holds which pre-built sandboxes are
ready, which a guest has claimed, and which are still being built. It is derived state: delete
it and `prior demo warm` rebuilds it, which is why it is kept apart from the append-only store.

A claim is one `BEGIN IMMEDIATE` transaction around a select and an update, so two processes
warming and claiming at once can never hand the same sandbox to two guests.
"""

from __future__ import annotations

import os
import sqlite3
import threading
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from prior.core.time import as_utc
from prior.store.sqlite import Store

POOL_SUFFIX = ".pool.db"
BUILDING = "building"
READY = "ready"
CLAIMED = "claimed"
STALE_BUILD_SECONDS = 300

_SCHEMA = """
CREATE TABLE IF NOT EXISTS pool (
    agent_id TEXT PRIMARY KEY,
    base_agent_id TEXT NOT NULL,
    state TEXT NOT NULL,
    reserved_at TEXT NOT NULL,
    ready_at TEXT,
    claimed_at TEXT,
    key_id TEXT
);
CREATE INDEX IF NOT EXISTS pool_ready ON pool (base_agent_id, state, ready_at);
"""


@dataclass(frozen=True, slots=True)
class Slot:
    """One entry in the pool: a sandbox, the agent it copies, and where its build stands."""

    agent_id: str
    base_agent_id: str
    state: str
    reserved_at: datetime
    ready_at: datetime | None
    claimed_at: datetime | None
    key_id: str | None


def pool_path(store: Store) -> str:
    """Where the pool lives: beside the store, unless PRIOR_DEMO_POOL names a file."""
    named = os.environ.get("PRIOR_DEMO_POOL", "").strip()
    if named:
        return named
    if store.path == ":memory:":
        return f"/tmp/prior-pool-{id(store):x}.db"
    return f"{store.path}{POOL_SUFFIX}"


class Pool:
    """The pool's own SQLite file, opened with autocommit so a claim can hold a real lock."""

    def __init__(self, path: str | Path) -> None:
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(self.path, check_same_thread=False, isolation_level=None, timeout=30.0)
        self._conn.row_factory = sqlite3.Row
        self._conn.executescript(_SCHEMA)

    def close(self) -> None:
        self._conn.close()

    def ready(self, *, base_agent_id: str) -> int:
        row = self._conn.execute(
            "SELECT COUNT(*) FROM pool WHERE base_agent_id = ? AND state = ?", (base_agent_id, READY)
        ).fetchone()
        return int(row[0])

    def building(self) -> tuple[str, ...]:
        rows = self._conn.execute("SELECT agent_id FROM pool WHERE state = ?", (BUILDING,)).fetchall()
        return tuple(str(row[0]) for row in rows)

    def counts(self) -> dict[str, int]:
        rows = self._conn.execute("SELECT state, COUNT(*) FROM pool GROUP BY state").fetchall()
        return {str(row[0]): int(row[1]) for row in rows}

    def reserve(self, *, agent_id: str, base_agent_id: str, now: datetime) -> bool:
        """Take a name for a sandbox that is about to be built. False when it is already taken."""
        cur = self._conn.execute(
            "INSERT OR IGNORE INTO pool (agent_id, base_agent_id, state, reserved_at) VALUES (?, ?, ?, ?)",
            (agent_id, base_agent_id, BUILDING, as_utc(now).isoformat()),
        )
        return cur.rowcount == 1

    def mark_ready(self, *, agent_id: str, now: datetime) -> bool:
        cur = self._conn.execute(
            "UPDATE pool SET state = ?, ready_at = ? WHERE agent_id = ? AND state = ?",
            (READY, as_utc(now).isoformat(), agent_id, BUILDING),
        )
        return cur.rowcount == 1

    def claim(self, *, base_agent_id: str, now: datetime) -> str | None:
        """Take the oldest ready sandbox for one guest. Two callers never get the same one."""
        clock = as_utc(now)
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            row = self._conn.execute(
                "SELECT agent_id FROM pool WHERE base_agent_id = ? AND state = ? ORDER BY ready_at, agent_id LIMIT 1",
                (base_agent_id, READY),
            ).fetchone()
            if row is None:
                self._conn.execute("COMMIT")
                return None
            taken = self._conn.execute(
                "UPDATE pool SET state = ?, claimed_at = ? WHERE agent_id = ? AND state = ?",
                (CLAIMED, clock.isoformat(), row[0], READY),
            ).rowcount
            self._conn.execute("COMMIT")
            return str(row[0]) if taken == 1 else None
        except Exception:
            self._conn.execute("ROLLBACK")
            raise

    def claim_one(self, *, agent_id: str, now: datetime) -> bool:
        """Claim the named sandbox, for the console that is polling it and nobody else."""
        cur = self._conn.execute(
            "UPDATE pool SET state = ?, claimed_at = ? WHERE agent_id = ? AND state = ?",
            (CLAIMED, as_utc(now).isoformat(), agent_id, READY),
        )
        return cur.rowcount == 1

    def attach_key(self, *, agent_id: str, key_id: str) -> None:
        self._conn.execute("UPDATE pool SET key_id = ? WHERE agent_id = ?", (key_id, agent_id))

    def slot(self, agent_id: str) -> Slot | None:
        row = self._conn.execute("SELECT * FROM pool WHERE agent_id = ?", (agent_id,)).fetchone()
        return None if row is None else _slot(row)

    def forget(self, *, agent_ids: tuple[str, ...]) -> int:
        dropped = 0
        for agent_id in agent_ids:
            dropped += self._conn.execute("DELETE FROM pool WHERE agent_id = ?", (agent_id,)).rowcount
        return dropped

    def prune(self, *, now: datetime, stale_after: int = STALE_BUILD_SECONDS) -> int:
        """Drop builds that died mid-flight, so a stalled sandbox is never handed out."""
        cutoff = as_utc(now).timestamp() - stale_after
        rows = self._conn.execute("SELECT agent_id, reserved_at FROM pool WHERE state = ?", (BUILDING,)).fetchall()
        stale = tuple(str(row[0]) for row in rows if _stamp(row[1]) < cutoff)
        return self.forget(agent_ids=stale)


def _slot(row: sqlite3.Row) -> Slot:
    return Slot(
        agent_id=str(row["agent_id"]),
        base_agent_id=str(row["base_agent_id"]),
        state=str(row["state"]),
        reserved_at=as_utc(datetime.fromisoformat(row["reserved_at"])),
        ready_at=None if row["ready_at"] is None else as_utc(datetime.fromisoformat(row["ready_at"])),
        claimed_at=None if row["claimed_at"] is None else as_utc(datetime.fromisoformat(row["claimed_at"])),
        key_id=None if row["key_id"] is None else str(row["key_id"]),
    )


def _stamp(value: str) -> float:
    return datetime.fromisoformat(value).timestamp()


_POOLS: dict[str, Pool] = {}
_POOLS_LOCK = threading.Lock()


def pool_for(store: Store) -> Pool:
    """One pool handle per path per process: the API and a warm thread share it."""
    path = pool_path(store)
    with _POOLS_LOCK:
        held = _POOLS.get(path)
        if held is None:
            held = Pool(path)
            _POOLS[path] = held
        return held


def build_behind(store: Store, *, base_agent_id: str, agent_id: str, now: datetime) -> threading.Thread:
    """Build one sandbox on its own thread and its own connection, then mark it ready."""
    from prior.demo.sandbox import prepare_sandbox

    pool = pool_for(store)
    path = store.path

    def run() -> None:
        held = store if path == ":memory:" else Store(path)
        try:
            prepare_sandbox(held, base_agent_id=base_agent_id, now=now, agent_id=agent_id)
            pool.mark_ready(agent_id=agent_id, now=now)
        except Exception:
            try:
                pool.forget(agent_ids=(agent_id,))
            except Exception:
                pass
            raise
        finally:
            if held is not store:
                held.close()

    thread = threading.Thread(target=run, name=f"guest-build-{agent_id}", daemon=True)
    thread.start()
    return thread


def wait_until_built(store: Store, *, agent_id: str, timeout: float = 60.0) -> Slot | None:
    """Tests and the CLI use this instead of a sleep: block until the pool leaves `building`."""
    pool = pool_for(store)
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        slot = pool.slot(agent_id)
        if slot is None or slot.state != BUILDING:
            return slot
        time.sleep(0.01)
    return pool.slot(agent_id)
