"""Connection reuse must preserve transaction, thread and teardown boundaries."""

import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier

import pytest

from dunamodmanager.core.db.connection import ConnectionManager


def test_nested_failure_rolls_back_outer_writes_and_connection_remains_usable(
    tmp_path: Path,
) -> None:
    manager = ConnectionManager(tmp_path / "test.sqlite")
    try:
        with manager.get_connection() as conn:
            conn.execute("CREATE TABLE entries (id INTEGER PRIMARY KEY)")
        with pytest.raises(RuntimeError, match="nested"):
            with manager.get_connection() as conn:
                conn.execute("INSERT INTO entries VALUES (1)")
                with pytest.raises(sqlite3.IntegrityError):
                    with manager.get_connection() as inner:
                        inner.execute("INSERT INTO entries VALUES (1)")
                conn.execute("INSERT INTO entries VALUES (2)")
        with manager.get_connection() as conn:
            assert conn.execute("SELECT * FROM entries").fetchall() == []
            conn.execute("INSERT INTO entries VALUES (3)")
        manager.close_all()
        with manager.get_connection() as conn:
            assert [row[0] for row in conn.execute("SELECT * FROM entries")] == [3]
            assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    finally:
        manager.close_all()


def test_worker_handles_are_reused_but_never_shared(tmp_path: Path) -> None:
    manager = ConnectionManager(tmp_path / "test.sqlite")
    barrier = Barrier(2)

    def read_twice() -> sqlite3.Connection:
        with manager.get_connection() as first:
            first.execute("CREATE TEMP TABLE private_entries (id INTEGER)")
            first.execute("INSERT INTO private_entries VALUES (1)")
        barrier.wait(timeout=10)
        with manager.get_connection() as second:
            assert second is first
            assert second.execute("SELECT COUNT(*) FROM private_entries").fetchone()[0] == 1
        return second

    try:
        with ThreadPoolExecutor(max_workers=2) as executor:
            futures = [executor.submit(read_twice) for _ in range(2)]
            handles = [future.result(timeout=15) for future in futures]
            assert handles[0] is not handles[1]
            manager.close_all()
            for handle in handles:
                with pytest.raises(sqlite3.ProgrammingError):
                    handle.execute("SELECT 1")
    finally:
        manager.close_all()


def test_close_all_attempts_all_handles_before_reraising_first_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from dunamodmanager.core.db.connection import _ThreadConnection

    manager = ConnectionManager(tmp_path / "partial_close.sqlite")
    barrier = Barrier(2)

    def open_worker_handle() -> sqlite3.Connection:
        with manager.get_connection() as conn:
            conn.execute("SELECT 1")
        barrier.wait(timeout=10)
        return conn

    orig_close = _ThreadConnection.close
    calls = 0

    def failing_first_close(self: _ThreadConnection) -> None:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError("first handle failed to close")
        orig_close(self)

    try:
        with ThreadPoolExecutor(max_workers=2) as executor:
            futures = [executor.submit(open_worker_handle) for _ in range(2)]
            handles = [future.result(timeout=15) for future in futures]

            monkeypatch.setattr(_ThreadConnection, "close", failing_first_close)
            with pytest.raises(RuntimeError, match="first handle failed to close"):
                manager.close_all()

            assert calls == 2
            closed_count = 0
            for handle in handles:
                try:
                    handle.execute("SELECT 1")
                except sqlite3.ProgrammingError:
                    closed_count += 1
            assert closed_count == 1
            monkeypatch.setattr(_ThreadConnection, "close", orig_close)
            manager.close_all()
    finally:
        monkeypatch.setattr(_ThreadConnection, "close", orig_close)
        manager.close_all()


def test_shrink_memory_shrinks_idle_connections_and_skips_active_scopes(tmp_path: Path) -> None:
    """shrink_memory runs PRAGMA shrink_memory on idle handles without blocking active ones."""
    manager = ConnectionManager(tmp_path / "shrink_memory.sqlite")
    entered = threading.Event()
    release_scope = threading.Event()
    exited_scope = threading.Event()
    finish_worker = threading.Event()

    def hold_active_scope() -> None:
        with manager.get_connection() as conn:
            conn.execute("SELECT 1")
            entered.set()
            assert release_scope.wait(timeout=10)
        exited_scope.set()
        assert finish_worker.wait(timeout=10)

    try:
        # Open an idle handle on this thread.
        with manager.get_connection() as conn:
            conn.execute("SELECT 1")

        worker = threading.Thread(target=hold_active_scope)
        worker.start()
        try:
            assert entered.wait(timeout=10)
            # Only the idle main-thread handle should be shrunk; the locked worker is skipped.
            assert manager.shrink_memory() == 1

            release_scope.set()
            assert exited_scope.wait(timeout=10)
            # Once the worker scope exits (while the worker thread still holds its idle handle),
            # both idle handles are shrunk.
            assert manager.shrink_memory() == 2
        finally:
            release_scope.set()
            finish_worker.set()
            worker.join(timeout=10)
    finally:
        manager.close_all()


def test_shrink_memory_close_idle_closes_idle_handles_and_preserves_in_memory_db(
    tmp_path: Path,
) -> None:
    """close_idle=True closes idle file-backed handles, skips active scopes, and keeps :memory:."""
    manager = ConnectionManager(tmp_path / "close_idle.sqlite")
    entered = threading.Event()
    release_scope = threading.Event()
    exited_scope = threading.Event()
    finish_worker = threading.Event()
    worker_handles: list[sqlite3.Connection] = []

    def hold_active_scope() -> None:
        with manager.get_connection() as conn:
            worker_handles.append(conn)
            conn.execute("SELECT 1")
            entered.set()
            assert release_scope.wait(timeout=10)
        exited_scope.set()
        assert finish_worker.wait(timeout=10)

    try:
        with manager.get_connection() as main_conn:
            main_conn.execute("CREATE TABLE items (id INTEGER PRIMARY KEY)")
            main_conn.execute("INSERT INTO items VALUES (42)")

        worker = threading.Thread(target=hold_active_scope)
        worker.start()
        try:
            assert entered.wait(timeout=10)
            # Only the idle main-thread handle closes; the active worker scope stays open.
            assert manager.shrink_memory(close_idle=True) == 1
            with pytest.raises(sqlite3.ProgrammingError):
                main_conn.execute("SELECT 1")

            # Next checkout transparently reopens a fresh handle with persisted data.
            with manager.get_connection() as reopened:
                assert reopened is not main_conn
                assert [r[0] for r in reopened.execute("SELECT id FROM items")] == [42]

            release_scope.set()
            assert exited_scope.wait(timeout=10)
            assert manager.shrink_memory(close_idle=True) == 2
            with pytest.raises(sqlite3.ProgrammingError):
                worker_handles[0].execute("SELECT 1")
        finally:
            release_scope.set()
            finish_worker.set()
            worker.join(timeout=10)
    finally:
        manager.close_all()

    # In-memory databases must not drop their sole handle when close_idle=True is requested.
    mem_manager = ConnectionManager(Path(":memory:"))
    try:
        with mem_manager.get_connection() as conn:
            conn.execute("CREATE TABLE ephem (v INTEGER)")
            conn.execute("INSERT INTO ephem VALUES (7)")
        assert mem_manager.shrink_memory(close_idle=True) == 1
        with mem_manager.get_connection() as conn:
            assert [r[0] for r in conn.execute("SELECT v FROM ephem")] == [7]
    finally:
        mem_manager.close_all()


def test_shrink_memory_close_idle_preserves_same_thread_scope_and_uri_memory_db(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Same-thread active scopes and URI in-memory DBs are never closed by shrink_memory."""
    manager = ConnectionManager(tmp_path / "same_thread.sqlite")
    try:
        with manager.get_connection() as active_conn:
            active_conn.execute("CREATE TABLE items (id INTEGER PRIMARY KEY)")
            active_conn.execute("INSERT INTO items VALUES (1)")
            assert manager.shrink_memory(close_idle=True) == 0
            assert [r[0] for r in active_conn.execute("SELECT id FROM items")] == [1]
    finally:
        manager.close_all()

    monkeypatch.chdir(tmp_path)
    uri_manager = ConnectionManager(Path("file:shrink_test?mode=memory"))
    try:
        with uri_manager.get_connection() as uri_conn:
            uri_conn.execute("CREATE TABLE ephem (v INTEGER)")
            uri_conn.execute("INSERT INTO ephem VALUES (9)")
        assert uri_manager.shrink_memory(close_idle=True) == 1
        with uri_manager.get_connection() as after_conn:
            assert after_conn is uri_conn
            assert [r[0] for r in after_conn.execute("SELECT v FROM ephem")] == [9]
    finally:
        uri_manager.close_all()
