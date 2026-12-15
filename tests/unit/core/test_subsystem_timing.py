"""Elapsed attribution follows real nested work, worker ownership and failures."""

import errno
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from contextvars import ContextVar

import pytest

from dunamodmanager.core.archive import InvalidArchiveError, extract_archive
from dunamodmanager.core.db.connection import ConnectionManager
from dunamodmanager.core.utils import timing
from dunamodmanager.core.utils.atomic_io import atomic_write_json
from dunamodmanager.core.utils.timing import SubsystemMeasurement, bind_timing_context, timed


def test_nested_same_and_different_subsystems_are_exclusive(monkeypatch):
    clock = iter(n * 1_000_000_000 for n in (0, 10, 20, 40, 70, 100))
    monkeypatch.setattr(timing, "perf_counter_ns", lambda: next(clock))

    @timed("db")
    def query():
        return "row"

    @timed("fs")
    def extract():
        return query()

    @timed("fs")
    def stage():
        return extract()

    with SubsystemMeasurement() as measured:
        assert stage() == "row"
    metrics = measured.as_metrics()
    assert metrics["fs_accumulated_s"] == 80
    assert metrics["db_accumulated_s"] == 20
    assert metrics["fs_s"] + metrics["db_s"] == 100


def test_bound_workers_accumulate_and_unrelated_work_is_excluded(monkeypatch):
    clocks = threading.local()
    barrier = threading.Barrier(2)
    unrelated_context = ContextVar("unrelated_transaction", default="worker-default")
    unrelated_context.set("parent-transaction")

    def now():
        value = getattr(clocks, "next", 0)
        clocks.next = value + 2_000_000_000
        return value

    monkeypatch.setattr(timing, "perf_counter_ns", now)

    @timed("fs")
    def work(value, synchronize=True):
        assert unrelated_context.get() == "worker-default"
        if synchronize:
            barrier.wait(timeout=5)
        return value

    with ThreadPoolExecutor(max_workers=2) as workers:
        with SubsystemMeasurement() as measured:
            late = bind_timing_context(work)
            futures = [workers.submit(bind_timing_context(work), i) for i in range(2)]
            assert [f.result(timeout=5) for f in futures] == [0, 1]
            assert workers.submit(work, "unrelated", False).result(timeout=5) == "unrelated"
        assert measured.as_metrics()["fs_accumulated_s"] == 4
        assert measured.as_metrics()["db_accumulated_s"] is None
        # An old captured worker cannot charge a subsequent operation.
        assert workers.submit(late, "later", False).result(timeout=5) == "later"
    assert measured.as_metrics()["subsystem_spans"] == {"fs": 2, "db": 0}


def test_disabled_instrumentation_does_not_read_clock(monkeypatch, tmp_path):
    def unexpected_clock():
        pytest.fail("Disabled diagnostics read the timing clock")

    monkeypatch.setattr(timing, "perf_counter_ns", unexpected_clock)
    target = tmp_path / "settings.json"
    atomic_write_json(target, {"saved": True})
    assert target.read_text().strip().startswith("{")
    assert '"saved": true' in target.read_text()


def test_sqlite_rows_lazy_fetch_and_rollback_keep_their_contract(tmp_path):
    manager = ConnectionManager(tmp_path / "test.sqlite")
    try:
        with manager.get_connection() as conn:
            conn.execute("CREATE TABLE entries (id INTEGER PRIMARY KEY)")
            conn.executemany("INSERT INTO entries VALUES (?)", [(1,), (2,), (3,)])
        with SubsystemMeasurement() as measured:
            with manager.get_connection() as conn:
                assert isinstance(conn, sqlite3.Connection)
                cursor = conn.cursor()
                cursor.execute("SELECT id FROM entries ORDER BY id")
                assert cursor.fetchone()["id"] == 1
                assert [row["id"] for row in cursor.fetchmany(1)] == [2]
                assert [row["id"] for row in cursor] == [3]
                assert conn.execute("SELECT COUNT(*) FROM entries").fetchall()[0][0] == 3
        assert measured.as_metrics()["db_accumulated_s"] > 0
        assert measured.as_metrics()["fs_accumulated_s"] is None
        with SubsystemMeasurement() as failed:
            with pytest.raises(sqlite3.IntegrityError):
                with manager.get_connection() as conn:
                    conn.execute("INSERT INTO entries VALUES (4)")
                    conn.execute("INSERT INTO entries VALUES (1)")
        assert failed.as_metrics()["db_accumulated_s"] > 0
        with manager.get_connection() as conn:
            assert [row[0] for row in conn.execute("SELECT id FROM entries ORDER BY id")] == [
                1,
                2,
                3,
            ]
    finally:
        manager.close_all()


def test_corrupt_archive_propagates_and_restores_measurement_context(tmp_path):
    archive = tmp_path / "invalid.zip"
    archive.write_bytes(b"corrupt archive")
    with SubsystemMeasurement() as measured:
        with pytest.raises(InvalidArchiveError):
            extract_archive(archive, tmp_path / "staging")
    assert measured.as_metrics()["fs_accumulated_s"] > 0
    with SubsystemMeasurement() as subsequent:
        pass
    assert subsequent.as_metrics()["fs_accumulated_s"] is None


@pytest.mark.parametrize("error", [errno.ENOSPC, errno.EACCES])
def test_atomic_persistence_failure_is_measured_without_swallowing(tmp_path, monkeypatch, error):
    from dunamodmanager.core.utils import atomic_io

    target = tmp_path / "state.json"
    atomic_write_json(target, {"previous": True})
    before = target.read_bytes()

    def fail(*_args):
        raise OSError(error, "injected persistence failure")

    monkeypatch.setattr(atomic_io.os, "replace", fail)
    with SubsystemMeasurement() as measured:
        with pytest.raises(OSError) as caught:
            atomic_write_json(target, {"replacement": True})
    assert caught.value.errno == error
    assert measured.as_metrics()["fs_accumulated_s"] > 0
    assert target.read_bytes() == before
    assert list(tmp_path.glob("*.tmp")) == []
