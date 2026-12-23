"""Unit tests for runtime StateManager."""

import json
from pathlib import Path
from unittest.mock import patch

import pytest

from dunamodmanager.core.state import StateManager


def test_state_manager_load_save(tmp_path: Path) -> None:
    mgr = StateManager(state_dir=tmp_path)
    assert mgr.active_game_id is None
    assert mgr.last_update_check_timestamp == 0.0
    assert mgr.ui_state == {}

    mgr.set_active_game_id("test_game_1")
    mgr.set_last_update_check_timestamp(123456.78)
    mgr.set_ui_state("window_width", 1400)

    # Re-instantiate from same directory
    mgr2 = StateManager(state_dir=tmp_path)
    assert mgr2.active_game_id == "test_game_1"
    assert mgr2.last_update_check_timestamp == 123456.78
    assert mgr2.get_ui_state("window_width") == 1400


def test_state_manager_extra_fields_preserved(tmp_path: Path) -> None:
    state_file = tmp_path / "state.json"
    initial_data = {
        "active_game_id": "test_game_2",
        "last_update_check_timestamp": 999.0,
        "ui_state": {"sidebar_width": 250},
        "custom_runtime_session": "xyz_123",
    }
    with open(state_file, "w", encoding="utf-8") as f:
        json.dump(initial_data, f)

    mgr = StateManager(state_dir=tmp_path)
    assert mgr.active_game_id == "test_game_2"
    assert mgr.get_ui_state("sidebar_width") == 250

    mgr.set_active_game_id("test_game_1")

    with open(state_file, encoding="utf-8") as f:
        saved_data = json.load(f)

    assert saved_data["active_game_id"] == "test_game_1"
    assert saved_data["custom_runtime_session"] == "xyz_123"


@pytest.mark.parametrize("source", [b'{"active_game_id":', b"[]", b"null", b"42", b"\xff"])
def test_invalid_state_is_preserved_on_subsequent_saves(
    tmp_path: Path, source: bytes, caplog: pytest.LogCaptureFixture
) -> None:
    state_file = tmp_path / "state.json"
    state_file.write_bytes(source)
    mgr = StateManager(state_dir=tmp_path)

    mgr.set_ui_state("window_width", 1400)
    mgr.set_active_game_id("test_game")

    assert mgr.get_ui_state("window_width") == 1400
    assert state_file.read_bytes() == source
    assert "Refusing to overwrite state" in caplog.text


def test_unreadable_state_requires_successful_reload_before_saving(tmp_path: Path) -> None:
    import errno

    state_file = tmp_path / "state.json"
    original = {
        "active_game_id": "test_game",
        "ui_state": {"sidebar_width": 250},
        "custom_runtime_session": {"nested": 123},
    }
    state_file.write_text(json.dumps(original))
    original_bytes = state_file.read_bytes()
    with patch(
        "dunamodmanager.core.state.open",
        side_effect=PermissionError(errno.EACCES, "Access denied", str(state_file)),
    ):
        mgr = StateManager(state_dir=tmp_path)

    mgr.set_ui_state("window_width", 1400)
    mgr.save_state()
    assert state_file.read_bytes() == original_bytes

    mgr.load_state()
    assert mgr.get_active_game_id() == "test_game"
    assert mgr.get_ui_state("sidebar_width") == 250
    mgr.set_ui_state("window_width", 1400)
    saved = json.loads(state_file.read_text())
    assert saved["active_game_id"] == "test_game"
    assert saved["custom_runtime_session"] == original["custom_runtime_session"]
    assert saved["ui_state"] == {"sidebar_width": 250, "window_width": 1400}


def test_repaired_state_can_be_reloaded_and_saved(tmp_path: Path) -> None:
    state_file = tmp_path / "state.json"
    state_file.write_text("{broken")
    mgr = StateManager(state_dir=tmp_path)

    repaired = {"active_game_id": "test_game", "custom_runtime_session": {"nested": 123}}
    state_file.write_text(json.dumps(repaired))
    mgr.set_ui_state("window_width", 1400)
    assert json.loads(state_file.read_text()) == repaired
    mgr.load_state()
    mgr.set_ui_state("window_width", 1400)

    saved = json.loads(state_file.read_text())
    assert saved["active_game_id"] == "test_game"
    assert saved["custom_runtime_session"] == repaired["custom_runtime_session"]
    assert saved["ui_state"] == {"window_width": 1400}


@pytest.mark.parametrize("auto_save", [True, False])
def test_read_only_state_mutators_raise_without_mutating_memory(
    tmp_path: Path, auto_save: bool
) -> None:
    state_file = tmp_path / "state.json"
    initial = {
        "active_game_id": "test_game_1",
        "last_update_check_timestamp": 123.5,
        "ui_state": {"sidebar_width": 240},
    }
    state_file.write_text(json.dumps(initial), encoding="utf-8")
    mgr = StateManager(state_dir=tmp_path, read_only=True)

    with pytest.raises(PermissionError, match="read-only state"):
        mgr.set_active_game_id("test_game_2", auto_save=auto_save)
    assert mgr.active_game_id == "test_game_1"

    with pytest.raises(PermissionError, match="read-only state"):
        mgr.set_last_update_check_timestamp(999.0, auto_save=auto_save)
    assert mgr.last_update_check_timestamp == 123.5

    with pytest.raises(PermissionError, match="read-only state"):
        mgr.set_ui_state("window_width", 1400, auto_save=auto_save)
    assert mgr.ui_state == {"sidebar_width": 240}

    with pytest.raises(PermissionError, match="read-only state"):
        mgr.update_ui_state({"window_width": 1400}, auto_save=auto_save)
    assert mgr.ui_state == {"sidebar_width": 240}


def test_read_only_config_ui_state_setter_raises_without_mutating_memory(tmp_path: Path) -> None:
    from dunamodmanager.core.config import AppConfig

    state_file = tmp_path / "state" / "state.json"
    state_file.parent.mkdir(parents=True, exist_ok=True)
    state_file.write_text(json.dumps({"ui_state": {"sidebar_width": 260}}), encoding="utf-8")
    cfg = AppConfig(
        config_dir=tmp_path / "config",
        state_manager=StateManager(state_dir=state_file.parent, read_only=True),
        read_only=True,
    )

    with pytest.raises(PermissionError, match="read-only state"):
        cfg.ui_state = {"sidebar_width": 999}
    assert cfg.ui_state == {"sidebar_width": 260}


@pytest.mark.parametrize(
    "raw_json",
    [
        '{"last_update_check_timestamp": NaN}',
        '{"last_update_check_timestamp": Infinity}',
        '{"last_update_check_timestamp": -Infinity}',
        '{"last_update_check_timestamp": "nan"}',
        '{"last_update_check_timestamp": "inf"}',
        '{"last_update_check_timestamp": true}',
    ],
)
def test_read_write_load_state_rejects_non_finite_or_bool_timestamps(
    tmp_path: Path, raw_json: str, caplog: pytest.LogCaptureFixture
) -> None:
    state_file = tmp_path / "state.json"
    state_file.write_text(raw_json, encoding="utf-8")
    mgr = StateManager(state_dir=tmp_path)

    mgr.set_ui_state("window_width", 1400)
    assert state_file.read_text(encoding="utf-8") == raw_json
    assert "Refusing to overwrite state" in caplog.text


@pytest.mark.parametrize(
    "payload",
    [
        {"ui_state": [{"saved": "valuable"}], "extra": 9},
        {"ui_state": "invalid", "extra": 9},
        {"ui_state": 123, "extra": 9},
        {"ui_state": None, "extra": 9},
        {"active_game_id": 42, "extra": 9},
    ],
)
def test_malformed_state_sections_are_preserved_until_repaired_and_reloaded(
    tmp_path: Path, payload: dict[str, object], caplog: pytest.LogCaptureFixture
) -> None:
    """Wrong-shaped writable state sections block overwrites until repaired and reloaded."""
    from dunamodmanager.core.config import AppConfig

    state_file = tmp_path / "state.json"
    original = json.dumps(payload)
    state_file.write_text(original, encoding="utf-8")

    mgr = StateManager(state_dir=tmp_path)
    cfg = AppConfig(config_dir=tmp_path / "config", state_manager=mgr)
    assert mgr.load_failed is True

    mgr.set_ui_state("x", 2)
    assert mgr.save_state() is False
    assert cfg.save_settings() is False
    assert state_file.read_text(encoding="utf-8") == original
    assert "Refusing to overwrite state" in caplog.text

    # Repair externally, reload, and verify unknown fields stay intact.
    repaired = {"ui_state": {"saved": "valuable"}, "extra": 9}
    state_file.write_text(json.dumps(repaired), encoding="utf-8")
    mgr.load_state()
    assert mgr.load_failed is False
    mgr.set_ui_state("x", 2)
    saved = json.loads(state_file.read_text(encoding="utf-8"))
    assert saved["ui_state"] == {"saved": "valuable", "x": 2}
    assert saved["extra"] == 9


def test_non_serializable_state_values_fail_synchronously_without_poisoning_queue(
    tmp_path: Path,
) -> None:
    """Invalid JSON values raise before mutating memory or submitting to the queue."""
    from dunamodmanager.core.utils.persistence_queue import JsonPersistenceQueue

    mgr = StateManager(state_dir=tmp_path)
    mgr.set_ui_state("ok", 1)
    queue = JsonPersistenceQueue()
    mgr.persistence_queue = queue
    try:
        with pytest.raises(TypeError):
            mgr.set_ui_state("bad_path", Path("/tmp/example"))
        assert "bad_path" not in mgr.ui_state

        with pytest.raises(ValueError):
            mgr.set_ui_state("bad_nan", float("nan"))
        assert "bad_nan" not in mgr.ui_state

        with pytest.raises(TypeError):
            mgr.update_ui_state({"good_key": 2, "bad_obj": object()})
        assert "good_key" not in mgr.ui_state
        assert "bad_obj" not in mgr.ui_state

        with pytest.raises(ValueError):
            mgr.set_last_update_check_timestamp(float("inf"))
        assert mgr.last_update_check_timestamp == 0.0

        with pytest.raises(TypeError):
            mgr.save_runtime_section("journal", {"path": Path("/tmp/example")})
        assert mgr.get_runtime_section("journal") is None

        # Direct mutation of ui_state is also rejected synchronously before queueing.
        mgr.ui_state["direct_bad"] = Path("/tmp/example")
        with pytest.raises(TypeError):
            mgr.save_state()
        mgr.ui_state.pop("direct_bad")

        # Queue remains clean and flush/reload succeed without prior poison errors.
        queue.flush()
        mgr.load_state()
        assert mgr.get_ui_state("ok") == 1
    finally:
        mgr.flush_background_persistence()


def test_load_state_recovers_after_prior_background_write_error(tmp_path: Path) -> None:
    """A prior background write failure does not block load_state from reloading disk."""
    import errno

    from dunamodmanager.core.utils.persistence_queue import JsonPersistenceQueue

    mgr = StateManager(state_dir=tmp_path)
    mgr.set_ui_state("ok", 1)
    queue = JsonPersistenceQueue()
    mgr.persistence_queue = queue
    try:
        with patch(
            "dunamodmanager.core.utils.persistence_queue.atomic_write_json",
            side_effect=OSError(errno.ENOSPC, "disk full"),
        ):
            mgr.set_ui_state("ok", 2)
            with pytest.raises(OSError, match="disk full"):
                queue.flush()
        assert mgr.is_dirty is True
        assert isinstance(mgr.last_save_error, OSError)

        mgr.load_state()
        assert mgr.get_ui_state("ok") == 1
        assert mgr.is_dirty is False
        assert mgr.last_save_error is None
        assert queue.error_for(mgr.state_path) is None
    finally:
        mgr.flush_background_persistence()


def test_save_state_and_runtime_section_handle_closed_queue_cleanly(tmp_path: Path) -> None:
    """A closed attached queue falls back to synchronous atomic writes."""
    from dunamodmanager.core.utils.persistence_queue import JsonPersistenceQueue

    mgr = StateManager(state_dir=tmp_path)
    queue = JsonPersistenceQueue()
    queue.close()
    mgr.persistence_queue = queue

    mgr.set_ui_state("saved", 7)
    assert mgr.is_dirty is False
    mgr.save_runtime_section("journal", {"version": 1, "paused": True})

    reloaded = StateManager(state_dir=tmp_path)
    assert reloaded.get_ui_state("saved") == 7
    assert reloaded.get_runtime_section("journal") == {"version": 1, "paused": True}


@pytest.mark.parametrize("inject_failure", [True, False])
def test_overlapping_ui_save_does_not_publish_unconfirmed_runtime_section(
    tmp_path: Path, inject_failure: bool
) -> None:
    """Queued UI saves reflect only confirmed runtime section state on disk and in memory."""
    import errno
    import subprocess
    import sys
    import threading
    from concurrent.futures import ThreadPoolExecutor

    from dunamodmanager.core.utils.atomic_io import atomic_write_json
    from dunamodmanager.core.utils.persistence_queue import JsonPersistenceQueue

    section_key = "nexus_download_fetch_queue"
    initial_section = {"version": 1, "remaining": 0, "intents": [], "paused": False}
    updated_section = {"version": 1, "remaining": 0, "intents": [], "paused": True}

    mgr = StateManager(state_dir=tmp_path)
    mgr.save_runtime_section(section_key, initial_section)

    queue = JsonPersistenceQueue()
    mgr.persistence_queue = queue
    first_write_started = threading.Event()
    release_first_write = threading.Event()
    write_count = 0

    def controlled_write(path: Path, data: dict[str, object], **kwargs: object) -> None:
        nonlocal write_count
        write_count += 1
        if write_count == 1:
            first_write_started.set()
            assert release_first_write.wait(timeout=5)
            if inject_failure:
                raise OSError(errno.EIO, "simulated write failure")
        atomic_write_json(path, data, **kwargs)  # type: ignore[arg-type]

    try:
        with (
            ThreadPoolExecutor(max_workers=1) as pool,
            patch(
                "dunamodmanager.core.utils.persistence_queue.atomic_write_json",
                controlled_write,
            ),
        ):
            worker = pool.submit(mgr.save_runtime_section, section_key, updated_section)
            assert first_write_started.wait(timeout=5)
            mgr.set_ui_state("x", 3)
            release_first_write.set()
            if inject_failure:
                with pytest.raises(OSError, match="simulated write failure"):
                    worker.result(timeout=5)
            else:
                worker.result(timeout=5)
            queue.close()
    finally:
        release_first_write.set()
        mgr.flush_background_persistence()

    expected_paused = not inject_failure
    in_memory = mgr.get_runtime_section(section_key)
    assert in_memory is not None and in_memory["paused"] is expected_paused
    assert mgr.get_ui_state("x") == 3

    reopen_script = (
        "import json, pathlib\n"
        "from dunamodmanager.core.state import StateManager\n"
        f"s = StateManager(state_dir=pathlib.Path({str(tmp_path)!r}))\n"
        f"print(json.dumps({{'section': s.get_runtime_section({section_key!r}), "
        "'x': s.get_ui_state('x')}))\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", reopen_script],
        check=True,
        capture_output=True,
        text=True,
    )
    reopened = json.loads(proc.stdout)
    assert reopened["section"]["paused"] is expected_paused
    assert reopened["x"] == 3
