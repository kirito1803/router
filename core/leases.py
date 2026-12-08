"""SQLite-backed task ownership leases for concurrent Router processes."""

import sqlite3
import threading
import time
import uuid

from .errors import RouterError
from .store import SQLiteStore


class TaskLease:
    def __init__(self, store: SQLiteStore, task_id: str, *, ttl_seconds: float = 90.0):
        if ttl_seconds < 3:
            raise ValueError("Task lease TTL must be at least three seconds.")
        self.database_path = store.path
        self.task_id = task_id
        self.owner_id = uuid.uuid4().hex
        self.ttl_seconds = ttl_seconds
        self._stop = threading.Event()
        self._lost = threading.Event()
        self._thread: threading.Thread | None = None

    def __enter__(self) -> "TaskLease":
        now = time.time()
        connection = sqlite3.connect(self.database_path, timeout=30)
        try:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT owner_id,expires_at FROM task_leases WHERE task_id=?", (self.task_id,)
            ).fetchone()
            if row and row[1] > now:
                raise RouterError(
                    f"Task {self.task_id} is already owned by another Router process; "
                    "wait for it to finish or for its lease to become stale."
                )
            connection.execute(
                "INSERT OR REPLACE INTO task_leases(task_id,owner_id,expires_at,heartbeat_at) VALUES(?,?,?,?)",
                (self.task_id, self.owner_id, now + self.ttl_seconds, now),
            )
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()
        self._thread = threading.Thread(target=self._heartbeat_loop, name="router-task-lease", daemon=True)
        self._thread.start()
        return self

    def _heartbeat_loop(self) -> None:
        interval = max(1.0, self.ttl_seconds / 3)
        while not self._stop.wait(interval):
            now = time.time()
            connection: sqlite3.Connection | None = None
            try:
                connection = sqlite3.connect(self.database_path, timeout=30)
                cursor = connection.execute(
                    "UPDATE task_leases SET expires_at=?,heartbeat_at=? WHERE task_id=? AND owner_id=?",
                    (now + self.ttl_seconds, now, self.task_id, self.owner_id),
                )
                connection.commit()
                if cursor.rowcount != 1:
                    self._lost.set()
                    return
            except sqlite3.Error:
                self._lost.set()
                return
            finally:
                if connection is not None:
                    connection.close()

    def assert_owned(self) -> None:
        if self._lost.is_set():
            raise RouterError(f"Task lease for {self.task_id} was lost; execution is stopping.")
        connection: sqlite3.Connection | None = None
        try:
            connection = sqlite3.connect(self.database_path, timeout=30)
            row = connection.execute(
                "SELECT owner_id,expires_at FROM task_leases WHERE task_id=?", (self.task_id,)
            ).fetchone()
        except sqlite3.Error as exc:
            raise RouterError(f"Could not verify task lease for {self.task_id}: {exc}") from exc
        finally:
            if connection is not None:
                connection.close()
        if not row or row[0] != self.owner_id or row[1] <= time.time():
            self._lost.set()
            raise RouterError(f"Task lease for {self.task_id} was lost; execution is stopping.")

    def release(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=5)
        connection = sqlite3.connect(self.database_path, timeout=30)
        try:
            connection.execute(
                "DELETE FROM task_leases WHERE task_id=? AND owner_id=?", (self.task_id, self.owner_id)
            )
            connection.commit()
        finally:
            connection.close()

    def __exit__(self, *_: object) -> None:
        self.release()
