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
