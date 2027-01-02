"""SQLite connection manager with WAL mode and transaction safety."""

import logging
import sqlite3
import stat
import threading
import time
import weakref
from collections.abc import Callable, Generator
from contextlib import AbstractContextManager, contextmanager
from pathlib import Path
from typing import Protocol

from dunamodmanager.core.constants.database import (
    SQLITE_BUSY_TIMEOUT_MS,
    SQLITE_CONNECTION_TIMEOUT_SEC,
)
from dunamodmanager.core.db.timing import TimedConnection
from dunamodmanager.core.i18n import translate
from dunamodmanager.core.observation import ObservationError

logger = logging.getLogger(__name__)

_RECOVERY_SIDECAR_SUFFIXES = ("-wal", "-shm", "-journal")


def _is_memory_db_path(db_path: Path) -> bool:
    """Return whether ``db_path`` identifies an in-memory SQLite database."""
    raw = str(db_path)
    return raw == ":memory:" or (
        raw.startswith("file:") and (":memory:" in raw or "mode=memory" in raw)
    )


def check_database_recovery_sidecars(db_path: Path) -> None:
    """Abort before opening a missing or empty database alongside recovery sidecars."""
    if _is_memory_db_path(db_path):
        return
    resolved_path = db_path.resolve(strict=False)
    try:
        info = resolved_path.stat()
    except FileNotFoundError:
        db_state = "missing"
    else:
        if not (stat.S_ISREG(info.st_mode) and info.st_size == 0):
            return
        db_state = "empty"

    sidecars: list[Path] = []
    for suffix in _RECOVERY_SIDECAR_SUFFIXES:
        sidecar = Path(f"{resolved_path}{suffix}")
        try:
            sidecar.lstat()
        except FileNotFoundError:
            continue
        sidecars.append(sidecar)

    if not sidecars:
        return

    sidecar_names = ", ".join(path.name for path in sidecars)
    raise ObservationError(
        "database_recovery_required",
        translate(
            "cli.inspect.database_recovery_required",
            state=db_state,
            sidecars=sidecar_names,
            path=db_path,
        ),
        {
            "path": str(db_path),
            "state": db_state,
            "sidecars": [str(path) for path in sidecars],
        },
    )


class _ThreadConnection:
    """Own one thread's handle, serializing teardown against active scopes."""

    def __init__(self) -> None:
        self.connection: sqlite3.Connection | None = None
        self.lock = threading.RLock()
        self.depth = 0
        self.rollback_only = False

    def close(self) -> None:
        with self.lock:
            if self.depth:
                raise RuntimeError("Cannot close a database connection inside an active scope")
            if self.connection is not None:
                self.connection.close()
                self.connection = None

    def __del__(self) -> None:
        self.close()


class ConnectionSource(Protocol):
    """A repository connection provider; may expose an existing read-only connection."""

    def get_connection(self) -> AbstractContextManager[sqlite3.Connection]: ...

    def vacuum(self) -> None: ...


def after_commit(connection_mgr: ConnectionSource, callback: Callable[[], None]) -> None:
    """Defer a repository notification until the enclosing transaction commits."""
    notify = getattr(connection_mgr, "after_commit", None)
    if notify is None:
        callback()
    else:
        notify(callback)


def connection_cache_scope(connection_mgr: ConnectionSource) -> Path | int:
    """Identify the shared database scope for connection-backed repository caches."""
    db_path = getattr(connection_mgr, "db_path", None)
    if isinstance(db_path, Path):
        if not _is_memory_db_path(db_path):
            cached = getattr(connection_mgr, "_resolved_db_path_cache", None)
            if (
                isinstance(cached, tuple)
                and len(cached) == 2
                and cached[0] == db_path
                and isinstance(cached[1], Path)
            ):
                return cached[1]
            resolved = db_path.resolve()
            if hasattr(connection_mgr, "__dict__"):
                try:
                    setattr(connection_mgr, "_resolved_db_path_cache", (db_path, resolved))
                except (AttributeError, TypeError) as exc:
                    logger.debug(
                        "Cannot cache resolved database path on %s: %s",
                        type(connection_mgr).__name__,
                        exc,
                    )
            return resolved
    return id(connection_mgr)


class ConnectionManager:
    """Manages SQLite connections, PRAGMAs, and transaction lifecycle."""

    def __init__(
        self,
        db_path: Path,
        timeout: float = SQLITE_CONNECTION_TIMEOUT_SEC,
        busy_timeout_ms: int = SQLITE_BUSY_TIMEOUT_MS,
    ) -> None:
        self.db_path = db_path
        self._resolved_db_path_cache: tuple[Path, Path] = (db_path, db_path.resolve())
        self.timeout = timeout
        self.busy_timeout_ms = busy_timeout_ms
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._local = threading.local()
        self._notifications = threading.local()
        self._connections: weakref.WeakSet[_ThreadConnection] = weakref.WeakSet()
        self._connections_lock = threading.Lock()

    @property
    def in_connection_scope(self) -> bool:
        """Whether this thread already owns an outermost connection scope."""
        return getattr(self._notifications, "pending", None) is not None

    def after_commit(self, callback: Callable[[], None]) -> None:
        """Queue callback for execution after the outermost transaction commits."""
        pending = getattr(self._notifications, "pending", None)
        if pending is None:
            callback()
        else:
            pending.append(callback)

    @contextmanager
    def get_connection(self) -> Generator[sqlite3.Connection, None, None]:
        """Reuse a thread-confined handle; nested scopes share the outer transaction.

        A failed inner scope poisons the entire transaction, even if its exception
        is caught by the caller. Only the outermost scope commits or rolls back,
        and queued ``after_commit`` callbacks execute only after that commit
        succeeds and outside the connection lock.
        """
        if getattr(self._notifications, "pending", None) is not None:
            with self._get_connection_locked() as conn:
                yield conn
            return
        pending: list[Callable[[], None]] = []
        self._notifications.pending = pending
        try:
            with self._get_connection_locked() as conn:
                yield conn
        finally:
            del self._notifications.pending
        for callback in pending:
            try:
                callback()
            except Exception:
                logger.exception(
                    "Post-commit callback %r failed for database %s",
                    callback,
                    self.db_path,
                )

    @contextmanager
    def _get_connection_locked(self) -> Generator[sqlite3.Connection, None, None]:
        from dunamodmanager.core.dev import dev_harness

        track_io = dev_harness.slow_io_threshold_ms > 0
        start_t = time.perf_counter() if track_io else 0.0

        state = getattr(self._local, "state", None)
        if state is None:
            state = _ThreadConnection()
            self._local.state = state
            with self._connections_lock:
                self._connections.add(state)
        with state.lock:
            if state.connection is None:
                check_database_recovery_sidecars(self.db_path)
                # Queries stay on the owning thread. Disabling SQLite's thread
                # check permits serialized close_all() during application teardown.
                conn = sqlite3.connect(
                    self.db_path,
                    timeout=self.timeout,
                    check_same_thread=False,
                    factory=TimedConnection,
                )
                initialized = False
                try:
                    conn.row_factory = sqlite3.Row
                    conn.execute("PRAGMA foreign_keys = ON;")
                    conn.execute(f"PRAGMA busy_timeout = {self.busy_timeout_ms};")
                    conn.execute("PRAGMA synchronous = NORMAL;")
                    initialized = True
                finally:
                    if not initialized:
                        conn.close()
                state.connection = conn
            conn = state.connection
            outermost = state.depth == 0
            state.depth += 1
            succeeded = False
            try:
                yield conn
                if outermost:
                    if state.rollback_only:
                        raise RuntimeError("A nested database operation failed")
                    conn.commit()
                succeeded = True
            finally:
                try:
                    if not succeeded:
                        state.rollback_only = True
                        if outermost:
                            conn.rollback()
                finally:
                    state.depth -= 1
                    if outermost:
                        state.rollback_only = False
                    if track_io:
                        dev_harness.record_io_event(
                            "SQLite Connection", time.perf_counter() - start_t
                        )

    def close_all(self) -> None:
        """Close idle handles, waiting for other threads' active scopes to finish."""
        with self._connections_lock:
            states = list(self._connections)
        first_error: Exception | None = None
        for state in states:
            try:
                state.close()
            except Exception as exc:
                if first_error is None:
                    first_error = exc
                else:
                    logger.warning("Additional error closing database handle: %s", exc)
        if first_error is not None:
            raise first_error

    def shrink_memory(self, *, close_idle: bool = False) -> int:
        """Release memory held by idle thread-local SQLite connections.

        When ``close_idle`` is True and the database is file-backed, idle handles
        are closed so SQLite page caches, prepared statement caches, and CPython's
        per-connection cursor weakref lists are fully released (re-opening on the
        next query). In-memory databases always fall back to ``PRAGMA shrink_memory``.
        """
        with self._connections_lock:
            states = list(self._connections)
        can_close = close_idle and not _is_memory_db_path(self.db_path)
        shrunk = 0
        for state in states:
            if not state.lock.acquire(blocking=False):
                continue
            try:
                if state.connection is not None and state.depth == 0:
                    if can_close:
                        state.connection.close()
                        state.connection = None
                    else:
                        state.connection.execute("PRAGMA shrink_memory;")
                    shrunk += 1
            except sqlite3.Error as exc:
                logger.debug("SQLite memory shrink failed on %s: %s", self.db_path, exc)
            finally:
                state.lock.release()
        return shrunk

    def vacuum(self) -> None:
        """Run VACUUM on the database safely."""
        try:
            with self.get_connection() as conn:
                conn.execute("VACUUM")
        except Exception as e:
            logger.debug("VACUUM failed on %s: %s", self.db_path, e)
