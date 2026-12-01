"""Durable, fail-closed admission for ASR, local analysis and LLM cleaning.

Owner IDs identify executions, never users. This module never terminates a PID.
Callers must stop/unload their owned runtimes before releasing admission. Native
creation identities avoid mistaking a reused PID for the registered process.
"""

from __future__ import annotations

import ctypes
import os
import sqlite3
import time
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path

_RESOURCE_OWNER: ContextVar[str | None] = ContextVar("resource_owner", default=None)


class ResourceBusyError(RuntimeError):
    """Resources were not admitted; this is not an LLM inference error."""


def current_resource_owner() -> str | None:
    return _RESOURCE_OWNER.get()


@contextmanager
def resource_lease_context(owner_id: str) -> Iterator[None]:
    token = _RESOURCE_OWNER.set(owner_id)
    try:
        yield
    finally:
        _RESOURCE_OWNER.reset(token)


def _process_identity(pid: int) -> str | None:
    """Return creation identity, None for confirmed exit, raise for unknown.

    An access-denied or unsupported probe must never be treated as a dead child.
    Windows probes use query/synchronize rights only; no WMI is needed.
    """
    if pid <= 0:
        raise ValueError("PID must be positive")
    if os.name == "nt":
        from ctypes import wintypes

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel.OpenProcess.restype = wintypes.HANDLE
        kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel.CloseHandle.restype = wintypes.BOOL
        kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        kernel.WaitForSingleObject.restype = wintypes.DWORD
        kernel.GetProcessTimes.argtypes = [wintypes.HANDLE] + [
            ctypes.POINTER(wintypes.FILETIME)
        ] * 4
        kernel.GetProcessTimes.restype = wintypes.BOOL
        handle = kernel.OpenProcess(0x1000 | 0x00100000, False, pid)
        if not handle:
            error = ctypes.get_last_error()
            if error == 87:  # ERROR_INVALID_PARAMETER: this PID does not exist.
                return None
            raise ctypes.WinError(error)
        try:
            state = kernel.WaitForSingleObject(handle, 0)
            if state == 0:
                return None
            if state != 258:
                raise ctypes.WinError(ctypes.get_last_error())
            created, exited, system, user = (wintypes.FILETIME() for _ in range(4))
            if not kernel.GetProcessTimes(
                handle,
                ctypes.byref(created),
                ctypes.byref(exited),
                ctypes.byref(system),
                ctypes.byref(user),
            ):
                raise ctypes.WinError(ctypes.get_last_error())
            return f"windows:{(created.dwHighDateTime << 32) | created.dwLowDateTime}"
        finally:
            kernel.CloseHandle(handle)
    if Path("/proc").is_dir():
        try:
            raw = Path(f"/proc/{pid}/stat").read_text()
            fields = raw[raw.rfind(")") + 2 :].split()
            if fields[0] == "Z":
                return None
            boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
            return f"linux:{boot}:{fields[19]}"
        except FileNotFoundError:
            return None
    raise OSError("Process identity is unavailable on this platform")


def _identity_may_be_alive(pid: int, creation_identity: str) -> bool:
    try:
        return _process_identity(pid) == creation_identity
    except (OSError, ValueError):
        return True


class ResourceArbiter:
    """One common lease in the application's SQLite; separate instances cooperate."""

    def __init__(self, database_path: Path) -> None:
        self.database_path = database_path.resolve()
        self.database_path.parent.mkdir(parents=True, exist_ok=True)

    def migrate(self) -> None:
        with self._transaction() as connection:
            connection.execute("""
                CREATE TABLE IF NOT EXISTS next_resource_lease (
                    singleton INTEGER PRIMARY KEY CHECK(singleton = 1),
                    kind TEXT NOT NULL,
                    owner_id TEXT NOT NULL UNIQUE,
                    expires_at REAL NOT NULL,
                    preemption_requested INTEGER NOT NULL DEFAULT 0,
                    controller_pid INTEGER NOT NULL,
                    controller_identity TEXT NOT NULL,
                    launch_pending INTEGER NOT NULL DEFAULT 0
                )
            """)
            connection.execute("""
                CREATE TABLE IF NOT EXISTS next_resource_runtimes (
                    owner_id TEXT NOT NULL,
                    pid INTEGER NOT NULL,
                    creation_identity TEXT NOT NULL,
                    PRIMARY KEY(owner_id, pid)
                )
            """)

    @contextmanager
    def _transaction(
        self, connection: sqlite3.Connection | None = None
    ) -> Iterator[sqlite3.Connection]:
        if connection is not None:
            databases = connection.execute("PRAGMA database_list").fetchall()
            main_path = next(row[2] for row in databases if row[1] == "main")
            if Path(main_path).resolve() != self.database_path or not connection.in_transaction:
                raise ValueError("Shared admission needs a transaction on the same SQLite database")
            yield connection
            return
        opened = sqlite3.connect(self.database_path, timeout=10)
        try:
            with opened:
                opened.execute("PRAGMA busy_timeout = 10000")
                opened.execute("BEGIN IMMEDIATE")
                yield opened
        finally:
            opened.close()

    @staticmethod
    def _check(owner_id: str, lease_seconds: int = 30) -> None:
        if not owner_id or isinstance(lease_seconds, bool) or lease_seconds < 1:
            raise ValueError("A nonempty execution owner and positive lease are required")

    def _row(self, connection: sqlite3.Connection) -> tuple | None:
        return connection.execute(
            "SELECT owner_id, kind, expires_at, controller_pid, controller_identity, "
            "launch_pending FROM next_resource_lease WHERE singleton = 1"
        ).fetchone()

    @staticmethod
    def _runtimes_may_be_alive(connection: sqlite3.Connection, owner_id: str) -> bool:
        for pid, identity in connection.execute(
            "SELECT pid, creation_identity FROM next_resource_runtimes WHERE owner_id = ?",
            (owner_id,),
        ).fetchall():
            if _identity_may_be_alive(pid, identity):
                return True
        return False

    def _protected(self, connection: sqlite3.Connection, row: tuple) -> bool:
        return (
            bool(row[5])
            or self._runtimes_may_be_alive(connection, row[0])
            or (_identity_may_be_alive(row[3], row[4]))
        )

    @staticmethod
    def _asr_is_waiting(connection: sqlite3.Connection) -> bool:
        exists = connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='next_job_runs'"
        ).fetchone()
        return bool(
            exists
            and connection.execute(
                "SELECT 1 FROM next_job_runs WHERE status='queued' AND cancel_requested=0 LIMIT 1"
            ).fetchone()
        )

    def try_acquire(
        self,
        kind: str,
        owner_id: str,
        lease_seconds: int = 30,
        connection: sqlite3.Connection | None = None,
    ) -> bool:
        self._check(owner_id, lease_seconds)
        if kind not in {"asr", "analysis", "cleaner"}:
            raise ValueError("Unknown heavy resource kind")
        with self._transaction(connection) as conn:
            row = self._row(conn)
            if row is not None and row[0] == owner_id:
                if row[1] != kind:
                    raise ValueError("An execution cannot change its resource kind")
                # Reentrant ownership is explicit; do not erase a pending preemption.
                conn.execute(
                    "UPDATE next_resource_lease SET expires_at=? WHERE owner_id=?",
                    (time.time() + lease_seconds, owner_id),
                )
                return True
            if row is not None:
                if kind == "asr" and row[1] != "asr":
                    conn.execute(
                        "UPDATE next_resource_lease SET preemption_requested=1 WHERE singleton=1"
                    )
                if row[2] > time.time() or self._protected(conn, row):
                    return False
                conn.execute("DELETE FROM next_resource_runtimes WHERE owner_id=?", (row[0],))
                conn.execute("DELETE FROM next_resource_lease WHERE singleton=1")
            # A normal release removes lease and runtime records atomically.
            # Still fail closed for legacy/partial recovery with runtime rows
            # but no lease: disabling analysis must not admit ASR over a live
            # orphaned model. Only confirmed-dead/reused identities are removed.
            for runtime_owner, pid, identity in conn.execute(
                "SELECT owner_id,pid,creation_identity FROM next_resource_runtimes"
            ).fetchall():
                if _identity_may_be_alive(pid, identity):
                    return False
                conn.execute(
                    "DELETE FROM next_resource_runtimes "
                    "WHERE owner_id=? AND pid=? AND creation_identity=?",
                    (runtime_owner, pid, identity),
                )
            if kind != "asr" and self._asr_is_waiting(conn):
                return False
            identity = _process_identity(os.getpid())
            if identity is None:
                raise ResourceBusyError("Cannot verify the admission controller identity")
            conn.execute(
                "INSERT INTO next_resource_lease(singleton,kind,owner_id,expires_at,"
                "controller_pid,controller_identity) VALUES(1,?,?,?,?,?)",
                (kind, owner_id, time.time() + lease_seconds, os.getpid(), identity),
            )
            return True

    def heartbeat(
        self,
        owner_id: str,
        lease_seconds: int = 30,
        connection: sqlite3.Connection | None = None,
    ) -> bool:
        self._check(owner_id, lease_seconds)
        with self._transaction(connection) as conn:
            return (
                conn.execute(
                    "UPDATE next_resource_lease SET expires_at=? WHERE owner_id=?",
                    (time.time() + lease_seconds, owner_id),
                ).rowcount
                == 1
            )

    def release(self, owner_id: str, connection: sqlite3.Connection | None = None) -> bool:
        self._check(owner_id)
        with self._transaction(connection) as conn:
            row = self._row(conn)
            if row is None or row[0] != owner_id:
                return False
            if row[5] or self._runtimes_may_be_alive(conn, owner_id):
                return False
            conn.execute("DELETE FROM next_resource_runtimes WHERE owner_id=?", (owner_id,))
            return (
                conn.execute(
                    "DELETE FROM next_resource_lease WHERE owner_id=?", (owner_id,)
                ).rowcount
                == 1
            )

    def owns(self, owner_id: str, connection: sqlite3.Connection | None = None) -> bool:
        with self._transaction(connection) as conn:
            row = self._row(conn)
            return row is not None and row[0] == owner_id

    def recovery_blocked(self, owner_id: str, connection: sqlite3.Connection | None = None) -> bool:
        """Do not restart an ASR execution while its old controller/child may live."""
        with self._transaction(connection) as conn:
            row = self._row(conn)
            return row is not None and row[0] == owner_id and self._protected(conn, row)

    def preemption_requested(self, owner_id: str) -> bool:
        with self._transaction() as conn:
            row = conn.execute(
                "SELECT preemption_requested FROM next_resource_lease WHERE owner_id=?",
                (owner_id,),
            ).fetchone()
            return bool(row and row[0])

    def begin_runtime_launch(self, owner_id: str) -> None:
        """Fail closed if controller crashes between child spawn and registration.

        Call before Popen; register_runtime clears the marker. A failed spawn
        must call abort_runtime_launch only when no process was created.
        """
        with self._transaction() as conn:
            if (
                conn.execute(
                    "UPDATE next_resource_lease SET launch_pending=1 WHERE owner_id=?", (owner_id,)
                ).rowcount
                != 1
            ):
                raise ResourceBusyError("Runtime launch requires admission")

    def abort_runtime_launch(self, owner_id: str) -> None:
        with self._transaction() as conn:
            conn.execute(
                "UPDATE next_resource_lease SET launch_pending=0 WHERE owner_id=?", (owner_id,)
            )

    def register_runtime(
        self, owner_id: str, pid: int, creation_identity: str | None = None
    ) -> str:
        identity = _process_identity(pid)
        if identity is None or (creation_identity is not None and identity != creation_identity):
            raise ResourceBusyError("Runtime is not alive with the expected creation identity")
        with self._transaction() as conn:
            if not self.owns(owner_id, connection=conn):
                raise ResourceBusyError("Runtime registration requires admission")
            conn.execute(
                "INSERT INTO next_resource_runtimes(owner_id,pid,creation_identity) VALUES(?,?,?) "
                "ON CONFLICT(owner_id,pid) DO UPDATE "
                "SET creation_identity=excluded.creation_identity",
                (owner_id, pid, identity),
            )
            conn.execute(
                "UPDATE next_resource_lease SET launch_pending=0 WHERE owner_id=?", (owner_id,)
            )
        return identity

    def unregister_runtime(self, owner_id: str, pid: int) -> bool:
        with self._transaction() as conn:
            row = conn.execute(
                "SELECT creation_identity FROM next_resource_runtimes WHERE owner_id=? AND pid=?",
                (owner_id, pid),
            ).fetchone()
            if row is None or _identity_may_be_alive(pid, row[0]):
                return False
            conn.execute(
                "DELETE FROM next_resource_runtimes WHERE owner_id=? AND pid=?", (owner_id, pid)
            )
            return True
