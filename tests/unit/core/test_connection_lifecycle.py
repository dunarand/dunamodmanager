"""Connection reuse must preserve transaction, thread and teardown boundaries."""

import sqlite3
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
