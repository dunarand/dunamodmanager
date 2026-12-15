"""Unit tests for Main-Thread I/O Linter harness (`dev_harness.slow_io_threshold_ms`).

Ensures detection of blocking operations on the GTK main loop,
zero overhead on worker threads, and accurate duration recording.
"""

from __future__ import annotations

import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from dunamodmanager.core.db.connection import ConnectionManager
from dunamodmanager.core.dev import dev_harness


def test_dev_harness_slow_io_flag(monkeypatch: pytest.MonkeyPatch) -> None:
    """Flag evaluation via environment variable and runtime overrides."""
    assert dev_harness.slow_io_threshold_ms == 0
    assert not dev_harness.is_active

    monkeypatch.setenv("DMM_DEV_SLOW_IO_MS", "40")
    assert dev_harness.slow_io_threshold_ms == 40
    assert dev_harness.is_active

    dev_harness.set_override("slow_io_threshold_ms", 100)
    assert dev_harness.slow_io_threshold_ms == 100

    dev_harness.set_override("slow_io_threshold_ms", None)
    assert dev_harness.slow_io_threshold_ms == 40


def test_record_io_event_main_thread_detection() -> None:
    """Only operations on the main thread exceeding threshold must be captured."""
    dev_harness.set_override("slow_io_threshold_ms", 20)
    assert len(dev_harness.captured_slow_io_events) == 0

    # 1. Operation faster than threshold on main thread -> ignored
    dev_harness.record_io_event("Fast Query", 0.005)  # 5ms < 20ms
    assert len(dev_harness.captured_slow_io_events) == 0

    # 2. Operation slower than threshold on main thread -> captured
    dev_harness.record_io_event("Slow Query", 0.035)  # 35ms >= 20ms
    assert len(dev_harness.captured_slow_io_events) == 1
    event = dev_harness.captured_slow_io_events[0]
    assert event["operation"] == "Slow Query"
    assert event["duration_ms"] >= 34.0
    assert event["threshold_ms"] == 20

    # 3. Operation on a background worker thread -> ignored even if slow
    bg_completed = threading.Event()

    def _worker():
        dev_harness.record_io_event("Background Archive Extract", 0.100)  # 100ms
        bg_completed.set()

    t = threading.Thread(target=_worker)
    t.start()
    t.join(timeout=1.0)
    assert bg_completed.is_set()

    # Still only 1 event from the main thread
    assert len(dev_harness.captured_slow_io_events) == 1


def test_database_connection_io_tracking(tmp_path: Path, monkeypatch) -> None:
    """ConnectionManager must track I/O duration when slow_io_threshold_ms is set."""
    db_file = tmp_path / "test_io.db"
    conn_mgr = ConnectionManager(db_file)

    # Inactive: 0 events captured
    dev_harness.set_override("slow_io_threshold_ms", 0)
    with conn_mgr.get_connection() as conn:
        conn.execute("CREATE TABLE test (id INT);")
    assert len(dev_harness.captured_slow_io_events) == 0

    # Active with 1ms threshold on main thread: captures query
    dev_harness.set_override("slow_io_threshold_ms", 1)
    clock = iter((1.0, 1.003))
    monkeypatch.setattr(
        "dunamodmanager.core.db.connection.time", SimpleNamespace(perf_counter=lambda: next(clock))
    )
    with conn_mgr.get_connection() as conn:
        conn.execute("INSERT INTO test VALUES (1);")

    assert len(dev_harness.captured_slow_io_events) >= 1
    assert dev_harness.captured_slow_io_events[-1]["operation"] == "SQLite Connection"
