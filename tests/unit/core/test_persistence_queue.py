"""Detached GUI snapshots coalesce without losing the final durable state."""

import errno
import json
import threading
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

import pytest

from dunamodmanager.core.utils.atomic_io import atomic_write_json
from dunamodmanager.core.utils.persistence_queue import JsonPersistenceQueue


def test_pending_snapshots_coalesce_and_are_detached(tmp_path: Path) -> None:
    path = tmp_path / "state.json"
    started = threading.Event()
    release = threading.Event()
    writes = []

    def write(target, data, **kwargs):
        writes.append(data)
        if len(writes) == 1:
            started.set()
            assert release.wait(timeout=5)
        atomic_write_json(target, data, **kwargs)

    queue = JsonPersistenceQueue()
    try:
        with patch("dunamodmanager.core.utils.persistence_queue.atomic_write_json", write):
            queue.submit(path, {"value": [0]})
            assert started.wait(timeout=5)
            for value in range(1, 21):
                snapshot = {"value": [value]}
                queue.submit(path, snapshot)
                snapshot["value"].append(-1)
            release.set()
            queue.close()
    finally:
        release.set()
        queue.close()
    assert json.loads(path.read_text()) == {"value": [20]}
    assert writes == [{"value": [0]}, {"value": [20]}]


def test_failed_write_preserves_old_file_and_later_saves_continue(tmp_path: Path) -> None:
    path = tmp_path / "state.json"
    path.write_text('{"value": "old"}')
    queue = JsonPersistenceQueue()
    with patch(
        "dunamodmanager.core.utils.persistence_queue.atomic_write_json",
        side_effect=OSError(errno.ENOSPC, "disk full"),
    ):
        queue.submit(path, {"value": "new"})
        queue.submit(tmp_path / "other.json", {"value": "also new"})
        with pytest.raises(OSError, match="disk full"):
            queue.flush()
    assert json.loads(path.read_text()) == {"value": "old"}
    queue.submit(path, {"value": "recovered"})
    with pytest.raises(OSError, match="disk full"):
        queue.close()
    assert json.loads(path.read_text()) == {"value": "recovered"}


def test_drain_can_restart_after_executor_rejects_submission(tmp_path: Path) -> None:
    target = tmp_path / "state.json"
    queue = JsonPersistenceQueue()
    try:
        with (
            patch.object(ThreadPoolExecutor, "submit", side_effect=RuntimeError("busy")),
            pytest.raises(RuntimeError, match="busy"),
        ):
            queue.submit(target, {"value": "pending"})
        queue.flush()
        assert json.loads(target.read_text()) == {"value": "pending"}
    finally:
        queue.close()


def test_flush_waits_for_a_drain_started_while_waiting(tmp_path: Path) -> None:
    queue = JsonPersistenceQueue()
    target = tmp_path / "state.json"
    waiting_for_first = threading.Event()
    finish_first_write = threading.Event()
    first_result = threading.Event()
    return_first_result = threading.Event()
    second_write = threading.Event()
    finish_second_write = threading.Event()
    waiting_for_second = threading.Event()
    real_result = Future.result

    def write(path, data, **kwargs):
        if data["value"] == 1:
            assert finish_first_write.wait(timeout=5)
        else:
            second_write.set()
            assert finish_second_write.wait(timeout=5)
        atomic_write_json(path, data, **kwargs)

    def hold_result(future):
        if not first_result.is_set():
            waiting_for_first.set()
            real_result(future, timeout=5)
            first_result.set()
            assert return_first_result.wait(timeout=5)
        else:
            waiting_for_second.set()
            real_result(future, timeout=5)

    try:
        with (
            ThreadPoolExecutor() as pool,
            patch("dunamodmanager.core.utils.persistence_queue.atomic_write_json", write),
            patch.object(Future, "result", hold_result),
        ):
            queue.submit(target, {"value": 1})
            worker = pool.submit(queue.flush)
            try:
                assert waiting_for_first.wait(timeout=5)
                finish_first_write.set()
                assert first_result.wait(timeout=5)
                queue.submit(target, {"value": 2})
                assert second_write.wait(timeout=5)
                return_first_result.set()
                assert waiting_for_second.wait(timeout=5)
            finally:
                finish_first_write.set()
                return_first_result.set()
                finish_second_write.set()
            real_result(worker, timeout=5)
        assert json.loads(target.read_text()) == {"value": 2}
    finally:
        queue.close()


def test_close_rejects_late_submission_without_stranding_it(tmp_path: Path) -> None:
    queue = JsonPersistenceQueue()
    queue.submit(tmp_path / "accepted.json", {"value": "saved"})
    closing = threading.Event()
    proceed = threading.Event()
    flush = queue.flush

    def hold_close():
        closing.set()
        assert proceed.wait(timeout=5)
        flush()

    with ThreadPoolExecutor() as pool, patch.object(queue, "flush", hold_close):
        closed = pool.submit(queue.close)
        try:
            assert closing.wait(timeout=5)
            with pytest.raises(RuntimeError, match="closed"):
                queue.submit(tmp_path / "late.json", {"value": "rejected"})
        finally:
            proceed.set()
        closed.result(timeout=5)
    assert (tmp_path / "accepted.json").is_file()
    assert not (tmp_path / "late.json").exists()


def test_non_coalescible_task_acts_as_barrier_and_runs_callbacks(tmp_path: Path) -> None:
    """Confirmed non-coalescible tasks are never dropped by coalesced saves for the same path."""
    path = tmp_path / "state.json"
    started = threading.Event()
    release = threading.Event()
    events: list[str] = []
    committed = False

    def write(target: Path, data: dict[str, object], **kwargs: object) -> None:
        if data.get("step") == "block":
            started.set()
            assert release.wait(timeout=5)
        atomic_write_json(target, data, **kwargs)  # type: ignore[arg-type]

    def on_section_ok() -> None:
        nonlocal committed
        committed = True
        events.append("section_committed")

    queue = JsonPersistenceQueue()
    try:
        with patch("dunamodmanager.core.utils.persistence_queue.atomic_write_json", write):
            queue.submit(path, {"step": "block"})
            assert started.wait(timeout=5)
            queue.submit(
                path,
                build_snapshot=lambda: {"step": "ui_before"},
                coalesce=True,
            )
            confirmation = queue.submit(
                path,
                build_snapshot=lambda: {"step": "section", "committed": committed},
                on_success=on_section_ok,
                confirm=True,
                coalesce=False,
            )
            queue.submit(
                path,
                build_snapshot=lambda: {"step": "ui_after", "committed": committed},
                on_success=lambda: events.append("ui_after"),
                coalesce=True,
            )
            release.set()
            assert confirmation is not None
            confirmation.result(timeout=5)
            queue.close()
    finally:
        release.set()
        queue.close()

    assert queue.closed is True
    assert events == ["section_committed", "ui_after"]
    assert json.loads(path.read_text()) == {"step": "ui_after", "committed": True}


def test_clear_error_respects_pending_writes(tmp_path: Path) -> None:
    """clear_error drops an idle path error without masking an active pending write."""
    path = tmp_path / "state.json"
    other = tmp_path / "other.json"
    started = threading.Event()
    release = threading.Event()

    queue = JsonPersistenceQueue()
    try:
        with patch(
            "dunamodmanager.core.utils.persistence_queue.atomic_write_json",
            side_effect=OSError(errno.ENOSPC, "full"),
        ):
            queue.submit(path, {"value": 1})
            queue.submit(other, {"value": 1})
            with pytest.raises(OSError, match="full"):
                queue.flush()

        assert queue.error_for(path) is not None
        assert queue.error_for(other) is not None

        def hold_write(target: Path, data: dict[str, object], **kwargs: object) -> None:
            started.set()
            assert release.wait(timeout=5)
            atomic_write_json(target, data, **kwargs)  # type: ignore[arg-type]

        with patch("dunamodmanager.core.utils.persistence_queue.atomic_write_json", hold_write):
            queue.submit(path, {"value": 2})
            assert started.wait(timeout=5)
            queue.submit(path, {"value": 3})
            queue.clear_error(path)
            assert queue.error_for(path) is not None
            release.set()
            with pytest.raises(OSError, match="full"):
                queue.flush()

        assert queue.error_for(path) is None
        assert queue.error_for(other) is not None
        queue.clear_error(other)
        assert queue.error_for(other) is None
    finally:
        release.set()
        queue.close()
